"""保存、重取、停用及授权证明都从真实 Web 入口校验。"""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial

import pytest
from anyio import run
from fastapi import HTTPException
from sqlalchemy import delete, literal, select

from app.core.policy import background_web_context
from app.infra.worker_queue import Queue
from app.modules.exploration.models import DraftSource, ExplorationAsset, MonitorObservation
from app.modules.exploration.monitor import AUDIT_DENIED, AUTH_REQUIRED
from app.modules.exploration.orders import AssistantStopSource, original
from app.modules.exploration.worker import KIND, execute, schedule
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.catalog import active_mapping_record
from app.modules.system.models import (
    AuditLog,
    RolePermission,
    WebSessionRevocation,
    as_utc,
    utc_now,
)
from app.spec07_ports import ExploreInput, MarginQuery, MarginResult
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_spec07_exploration_protected import (
    ORDER,
    QUERY,
    RECEIVABLE_QUESTION,
    Site,
    business_writes,
    sandbox,
)
from tests.test_spec07_exploration_protected import (
    site as protected_site,
)
from tests.test_system_contract import (
    API,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
)

ASSETS = f"{API}/exploration/assets"
site = protected_site


def test_draft_previews_both_actions_from_authorized_original(site: Site) -> None:
    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    before = business_writes(site)
    for verb, action in (("暂停发货", "pause_shipment"), ("标记高危", "mark_high_risk")):
        form = site.question(f"请起草 {ORDER} {verb}提案")
        allowed = site.client.post(QUERY, headers=chair, json=form)
        assert_status(allowed, 200)
        result = allowed.json()
        assert result["draft"]["action"] == action
        assert result["draft"]["order_no"] == ORDER
        assert any(row.get("order_no") == ORDER for row in result["evidence"])
        denied = site.client.post(QUERY, headers=sales, json=form)
        assert_status(denied, 200)
        assert denied.json()["status"] == "restricted" and denied.json()["draft"] is None
    assert business_writes(site) == before


def test_verified_path_creates_reusable_guide_and_private_monitor(site: Site) -> None:
    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    initial = business_writes(site)
    answer = site.client.post(QUERY, headers=chair, json=site.question(RECEIVABLE_QUESTION))
    assert_status(answer, 200)
    key = answer.json()["follow_up"]
    assert key

    form = {"kind": "monitor", "title": "回款周会", "follow_up": key}
    assert_status(site.client.post(ASSETS, headers=sales, json=form), 403)
    assert_status(site.client.post(ASSETS, headers=chair, json={**form, "follow_up": "unverified"}), 409)
    assert_status(site.client.post(ASSETS, headers=chair, json={**form, "query": "自定义脚本"}), 422)

    monitor = site.client.post(ASSETS, headers=chair, json=form)
    assert_status(monitor, 201)
    asset = f"{ASSETS}/{monitor.json()['id']}"
    again = site.client.post(f"{asset}/run", headers=chair)
    assert_status(again, 200)
    assert again.json()["metrics"] == answer.json()["metrics"]
    assert_status(site.client.get(asset, headers=sales), 404)
    hidden = site.client.get(f"{ASSETS}?kind=monitor", headers=sales)
    assert_status(hidden, 200)
    assert hidden.json()["total"] == 0

    update = {"title": "回款周会", "version": 1, "status": "disabled"}
    stopped = site.client.put(asset, headers=chair, json=update)
    assert_status(stopped, 200)
    assert stopped.json()["version"] == 2
    assert_status(site.client.put(asset, headers=chair, json=update), 409)
    assert_status(site.client.post(f"{asset}/run", headers=chair), 409)
    history = site.client.get(f"{asset}/history?status=disabled&limit=1", headers=chair)
    assert_status(history, 200)
    assert history.json()["total"] == 1
    [event] = history.json()["items"]
    detail = site.client.get(f"{asset}/history/{event['id']}", headers=chair)
    assert_status(detail, 200)
    assert detail.json()["before"]["status"] == "active"
    assert detail.json()["after"]["status"] == "disabled"

    guide = site.client.post(ASSETS, headers=chair, json={**form, "kind": "guide", "title": "回款查证指导书"})
    assert_status(guide, 201)
    assert guide.json()["status"] == "pending"
    source = site.client.get(f"{API}/knowledge/rule-assets/{guide.json()['guide_id']}", headers=chair)
    assert_status(source, 200)
    assert source.json()["title"] == "回款查证指导书"
    assert business_writes(site) == initial


def test_monitor_schedule_uses_real_queue_and_stops_after_disable(site: Site) -> None:
    auth = site.sign_in("老板")
    answer = site.client.post(QUERY, headers=auth, json=site.question(RECEIVABLE_QUESTION))
    assert_status(answer, 200)
    saved = site.client.post(ASSETS, headers=auth, json={
        "kind": "monitor", "title": "每日核查", "follow_up": answer.json()["follow_up"],
    })
    assert_status(saved, 201)
    url = f"{ASSETS}/{saved.json()['id']}"
    detail = site.client.get(url, headers=auth)
    next_due = datetime.fromisoformat(detail.json()["next_run_at"])
    now = next_due + timedelta(minutes=1)
    queue = Queue(site.app.state.session_factory, clock=lambda: now)
    before = business_writes(site)
    schedule(site.app, queue)
    schedule(site.app, queue)
    claim = queue.claim(kinds=(KIND,))
    assert claim is not None
    execute(site.app, queue, claim)
    assert queue.claim(kinds=(KIND,)) is None
    latest = site.client.get(url, headers=auth)
    assert latest.json()["last_run_status"] in {"ok", "partial"}
    assert datetime.fromisoformat(latest.json()["last_run_at"]).astimezone(UTC) == now.astimezone(UTC)
    assert_status(site.client.put(url, headers=auth, json={
        "title": "每日核查", "version": 1, "status": "disabled",
    }), 200)
    schedule(site.app, Queue(site.app.state.session_factory, clock=lambda: now + timedelta(days=3)))
    assert queue.claim(kinds=(KIND,)) is None
    assert business_writes(site) == before


def test_monitor_worker_rejects_a_malformed_queue_claim(site: Site) -> None:
    from app.infra.worker_queue import Task, enqueue

    queue = Queue(site.app.state.session_factory)
    with queue.factory.begin() as db:
        enqueue(db, site.id, KIND, {"asset": "unknown"}, now=queue.clock())
    claim = queue.claim(kinds=(KIND,))
    assert claim is not None
    execute(site.app, queue, claim)
    with queue.factory() as db:
        task = db.get_one(Task, claim.id)
        assert task.state == "FAILED" and task.error == "INVALID_MONITOR"


def test_missing_mapped_order_ownership_denies_exact_sales_query(site: Site) -> None:
    auth = site.sign_in("销售专员")
    form = site.question(f"查 {ORDER} 订单数量和已交付数量")
    baseline = site.client.post(QUERY, headers=auth, json=form)
    assert_status(baseline, 200)
    assert any(item["code"] == "order_quantity" for item in baseline.json()["metrics"])
    with site.app.state.session_factory.begin() as db:
        mapping = active_mapping_record(db, site.id)
        assert mapping is not None
        draft = deepcopy(mapping.draft)
        bindings = draft["bindings"]
        assert isinstance(bindings, list)
        for binding in bindings:
            if binding["object"] == "sales_orders":
                binding["fields"].pop("department_id", None)
                binding["fields"].pop("owner_user_id", None)
        mapping.draft = draft
    denied = site.client.post(QUERY, headers=auth, json=form)
    assert_status(denied, 200)
    assert denied.json()["status"] == "restricted"
    assert not denied.json()["evidence"] and not denied.json()["metrics"]


def test_stop_source_filter_loses_visibility_when_original_number_becomes_ambiguous(site: Site) -> None:
    actor = site.account("老板")["user_id"]
    source = AssistantStopSource()
    with site.app.state.session_factory.begin() as db:
        context = background_web_context(db, site.id, actor)
        facts = original(db, context, ORDER, "pause_shipment")
        assert facts is not None
        record = DraftSource(
            workspace_id=site.id, actor_id=actor, mapping_id=facts.mapping, batch_id=facts.batch,
            owner_id=facts.owner, dept_id=facts.dept, order_no=ORDER, action="pause_shipment",
            fact_version=facts.version, request_key="duplicate-probe", status="pending", created_at=utc_now(),
            source_position=facts.position, source_proof=facts.proof,
        )
        db.add(record)
        db.flush()
        key = str(record.id)
        assert db.scalar(select(source.visible(context, literal(key), db=db)))
        assert source.load(db, context, key, lock=False) is not None
    land_sheet(site.client, site.admin, "sales_orders",
               ["sales_order_no", "contract_no", "order_quantity"], [(ORDER, facts.contract, 18)])
    with site.app.state.session_factory() as db:
        assert not db.scalar(select(source.visible(context, literal(key), db=db)))
        assert source.load(db, context, key, lock=False) is None


def test_release_rejects_changed_landed_batch_after_verified_read(site: Site) -> None:
    actor = site.account("老板")["user_id"]

    def recheck(db):
        return background_web_context(db, site.id, actor)

    with site.app.state.session_factory() as db:
        context = recheck(db)
    form = ExploreInput.model_validate(site.question(RECEIVABLE_QUESTION))
    prepare = site.app.state.exploration.prepare
    deliver = run(partial(prepare, context, form, recheck=recheck))
    land_sheet(site.client, site.admin, "contracts",
               ["contract_no", "contract_type", "customer_no"], [("LATER-BATCH", "direct", "C-TEST")])
    with site.app.state.session_factory() as db, pytest.raises(HTTPException) as blocked:
        deliver(db)
    assert blocked.value.status_code == 409


def test_old_batch_publishing_after_newer_batch_invalidates_original_and_financial_receipt(site: Site) -> None:
    actor = site.account("老板")["user_id"]

    def recheck(db):
        return background_web_context(db, site.id, actor)

    batch_id = land_sheet(site.client, site.admin, "sales_orders",
                         ["sales_order_no", "contract_no", "order_quantity"], [(ORDER, "HX-HT001", 18)])
    land_sheet(site.client, site.admin, "customers", ["customer_no", "customer_name"], [("LATER-CUSTOMER", "样例客户")])
    with site.app.state.session_factory.begin() as db:
        db.get(IngestionBatch, batch_id).status = "processing"
        context = recheck(db)
    completed = [
        run(partial(site.app.state.exploration.prepare, context,
                    ExploreInput.model_validate(site.question(question)), recheck=recheck))
        for question in (RECEIVABLE_QUESTION, f"请起草 {ORDER} 的暂停发货提案")
    ]
    with site.app.state.session_factory.begin() as db:
        db.get(IngestionBatch, batch_id).status = "completed"
    for deliver in completed:
        with site.app.state.session_factory() as db, pytest.raises(HTTPException) as blocked:
            deliver(db)
        assert blocked.value.status_code == 409


def test_draft_resolves_exact_consignee_with_order_scope_and_deduplication(site: Site) -> None:
    order = "TEST-CONSIGNEE-01"
    consignee = "样例华南设备"
    chair = site.sign_in("老板")
    sales = site.sign_in("销售专员")
    columns = ["sales_order_no", "contract_no", "customer_no", "consignee_name"]
    land_sheet(site.client, site.admin, "sales_orders", columns, [(order, "HX-HT001", "HX-C01", consignee)])
    with site.app.state.session_factory.begin() as db:
        mapping = active_mapping_record(db, site.id)
        assert mapping is not None
        draft = deepcopy(mapping.draft)
        bindings = draft["bindings"]
        assert isinstance(bindings, list)
        for binding in bindings:
            if binding["object"] == "sales_orders":
                binding["fields"]["consignee_name"] = "consignee_name"
        mapping.draft = draft

    def lookup(auth, name):
        form = site.question(f"请起草{name}的暂停发货提案")
        response = site.client.post(QUERY, headers=auth, json=form)
        assert_status(response, 200)
        return response.json()["draft"]

    assert lookup(chair, consignee)["order_no"] == order
    assert lookup(chair, "样例华南") is None
    assert lookup(sales, consignee) is None
    # 客户与收货人命中同一物理原单时只算一次，签约方及合同编号保持原值。
    land_sheet(site.client, site.admin, "customers", ["customer_no", "customer_name"], [("TEST-C-01", "样例物流收货")])
    land_sheet(site.client, site.admin, "sales_orders", columns,
               [("TEST-CONSIGNEE-02", "HX-HT001", "TEST-C-01", "样例物流收货")])
    assert lookup(chair, "样例物流收货")["order_no"] == "TEST-CONSIGNEE-02"
    land_sheet(site.client, site.admin, "sales_orders", columns,
               [("TEST-CONSIGNEE-03", "HX-HT001", "HX-C01", "样例物流收货")])
    assert lookup(chair, "样例物流收货") is None


def test_monitor_observations_require_current_grant_and_explicit_reauthorization(site: Site) -> None:
    chair = site.sign_in("老板")
    answer = site.client.post(QUERY, headers=chair, json=site.question(RECEIVABLE_QUESTION))
    assert_status(answer, 200)
    save = site.client.post(ASSETS, headers=chair, json={
        "kind": "monitor", "title": "监控续权", "follow_up": answer.json()["follow_up"],
    })
    assert_status(save, 201)
    asset_id = save.json()["id"]
    url = f"{ASSETS}/{asset_id}"
    assert_status(site.client.post(f"{url}/run", headers=chair), 200)
    first = site.client.get(f"{url}/observations", headers=chair)
    assert_status(first, 200)
    [entry] = first.json()["items"]
    assert entry["metrics"] and entry["status"] in {"ok", "partial"}

    with site.app.state.session_factory.begin() as db:
        asset = db.get(ExplorationAsset, asset_id)
        grant = asset.path["authority"]
        due = as_utc(asset.next_run_at)
        db.add(WebSessionRevocation(identifier=grant["session_id"], expires_at=utc_now() + timedelta(days=1)))

    queue = Queue(site.app.state.session_factory, clock=lambda: due + timedelta(minutes=1))
    schedule(site.app, queue)
    claim = queue.claim(kinds=(KIND,))
    assert claim is not None
    execute(site.app, queue, claim)
    with site.app.state.session_factory() as db:
        state = db.get(ExplorationAsset, asset_id)
        assert state.last_run_status == AUTH_REQUIRED and state.next_run_at is None
        assert db.scalar(select(AuditLog.id).where(AuditLog.action == AUDIT_DENIED, AuditLog.resource_id == asset_id))

    new_session = site.sign_in("老板")
    assert_status(site.client.post(f"{url}/run", headers=new_session), 401, 403)
    unbound = site.client.get(f"{url}/observations", headers=new_session)
    assert_status(unbound, 200)
    assert unbound.json()["authorization"] == AUTH_REQUIRED and not unbound.json()["items"]
    edited = site.client.put(url, headers=new_session, json={
        "title": "监控续权", "version": 1, "status": "active", "reauthorize": True,
    })
    assert_status(edited, 200)
    next_run = site.client.post(f"{url}/run", headers=new_session)
    assert_status(next_run, 200)
    observed = site.client.get(f"{url}/observations", headers=new_session)
    assert_status(observed, 200)
    entries = observed.json()["items"]
    assert len(entries) == 3 and sum(bool(item["metrics"]) for item in entries) == 1

    with site.app.state.session_factory.begin() as db:
        db.execute(delete(RolePermission).where(RolePermission.role_id.in_(grant["role_ids"]),
                                                RolePermission.permission_code == "exploration:save"))
    denied = site.client.post(f"{url}/run", headers=new_session)
    assert_status(denied, 403)
    with site.app.state.session_factory() as db:
        entries = db.scalars(select(MonitorObservation).where(MonitorObservation.asset_id == asset_id)).all()
        assert len(entries) == 3


@pytest.mark.parametrize("linked", ["shared", "missing", "duplicate"])
def test_uncovered_contract_is_not_reported_as_regional_total(site: Site, linked: str) -> None:
    chair = site.sign_in("老板")
    east = create_department(site.client, site.admin, "华东")["id"]
    west = create_department(site.client, site.admin, "华西")["id"]
    day = site.seed["business_date"]
    prior = (date.fromisoformat(day).replace(day=1) - timedelta(days=1)).isoformat()
    land_sheet(site.client, site.admin, "contracts", [
        "contract_no", "contract_type", "customer_no", "signed_date", "contract_amount",
        "payment_node", "payment_trigger_date", "payment_due_date", "receivable_amount", "department_id",
    ], [
        ("TEST-CNT-COVERED", "direct", "HX-C01", day, 100, "验收后付款", day, day, 100, east),
        ("TEST-CNT-SHARED", "direct", "HX-C01", day, 200, "验收后付款", day, day, 200, east),
        ("PRIOR-E", "direct", "HX-C01", prior, 150, "验收后付款", prior, prior, 150, east),
        ("PRIOR-W", "direct", "HX-C01", prior, 800, "验收后付款", prior, prior, 800, west),
    ])
    land_sheet(site.client, site.admin, "sales_orders",
               ["sales_order_no", "contract_no", "department_id", "order_quantity"], [
                   ("TEST-ORDER-A", "TEST-CNT-COVERED", east, 1),
                   ("TEST-ORDER-B", "UNAVAILABLE-CNT" if linked == "missing" else "TEST-CNT-SHARED", east, 1),
                   ("TEST-ORDER-B" if linked == "duplicate" else "TEST-ORDER-C", "TEST-CNT-SHARED",
                    east if linked == "duplicate" else west, 2),
                   ("PRIOR-E-ORDER", "PRIOR-E", east, 3),
                   ("PRIOR-W-ORDER", "PRIOR-W", west, 4),
               ])
    land_sheet(site.client, site.admin, "payments",
               ["payment_no", "contract_no", "payment_date", "payment_amount"], [
                   ("TEST-PAY-COVERED", "TEST-CNT-COVERED", day, 25),
                   ("TEST-PAY-SHARED", "TEST-CNT-SHARED", day, 150),
                   ("PRIOR-PAY-E", "PRIOR-E", prior, 42),
                   ("PRIOR-PAY-W", "PRIOR-W", prior, 720),
               ])
    response = site.client.post(QUERY, headers=chair, json=site.question("请核华东本月回款和未收"))
    assert_status(response, 200)
    values = {item["code"]: item["value"] for item in response.json()["metrics"]}
    assert response.json()["status"] == "partial"
    assert values["paid_amount"] is None and values["outstanding_amount"] is None
    assert values["covered_contract_count"] == "1"
    if linked == "shared":
        assert values["unallocated_contract_count"] == "1"
    else:
        assert "UNAVAILABLE-CNT" not in response.text and "unallocated_contract_count" not in values
    assert Decimal(values["verified_paid_amount"]) == 25 and Decimal(values["verified_outstanding_amount"]) == 75
    if linked == "duplicate":
        for question in ("请核华东本月回款和未收", "请核华东本月回款和未收；查待办"):
            partial = site.client.post(QUERY, headers=chair, json=site.question(question))
            assert_status(partial, 200)
            body = partial.json()
            assert "receivables" not in body["saveable"] and body["follow_up"]
            follow = site.client.post(QUERY, headers=chair, json={
                **site.question("还是按刚才的地区查上月回款"), "follow_up": body["follow_up"],
            })
            assert_status(follow, 200)
            paid = {row["code"]: row["value"] for row in follow.json()["metrics"]}
            assert Decimal(paid["paid_amount"]) == 42
    if linked in {"missing", "duplicate"}:
        delivered = site.client.post(QUERY, headers=chair, json=site.question("核华东本月订单数量和交付数量"))
        assert_status(delivered, 200)
        quantities = {item["code"]: item["value"] for item in delivered.json()["metrics"]}
        assert quantities["order_quantity"] is None and quantities["verified_order_quantity"] == "1"


def test_margin_revalidation_preserves_original_query_in_evidence(site: Site) -> None:
    from app.modules.system.audit import audit

    class EchoPort:
        version = 2

        def query(self, _db, _context, query):
            return MarginResult(
                items=[], total=0, limit=query.limit, offset=query.offset,
                valid_count=0, missing_count=0, margin=None, margin_rate=None, breakdown=[],
                evidence=[{"source": "margin_aggregate", "query": query.model_dump(mode="json")}],
                policy_version=self.version,
            )

    port = EchoPort()
    site.app.state.margin = port
    actor = site.account("老板")["user_id"]

    def recheck(db):
        current = background_web_context(db, site.id, actor)
        # 本片独立装配尚无 S2 权限注册，仅补缺席的共享授权。
        return replace(current, permissions=current.permissions | {"margin:read"})

    with site.app.state.session_factory() as db:
        context = recheck(db)
    form = MarginQuery(order_no=ORDER)
    prepare = site.app.state.exploration.prepare
    deliver = run(partial(prepare, context, form, recheck=recheck))
    land_sheet(site.client, site.admin, "customers", ["customer_no", "customer_name"], [("LATE-UNRELATED", "无关客户")])
    with site.app.state.session_factory.begin() as db:
        audit(db, actor, site.id, "margin.costs", after={"order_no": "UNRELATED-ORDER", "status": "costs"})
        audit(db, actor, site.id, "margin.snapshot", resource_id=18, after={"status": "snapshot"})
    with site.app.state.session_factory() as db:
        assert deliver(db)["evidence"][0]["query"] == form.model_dump(mode="json")
    port.version = 3
    with site.app.state.session_factory() as db, pytest.raises(HTTPException) as blocked:
        deliver(db)
    assert blocked.value.status_code == 409


def test_cleaned_logout_tombstone_does_not_restore_expired_monitor(site: Site) -> None:
    chair = site.sign_in("老板")
    answer = site.client.post(QUERY, headers=chair, json=site.question(RECEIVABLE_QUESTION))
    assert_status(answer, 200)
    saved = site.client.post(ASSETS, headers=chair, json={
        "kind": "monitor", "title": "有效期核对", "follow_up": answer.json()["follow_up"],
    })
    assert_status(saved, 201)
    asset_id = saved.json()["id"]
    url = f"{ASSETS}/{asset_id}"
    assert_status(site.client.post(f"{url}/run", headers=chair), 200)
    with site.app.state.session_factory.begin() as db:
        row = db.get(ExplorationAsset, asset_id)
        session = site.app.state.session_tokens.session(chair["Authorization"].split(maxsplit=1)[1])
        expires_at = session.expires_at.isoformat()
        persisted = row.path.get("authorization_expires_at")
        assert persisted == expires_at
        row.path = dict(row.path, authorization_expires_at=(utc_now() - timedelta(seconds=1)).isoformat())
        # 常规清理后不存在旧会话墓碑，但会话的绝对期限仍已过去。
        db.execute(delete(WebSessionRevocation).where(WebSessionRevocation.identifier == session.identifier))
    renewed = site.sign_in("老板")
    assert_status(site.client.post(f"{url}/run", headers=renewed), 401, 403)
    observations = site.client.get(f"{url}/observations", headers=renewed)
    assert_status(observations, 200)
    assert observations.json()["authorization"] == AUTH_REQUIRED and observations.json()["items"] == []


@pytest.mark.parametrize("question", ["查全厂订单数量和已交付量", "查全厂回款和未收金额"])
def test_unfiltered_query_stops_at_the_same_scope_bound(
    site: Site, monkeypatch: pytest.MonkeyPatch, question: str,
) -> None:
    from app.modules.exploration import reads

    monkeypatch.setattr(reads, "MAX_SCOPE_KEYS", 1)
    response = site.client.post(QUERY, headers=site.sign_in("老板"), json=site.question(question))
    assert response.status_code == 200, response.json().get("detail")
    answer = response.json()
    assert answer["status"] == "missing"
    assert answer["guidance"]["type"] == "data_gap"
    assert any("请增加地区、月份或原单条件" in note for note in answer["limitations"])
    assert not answer["evidence"] and not answer["metrics"] and not answer["follow_up"]


def test_partial_result_only_grants_verified_steps_to_m4(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.exploration import reads

    monkeypatch.setattr(reads, "MAX_SCOPE_KEYS", 1)
    chair = site.sign_in("老板")
    question = f"查全厂回款和未收金额；查 {ORDER} 订单数量和已交付量"
    result = site.client.post(QUERY, headers=chair, json=site.question(question)).json()
    assert result["saveable"] == ["delivery"]
    form = {
        "kind": "guide", "title": "只保存查证成功的交付", "follow_up": result["follow_up"],
    }

    async def unwanted_round(*args, **kwargs):
        pytest.fail("保存只能重验已核证范围，不能重跑模型或整轮查询")

    monkeypatch.setattr(site.app.state.exploration, "prepare", unwanted_round)
    saved = site.client.post(ASSETS, headers=chair, json=form)
    assert_status(saved, 201)
    with site.app.state.session_factory() as db:
        asset = db.get(ExplorationAsset, saved.json()["id"])
        assert asset.path["route"]["tools"] == ["delivery"]
        assert set(asset.path["scopes"]) == {"delivery"}
    guide = site.client.get(f"{API}/knowledge/rule-assets/{saved.json()['guide_id']}", headers=chair)
    assert_status(guide, 200)
    assert "发收记录" in guide.text and "结算口径核对回款" not in guide.text
    land_sheet(site.client, site.admin, "sales_orders", ["sales_order_no", "contract_no", "order_quantity"],
               [(ORDER, "CHANGED-CNT", 900)])
    replay = site.client.post(ASSETS, headers=chair, json=form)
    assert_status(replay, 201)
    assert replay.json()["id"] == saved.json()["id"]
    changed = site.client.post(ASSETS, headers=chair, json={**form, "title": "已变更事实不能另存"})
    assert_status(changed, 409)


@pytest.mark.parametrize(("instant", "due"), [
    ("2027-01-02T15:59:59+00:00", "2027-01-02T16:00:00+00:00"),
    ("2027-01-02T16:00:00+00:00", "2027-01-03T16:00:00+00:00"),
])
def test_next_monitor_midnight_uses_utc_storage(instant: str, due: str) -> None:
    from app.modules.exploration.asset_paths import next_business_day

    assert next_business_day(datetime.fromisoformat(instant)).isoformat() == due


def test_explicit_daily_monitor_runs_after_session_expiry(site: Site, pytestconfig: pytest.Config) -> None:
    from app.modules.exploration.monitor import revoke_session
    from app.modules.system.models import User

    chair = site.sign_in("老板")
    answer = site.client.post(QUERY, headers=chair, json=site.question(RECEIVABLE_QUESTION)).json()
    saved = site.client.post(ASSETS, headers=chair, json={
        "kind": "monitor", "title": "显式委托每日查证", "follow_up": answer["follow_up"], "daily": True,
    })
    assert_status(saved, 201)
    now = utc_now()
    queue = Queue(site.app.state.session_factory, clock=lambda: now)
    url = f"{ASSETS}/{saved.json()['id']}"
    for day in (0, 1, 1):
        now += timedelta(days=day)
        schedule(site.app, queue)
        claim = queue.claim(kinds=(KIND,))
        assert claim is not None
        execute(site.app, queue, claim)
        assert site.client.get(url, headers=chair).json()["last_run_status"] in {"ok", "partial"}
    session = site.app.state.session_tokens.session(chair["Authorization"].split(maxsplit=1)[1])
    if pytestconfig.pluginmanager.has_plugin("s3_isolation"):
        # 未合入父装配的隔离执行直接核实回调。集成执行必须由下方真实 logout 请求撤销委托。
        with site.app.state.session_factory.begin() as db:
            assert db.get(User, session.user_id, with_for_update=True) is not None
            revoke_session(db, session.identifier)
    else:
        assert site.app.state.revoke_session_delegations is revoke_session
    assert_status(site.client.post(f"{API}/auth/logout", headers=chair), 204)
    with site.app.state.session_factory.begin() as db:
        db.execute(delete(WebSessionRevocation).where(WebSessionRevocation.identifier == session.identifier))
    renewed = site.sign_in("老板")
    assert_status(site.client.post(f"{url}/run", headers=renewed), 401, 403)
    blocked = site.client.get(f"{url}/observations", headers=renewed)
    assert_status(blocked, 200)
    assert blocked.json()["authorization"] == AUTH_REQUIRED and not blocked.json()["items"]
    now += timedelta(days=1)
    schedule(site.app, queue)
    claim = queue.claim(kinds=(KIND,))
    assert claim is not None
    execute(site.app, queue, claim)
    assert site.client.get(url, headers=renewed).json()["next_run_at"] is None
    assert_status(site.client.put(url, headers=renewed, json={
        "version": 1, "title": "显式委托每日查证", "status": "active", "daily": True,
    }), 422)
    assert_status(site.client.put(url, headers=renewed, json={
        "version": 1, "title": "显式委托每日查证", "status": "active", "reauthorize": True, "daily": True,
    }), 200)
    assert_status(site.client.post(f"{url}/run", headers=renewed), 200)
    entries = site.client.get(f"{url}/observations", headers=renewed).json()["items"]
    assert len(entries) == 5 and sum(bool(item["metrics"]) for item in entries) == 1


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_documents_keep_contract_topic_and_authority_together(open_client: OpenClient, isolated_env: dict[str, str]) -> None:
    with open_client() as client:
        check_document_requests(sandbox(client, admin_token(client, isolated_env), "hx-doc-bindings"))


def check_document_requests(site: Site) -> None:
    from tests.test_spec07_deferred import contract_refusal, readonly_hint
    from tests.test_spec07_exploration_golden import seed_documents

    seed_documents(site, [
        ["poc-a", "east", "HT-419-A", "HT-419-A:p1", "合同编号：HT-419-A\n付款条件为到货后验收。", "付款条件为到货后验收。", False],
        ["poc-a", "east", "HT-419-B", "HT-419-B:p1", "合同编号：HT-419-B\n质保期限三年。", "质保期限三年。", True],
        ["poc-a", "east", "PACT-002", "PACT-002:p1",
         "合同编号：PACT-002\n其他依据参见 PACT-001\n违约金按日计收。", "违约金按日计收。", False],
        ["poc-a", "east", "PACT-003", "PACT-003:p1",
         "# PACT-004\f违约金按日计收千分之九。", "违约金按日计收千分之九。", False],
        ["poc-a", "east", "PACT-002a", "PACT-002a:p1",
         "合同编号：PACT-002a\n违约金按日计收万分之五。", "违约金按日计收万分之五。", False],
        ["poc-a", "east", "PACT-007", "PACT-007:p1",
         "合同编号：PACT-007\n交付复核凭证编号 RC-9 已签发。\n违约金按日万分之三。",
         "交付复核凭证编号 RC-9 已签发。", False],
    ], plant="poc-a")
    endpoint = site.seed["knowledge_space_id"]
    wrong = site.question("查 HT-419-A 质保条款；查 HT-419-B 付款节点条款", space_id=endpoint)
    exact = site.question("查 HT-419-A 付款条件条款；查 HT-419-B 质保条款", space_id=endpoint)
    finance, sales = site.sign_in("财务总监"), site.sign_in("销售专员")
    mismatched = site.client.post(QUERY, headers=finance, json=wrong)
    assert_status(mismatched, 200)
    assert not mismatched.json()["evidence"]
    confirmed = site.client.post(QUERY, headers=finance, json=exact)
    assert_status(confirmed, 200)
    assert {(row["filename"], row["excerpt"]) for row in confirmed.json()["evidence"]} >= {
        ("HT-419-A.md", "付款条件为到货后验收。"), ("HT-419-B.md", "质保期限三年。"),
    }
    limited = site.client.post(QUERY, headers=sales, json=exact)
    assert_status(limited, 200)
    assert {row["filename"] for row in limited.json()["evidence"]} == {"HT-419-A.md"}
    assert not limited.json().get("saveable")
    cases = [confirmed.json(), limited.json()]
    mixed_modes = []
    for code, separator in (("RC-9", " 原文；查 PACT-007 的"), ("RC-9", " 和"), ("RC-92", " 原文；查该合同的")):
        mixed = site.question(f"查 PACT-007 的交付复核凭证编号 {code}{separator}违约金条款", space_id=endpoint)
        response = site.client.post(QUERY, headers=finance, json=mixed)
        assert_status(response, 200)
        evidence = response.json()["evidence"]
        assert {row["filename"] for row in evidence} == {"PACT-007.md"}
        excerpts = {row["excerpt"] for row in evidence}
        assert "违约金按日万分之三。" in excerpts
        assert ("交付复核凭证编号 RC-9 已签发。" in excerpts) == (code == "RC-9")
        body = response.json()
        cases.append(body)
        mixed_modes.append((body["status"], "documents" in body.get("saveable", [])))
    refusal: dict[str, object] = {}
    clauses = {"PACT-002": "违约金按日计收。", "PACT-002a": "违约金按日计收万分之五。"}
    for number, question in [
        *((code, f"查 {code} 的违约金条款") for code in ("PACT-001", "PACT-002", "PACT-003", "PACT-004", "PACT-002a")),
        ("PACT-002", "查 PACT-002 合同原文，给我违约金条款"),
        ("PACT-002a", "请引用违约金条款，查 PACT-002a 合同原文"),
        ("PACT-001", "查 PACT-001 合同原文，给我违约金条款"),
        ("", "查 PACT-002 原文，查 PACT-002a 原文，给我违约金条款"),
    ]:
        answer = site.client.post(QUERY, headers=finance, json=site.question(
            question, space_id=endpoint,
        ))
        assert_status(answer, 200)
        expected = [(f"{number}.md", clauses[number])] if number in clauses else []
        assert [(item["filename"], item["excerpt"]) for item in answer.json()["evidence"]] == expected
        assert "千分之九" not in answer.json()["answer"]
        for code, excerpt in clauses.items():
            assert (excerpt in answer.json()["answer"]) == (code == number)
        if number not in clauses:
            assert not answer.json().get("saveable")
        else:
            cases.append(answer.json())
            if number == "PACT-002" and question == "查 PACT-002 的违约金条款":
                refusal = contract_refusal(
                    site, finance, site.account("财务总监")["user_id"], answer.json(), "公开合同条款",
                )
    print(f"mixed certificate and clause modes={mixed_modes}")
    assert mixed_modes == [("partial", False)] * 3
    assert refusal == {"status": 409, "neutral": True, "audit": (1, 1, True), "unchanged": True}, refusal
    assert all(
        "documents" not in body.get("saveable", []) and body.get("follow_up") and readonly_hint(body)
        and all(item.get("read_only") is True for item in body["evidence"])
        for body in cases
    )


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_each_requested_certificate_owns_its_original_anchor(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    from tests.test_spec07_exploration_golden import seed_documents

    first = "交付复核凭证编号 RC-9 已签发。"
    other = "交付复核凭证编号 RC-10 已签发。"
    signed = "验收签字凭证编号 AC-8 已签发。"
    penalty = "违约金按日万分之三。"
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-certificate-clauses")
        seed_documents(site, [
            ["poc-a", "east", "PACT-007", "PACT-007:p1",
             f"合同编号：PACT-007\n{first}\n{other}\n{signed}\n{penalty}", first, False],
            ["poc-a", "east", "PACT-007a", "PACT-007a:p1",
             "合同编号：PACT-007a\n验收签字凭证编号 AC-7 已签发。", "验收签字凭证编号 AC-7 已签发。", False],
        ], plant="poc-a")
        finance = site.sign_in("财务总监")
        a = "交付复核凭证编号 RC-9"
        b = "交付复核凭证编号 RC-10"
        c = "验收签字凭证编号 AC-8"
        d = "验收签字凭证编号 AC-7"
        observed = []
        expected = []
        for parts, status, excerpts in (
            ([a, b, "违约金条款"], "partial", {first, other, penalty}),
            ([b, a], "partial", {first, other}),
            ([a, c], "partial", {first, signed}),
            ([c, a], "partial", {first, signed}),
            ([a, d], "partial", {first}),
            ([d, a, "违约金条款"], "partial", {first, penalty}),
            ([a, "交付复核凭证编号 RC-92"], "partial", {first}),
            ([a + "和" + c + "及违约金条款"], "partial", {first, signed, penalty}),
        ):
            question = "；".join(f"查 PACT-007 的{part}原文" for part in parts)
            query = site.question(question, space_id=site.seed["knowledge_space_id"])
            response = site.client.post(QUERY, headers=finance, json=query)
            assert_status(response, 200)
            answer = response.json()
            assert all(row["filename"] == "PACT-007.md" for row in answer["evidence"])
            can_save = "documents" in answer.get("saveable", [])
            observed.append((answer["status"], {row["excerpt"] for row in answer["evidence"]}, can_save))
            expected.append((status, excerpts, False))
        print(f"certificate groups={observed}")
        assert observed == expected


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_certificate_scope_and_number_lists_in_public_query(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    from tests.test_spec07_exploration_golden import seed_documents

    first = ("PACT-007.md", "交付复核凭证编号 RC-9 已签发。")
    second = ("PACT-007.md", "交付复核凭证编号 RC-10 已签发。")
    decoy = ("PACT-007.md", "交付复核凭证号 AC-7 已签发。")
    signed = ("PACT-007.md", "验收签字凭证号 AC-8 已签发。")
    penalty = ("PACT-007.md", "违约金按日万分之三。")
    other = ("PACT-008.md", "验收签字凭证号 AC-7 已归档。")
    content = "\n".join(pair[1] for pair in (first, second, decoy, signed, penalty))
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-certificate-scope")
        seed_documents(site, [
            ["poc-a", "east", "PACT-007", "PACT-007:p1", f"合同编号：PACT-007\n{content}", first[1], False],
            ["poc-a", "east", "PACT-008", "PACT-008:p1", f"合同编号：PACT-008\n{other[1]}", other[1], False],
        ], plant="poc-a")
        finance = site.sign_in("财务总监")
        delivery = "PACT-007 的交付复核凭证编号 RC-9"
        acceptance = "PACT-008 的验收签字凭证号 AC-7"
        cases = [
            ("PACT-007 的验收签字（凭证号 AC-7）", "partial", {decoy}),
            ("PACT-007 的验收签字对应的凭证号 RC-9", "partial", {first}),
            ("PACT-007 的验收签字（凭证号 AC-8）", "partial", {signed}),
            ("PACT-007 的交付复核对应的凭证号 RC-9", "partial", {first}),
            (f"{delivery} 和 RC-10", "partial", {first, second}),
            (f"{delivery} 和 RC-10 的", "partial", {first, second}),
            ("PACT-007 的交付复核凭证编号 RC-10、RC-9", "partial", {first, second}),
            (f"{delivery} 和 RC-11", "partial", {first}),
            (f"{delivery} 和 RC-10 及违约金条款", "partial", {first, second, penalty}),
            (f"{delivery} 和验收签字（凭证号 AC-8）", "partial", {first, signed}),
            (f"{delivery} 和验收签字对应的凭证号 AC-7", "partial", {first, decoy}),
            (f"{delivery} 和 {acceptance}", "partial", {first, other}),
            (f"{acceptance} 和 {delivery}", "partial", {first, other}),
            (f"{delivery} 和 PACT-008 的验收签字凭证号 AC-8", "partial", {first}),
            ("PACT-007 和 PACT-008 的验收签字凭证号 AC-7", "restricted", set()),
        ]
        failures = []
        for text, status, citations in cases:
            request = site.question(f"查 {text} 原文", space_id=site.seed["knowledge_space_id"])
            response = site.client.post(QUERY, headers=finance, json=request)
            assert_status(response, 200)
            body = response.json()
            actual = {(row["filename"], row["excerpt"]) for row in body["evidence"]}
            can_save = "documents" in body.get("saveable", [])
            print(text, body["status"], sorted(actual), can_save)
            if (body["status"], actual, can_save) != (status, citations, False):
                failures.append(text)
            for pair in (first, second, decoy, signed, penalty, other):
                if pair not in citations and pair[1] in body["answer"]:
                    failures.append(f"{text} 引用了 {pair[1]}")
        assert not failures, failures


def test_mixed_query_retains_only_the_in_scope_order_when_cash_is_too_wide(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.exploration import reads

    chair = site.sign_in("老板")
    order_question = f"查 {ORDER} 订单数量和已交付量"
    baseline = site.client.post(QUERY, headers=chair, json=site.question(order_question))
    assert_status(baseline, 200)
    verified = baseline.json()
    assert verified["metrics"] and verified["evidence"]
    monkeypatch.setattr(reads, "MAX_SCOPE_KEYS", 1)
    mixed = site.client.post(QUERY, headers=chair, json=site.question(f"查全厂回款和未收金额；{order_question}"))
    assert mixed.status_code == 200, mixed.json().get("detail")
    answer = mixed.json()
    assert answer["status"] == "partial"
    assert answer["metrics"] == verified["metrics"] and answer["evidence"] == verified["evidence"]
    assert any("请增加地区、月份或原单条件" in note for note in answer["limitations"])


def test_shared_month_bounds_both_tools_through_the_web_entry(site: Site) -> None:
    current = date.fromisoformat(site.seed["business_date"]).replace(day=1)
    prior = (current - timedelta(days=1)).replace(day=1)
    east = create_department(site.client, site.admin, "华东")["id"]
    specimens = [("PERIOD-P", prior.isoformat(), 3, 42), ("PERIOD-C", current.isoformat(), 18, 150)]
    land_sheet(site.client, site.admin, "contracts", [
        "contract_no", "customer_no", "contract_type", "signed_date", "contract_amount", "payment_node",
        "payment_trigger_date", "payment_due_date", "receivable_amount", "department_id",
    ], [(number, "HX-C01", "direct", day, 1000, "验收后付款", day, day, 1000, east)
        for number, day, _, _ in specimens])
    land_sheet(site.client, site.admin, "sales_orders", [
        "sales_order_no", "contract_no", "department_id", "order_quantity",
    ], [(f"SO-{number}", number, east, ordered) for number, _, ordered, _ in specimens])
    land_sheet(site.client, site.admin, "payments", ["payment_no", "contract_no", "payment_date", "payment_amount"],
               [(f"PAY-{number}", number, day, paid) for number, day, _, paid in specimens])
    response = site.client.post(QUERY, headers=site.sign_in("老板"), json=site.question(
        "核对回款；看订单数量，两项都只查华东上月",
    ))
    assert_status(response, 200)
    body = response.json()
    assert {step["tool"]: (step["region"], step["period"]) for step in body["plan"]} == {
        "receivables": ("华东", prior.isoformat()), "delivery": ("华东", prior.isoformat()),
    }
    metrics = {row["code"]: row["value"] for row in body["metrics"]}
    assert Decimal(metrics["paid_amount"]) == 42 and Decimal(metrics["order_quantity"]) == 3


def test_empty_order_and_department_scopes_do_not_fall_back_to_company_totals(site: Site) -> None:
    chair = site.sign_in("老板")
    create_department(site.client, site.admin, "华南")
    for question in ("查 SO-NO-MATCH-99 的订单数量及已交付量", "请核华南本月回款和未收"):
        response = site.client.post(QUERY, headers=chair, json=site.question(question))
        assert_status(response, 200)
        answer = response.json()
        assert answer["status"] in {"missing", "restricted"}
        assert not answer["metrics"] and not answer["evidence"] and not answer["follow_up"]


def test_monitor_with_missing_tool_scope_requires_a_new_verified_path(site: Site) -> None:
    chair = site.sign_in("老板")
    query = site.question(f"查全厂回款；查 {ORDER} 订单数量和已交付量")
    initial = site.client.post(QUERY, headers=chair, json=query)
    assert_status(initial, 200)
    saved = site.client.post(ASSETS, headers=chair, json={
        "kind": "monitor", "title": "回款与定向交付", "follow_up": initial.json()["follow_up"],
    })
    assert_status(saved, 201)
    asset_id = saved.json()["id"]
    with site.app.state.session_factory.begin() as db:
        asset = db.get(ExplorationAsset, asset_id)
        scopes = dict(asset.path["scopes"])
        assert scopes["delivery"]["order_no"] == ORDER
        del scopes["delivery"]
        asset.path = dict(asset.path, scopes=scopes)
    rerun = site.client.post(f"{ASSETS}/{asset_id}/run", headers=chair)
    assert_status(rerun, 409)
    observations = site.client.get(f"{ASSETS}/{asset_id}/observations", headers=chair)
    assert_status(observations, 200)
    assert not observations.json()["items"]


def test_margin_preview_refusal_preserves_the_cash_plan(site: Site) -> None:
    class OutsideScope:
        def query(self, _db, _context, _query):
            raise HTTPException(404, "测试行域外原单")

    site.app.state.margin = OutsideScope()
    uid = site.account("老板")["user_id"]

    def recheck(db):
        actor = background_web_context(db, site.id, uid)
        return replace(actor, permissions=actor.permissions | {"margin:read"})

    with site.app.state.session_factory() as db:
        context = recheck(db)
    runtime = site.app.state.exploration
    form = ExploreInput.model_validate(site.question(f"{RECEIVABLE_QUESTION} 另查不可见原单 PRIVATE-SO-01 的毛利。"))
    result = run(runtime.plan, context, form, recheck)
    assert [step["tool"] for step in result["plan"]] == ["receivables"] and result["follow_up"]
    assert "PRIVATE-SO-01" not in str(result)
    selected = form.model_copy(update={"follow_up": result["follow_up"]})
    for question in (selected, form):
        deliver = run(partial(runtime.prepare, context, question, recheck=recheck))
        with site.app.state.session_factory() as db:
            answer = deliver(db)
        assert answer["status"] == "partial" and answer["evidence"]
        assert any(metric["code"] == "overdue_receivables" for metric in answer["metrics"])
        assert not any(metric["code"] == "margin" for metric in answer["metrics"])
