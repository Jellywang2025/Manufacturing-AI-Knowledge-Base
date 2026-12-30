"""保存、重取、停用及授权证明都从真实 Web 入口校验。"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
from anyio import run
from fastapi import HTTPException
from sqlalchemy import literal, select

from app.core.policy import background_web_context
from app.infra.worker_queue import Queue
from app.modules.exploration.models import DraftSource
from app.modules.exploration.orders import AssistantStopSource, original
from app.modules.exploration.worker import KIND, execute, schedule
from app.modules.ontology.catalog import active_mapping_record
from app.modules.system.models import utc_now
from app.spec07_ports import ExploreInput
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_spec07_exploration_protected import (
    ORDER,
    QUERY,
    RECEIVABLE_QUESTION,
    Site,
    business_writes,
)
from tests.test_spec07_exploration_protected import (
    site as protected_site,
)
from tests.test_system_contract import API, assert_status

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
