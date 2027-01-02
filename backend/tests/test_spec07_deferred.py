"""AC-02 e1334 的合同只读、可用资产与中间版本兼容。"""

from collections.abc import Iterator
from contextlib import contextmanager
from json import dumps

import pytest
from httpx2 import Response
from knowledge_qa_support import recognized
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.modules.exploration.models import AssetEvent, ExplorationAsset
from app.modules.rule_assets.models import Asset, AssetVersion
from app.modules.rule_assets.models import AssetEvent as GuideEvent
from app.modules.system.models import AuditLog
from app.modules.transfer_pack.models import PortableKey
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_contract_scope import (
    ASSETS,
    CONFIRM,
    DOCUMENTS,
    GUIDES,
    evidence,
    is_original_hit,
    query,
    source_form,
)
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import (
    RECEIVABLE,
    RECEIVABLE_QUESTION,
    Site,
    get,
    metrics,
    sandbox,
)
from tests.test_spec07_exploration_protected import (
    site as protected_site,
)
from tests.test_spec07_transfer_protected import exported
from tests.test_system_contract import API, JsonObject, OpenClient, admin_token, assert_status

CONTRACT = "PACT-941"
NUMBER = "HXRV-941"
MATTER = "物料到货复核"
OLD = f"凭证号 {NUMBER} 对应验收签字的旧记载有误。"
CORRECTION = f"更正：凭证号 {NUMBER} 对应{MATTER}，核对标记 ZXBOUND941。"
CLAUSE_CONTRACT = "PACT-942"
CLAUSE = "违约金按日万分之四，核对标记 ZXCLAUSE942。"
SOURCE_QUESTION = f"查 {CONTRACT} 的凭证号 {NUMBER} 原文"
CLAUSE_QUESTION = f"查 {CLAUSE_CONTRACT} 机密补充协议的违约金条款原文"
DELIVERY_QUESTION = "查 SO-001 订单数量和已交付数量"
ORIGINAL_MARKERS = (CONTRACT, NUMBER, MATTER, "ZXBOUND941", OLD, CORRECTION)
GENERAL_FILENAME = "巡检作业规程.md"
GENERAL_EXCERPT = "设备点检周期为七天，工位记录编号 ZXOPS941。"
GENERAL_QUESTION = "查巡检作业规程原文，关键词 设备点检周期"
BUSINESS_ROWS = (ExplorationAsset, AssetEvent, Asset, AssetVersion, GuideEvent)
operating_case = protected_site


@pytest.fixture
def case(open_client: OpenClient, isolated_env: dict[str, str]) -> Iterator[Site]:
    with open_client() as client:
        yield sandbox(client, admin_token(client, isolated_env), "hx-e1293-boundary")


@pytest.fixture
def originals(case: Site) -> dict[int, JsonObject]:
    return seed_documents(case, [
        ["boundary", "east", CONTRACT, f"{CONTRACT}:p1",
         f"合同编号：{CONTRACT}\n{OLD}\n{CORRECTION}", CORRECTION, True],
        ["boundary", "east", CLAUSE_CONTRACT, f"{CLAUSE_CONTRACT}:p1",
         f"合同编号：{CLAUSE_CONTRACT}\n{CLAUSE}", CLAUSE, True],
    ], plant="boundary")


@contextmanager
def independent_database(case: Site) -> Iterator[Session]:
    url = case.app.state.database_engine.url
    assert url.get_backend_name() == "sqlite" and url.database not in (None, ":memory:")
    engine = create_engine(url, poolclass=NullPool)
    try:
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()


def business_snapshot(case: Site) -> tuple:
    with independent_database(case) as db:
        return tuple(
            tuple(db.execute(
                select(model.__table__).order_by(model.id),
            ).tuples())
            for model in BUSINESS_ROWS
        )


def lookup(case: Site, auth: dict[str, str], question: str) -> JsonObject:
    response = query(case, auth, question)
    assert_status(response, 200)
    result: JsonObject = response.json()
    return result


def save(case: Site, auth: dict[str, str], body: JsonObject, title: str, *, kind: str = "guide") -> Response:
    key = body.get("follow_up")
    assert isinstance(key, str) and key, "须使用真实查证标识"
    return case.client.post(ASSETS, headers=auth, json={"kind": kind, "title": title, "follow_up": key})


def activate(case: Site, chair: dict[str, str], guide_id: int, version: int) -> Response:
    return case.client.post(
        f"{GUIDES}/{guide_id}/decisions", headers=chair, json={"version": version, "action": "activate"},
    )


def m4_list(case: Site, auth: dict[str, str], term: str = "") -> JsonObject:
    params = {"kind": "guide", "limit": "200"}
    if term:
        params["q"] = term
    response = case.client.get(GUIDES, headers=auth, params=params)
    assert_status(response, 200)
    result: JsonObject = response.json()
    return result


def listed(body: JsonObject, guide_id: int) -> bool:
    return any(row["id"] == guide_id for row in body["items"])


def consumed(case: Site, auth: dict[str, str], object_type: str) -> set[int]:
    response = case.client.get(f"{GUIDES}/guides", headers=auth, params={"object_type": object_type})
    assert_status(response, 200)
    return {row["asset_id"] for row in response.json()}


def rejection_audit(
    case: Site, response: Response, actor: int, allowed_actions: set[str],
) -> tuple[int, int, bool]:
    request_id = response.headers.get("X-Request-ID")
    if not request_id:
        return 0, 0, False
    public = case.client.get(
        f"{API}/system/audit-logs", headers=case.admin, params={"user_id": actor, "limit": 200},
    )
    assert_status(public, 200)
    api_entries = [item for item in public.json() if item["request_id"] == request_id]
    with independent_database(case) as db:
        rows = db.scalars(select(AuditLog).where(AuditLog.request_id == request_id)).all()
    if len(rows) != 1 or len(api_entries) != 1:
        return len(api_entries), len(rows), False
    row, item = rows[0], api_entries[0]
    # M4 的既有审计允许只记拒绝状态。探索拒绝两侧均不记变更快照。
    neutral_diff = row.diff is None or (
        row.action == "rule.asset.rejected"
        and row.diff == {"before": {}, "after": {"status": response.status_code}}
    )
    matches = (
        row.action in allowed_actions and row.user_id == actor and row.workspace_id == case.id
        and row.resource_id is None and neutral_diff and item["id"] == row.id
        and item["user_id"] == actor and item["action"] == row.action
        and item["resource_id"] is None and item["diff"] == row.diff
    )
    return len(api_entries), len(rows), matches


def readonly_hint(body: JsonObject) -> bool:
    return any(word in str(body.get("answer", "")) for word in ("只读", "仅供查阅", "人工核对"))


def record_http(label: str, response: Response) -> None:
    body = response.json() if response.content else None
    if isinstance(body, dict) and "follow_up" in body:
        body = {**body, "follow_up": "<REDACTED>" if body["follow_up"] else body["follow_up"]}
    print(dumps({"probe": label, "status": response.status_code, "body": body,
                 "request_id": response.headers.get("X-Request-ID")}, ensure_ascii=False))


def contract_refusal(
    case: Site, auth: dict[str, str], actor: int, body: JsonObject, title: str, *, kind: str = "guide",
) -> dict[str, object]:
    before = business_snapshot(case)
    count = get(case, auth, ASSETS)["total"]
    response = save(case, auth, body, title, kind=kind)
    record_http(f"只读保存 / {title}", response)
    result = response.json()
    audit = rejection_audit(case, response, actor, {"exploration.write.denied"})
    unchanged = business_snapshot(case) == before and get(case, auth, ASSETS)["total"] == count
    print(f"只读保存 / {title} 审计(API/DB/中性)={audit} 业务及历史不变={unchanged}")
    return {"status": response.status_code, "neutral": set(result) == {"detail"} and bool(result["detail"])
            and all(mark not in response.text for mark in (*ORIGINAL_MARKERS, CLAUSE)),
            "audit": audit, "unchanged": unchanged}


def assert_contract_refusal(checks: dict[str, object]) -> None:
    assert checks == {"status": 409, "neutral": True, "audit": (1, 1, True), "unchanged": True}, checks


def test_private_certificate_lookup_retains_corrections_without_confirmation(
    case: Site, originals: dict[int, JsonObject],
) -> None:
    owner, reader = case.sign_in("财务总监"), case.sign_in("销售总监")
    before = business_snapshot(case)
    result = lookup(case, owner, SOURCE_QUESTION)
    assert result["status"] == "partial" and "documents" not in result["saveable"]
    rows = evidence(result)
    assert {str(row["excerpt"]) for row in rows} == {OLD, CORRECTION}
    for row in rows:
        assert is_original_hit(row, originals)
        assert row["contract"] == CONTRACT and row["certificates"] == [NUMBER]
        context = row["context"]
        assert isinstance(context, str) and all(line in context for line in (OLD, CORRECTION))
        raw = get(case, owner, f"{DOCUMENTS}/{row['document_id']}")
        assert row["document_version"] == raw["version"]
    assert len({(row["document_id"], row["document_version"]) for row in rows}) == 1
    document = f"{DOCUMENTS}/{rows[0]['document_id']}"
    assert_status(case.client.get(f"{document}/preview", headers=owner), 200)
    assert_status(case.client.get(f"{document}/preview", headers=reader), 403, 404)
    forbidden = query(case, reader, SOURCE_QUESTION)
    assert_status(forbidden, 200)
    assert not evidence(forbidden.json()) and not forbidden.json().get("saveable")
    assert all(marker not in forbidden.text for marker in ORIGINAL_MARKERS)
    assert business_snapshot(case) == before, "查证、原件和无权读取不应写业务"
    checks = {
        "无确认选项": not any(row.get("confirmable") for row in rows) and not result.get("choices"),
        "无确认结论": not result.get("confirmation"),
    }
    checks["只读引文"] = all(row.get("read_only") is True for row in rows)
    checks["只读答复"] = readonly_hint(result)
    print(f"授权凭证原文 2 条，保留旧更正，read_only={[row.get('read_only') for row in rows]}")
    assert all(checks.values()), checks


def test_direct_confirmation_and_reference_save_are_two_neutral_denials(
    case: Site, originals: dict[int, JsonObject],
) -> None:
    assert len(originals) == 2
    owner = case.sign_in("财务总监")
    actor = case.account("财务总监")["user_id"]
    result = lookup(case, owner, SOURCE_QUESTION)
    assert "documents" not in result["saveable"]
    form, row = source_form(result, (CONTRACT, CORRECTION), NUMBER, MATTER)
    assert row and form["follow_up"]
    before = business_snapshot(case)
    public_count = get(case, owner, ASSETS)["total"]
    confirmed = case.client.post(CONFIRM, headers=owner, json=form)
    refused = save(case, owner, result, "拒绝写入探针")
    responses = (confirmed, refused)
    record_http("凭证直接确认", confirmed)
    record_http("凭证直接保存", refused)
    audits = [rejection_audit(case, response, actor, {"exploration.write.denied"}) for response in responses]
    checks = {
        "确认和保存 HTTP": tuple(response.status_code for response in responses),
        "签发标识或内容": tuple(
            bool({"follow_up", "confirmation"} & response.json().keys()) for response in responses
        ),
        "中性回应": tuple(
            set(response.json()) == {"detail"} and bool(response.json()["detail"])
            and all(marker not in response.text for marker in ORIGINAL_MARKERS)
            for response in responses
        ),
        "API与库审计": audits,
        "两笔请求": len({response.headers.get("X-Request-ID") for response in responses}),
        "无误写": get(case, owner, ASSETS)["total"] == public_count and business_snapshot(case) == before,
    }
    assert checks == {
        "确认和保存 HTTP": (409, 409),
        "签发标识或内容": (False, False),
        "中性回应": (True, True),
        "API与库审计": [(1, 1, True), (1, 1, True)],
        "两笔请求": 2,
        "无误写": True,
    }, checks


def test_mixed_query_still_saves_only_independently_verified_tool(
    case: Site, originals: dict[int, JsonObject],
) -> None:
    owner, chair = case.sign_in("财务总监"), case.sign_in("老板")
    standalone = lookup(case, owner, RECEIVABLE_QUESTION)
    mixed = lookup(case, owner, f"{SOURCE_QUESTION}；另{RECEIVABLE_QUESTION}")
    assert any(is_original_hit(row, originals) and row["excerpt"] == CORRECTION for row in evidence(mixed))
    expected = metrics(standalone)[RECEIVABLE]
    assert expected is not None and metrics(mixed)[RECEIVABLE] == expected
    saveable = set(mixed["saveable"])
    response = save(case, owner, mixed, "混合提问仅存回款")
    assert_status(response, 201)
    asset, guide = response.json()["id"], response.json()["guide_id"]
    owner_view = get(case, owner, f"{ASSETS}/{asset}")
    shared = get(case, chair, f"{GUIDES}/{guide}")
    with independent_database(case) as db:
        path = db.get_one(ExplorationAsset, asset).path
    route = path["route"]
    checks = {
        "独立工具资格": saveable == {"receivables"},
        "只读证据和提示": all(
            row.get("read_only") is True for row in evidence(mixed) if row.get("source") == "document"
        ) and readonly_hint(mixed),
        "安全模板": shared["title"] == "回款查证指导书",
        "无确认": all("confirmation" not in data for data in (owner_view, shared, path)),
        "独立持久工具": isinstance(route, dict) and route["tools"] == ["receivables"],
        "无原问及证据": all(
            marker not in str(data) for data in (owner_view, shared, path)
            for marker in (*ORIGINAL_MARKERS, SOURCE_QUESTION)
        ),
    }
    print(f"混合回款 HTTP={response.status_code} 持久及回读探针={checks}")
    assert all(checks.values()), checks


def test_ordinary_clause_guide_and_monitor_keep_their_published_paths(
    case: Site, originals: dict[int, JsonObject],
) -> None:
    assert len(originals) == 2
    owner = case.sign_in("财务总监")
    actor = case.account("财务总监")["user_id"]
    reply = query(case, owner, CLAUSE_QUESTION)
    assert_status(reply, 200)
    record_http("私有普通合同原文查证", reply)
    clause = reply.json()
    assert clause["status"] == "ok"
    assert any(row["excerpt"] == CLAUSE for row in evidence(clause))
    outcomes = [
        contract_refusal(case, owner, actor, clause, f"普通合同拒存 {kind}", kind=kind)
        for kind in ("guide", "monitor")
    ]
    assert all(
        check == {"status": 409, "neutral": True, "audit": (1, 1, True), "unchanged": True}
        for check in outcomes
    ), outcomes
    assert all(row.get("read_only") is True for row in evidence(clause)) and readonly_hint(clause)
    assert "documents" not in clause["saveable"]


def test_reviewed_general_document_keeps_private_title_and_published_guide(case: Site) -> None:
    owner, chair, reader, manager = (
        case.sign_in(role) for role in ("财务总监", "老板", "销售总监", "商务专员")
    )
    space = case.seed["knowledge_space_id"]
    uploaded = case.client.post(
        f"{API}/knowledge/spaces/{space}/documents", headers=manager,
        data={"metadata": dumps({"version": "规程第一版", "status": "ACTIVE", "scope_type": "COMPANY"})},
        files={"file": (GENERAL_FILENAME, f"# 巡检作业规程\n\n{GENERAL_EXCERPT}".encode(), "text/markdown")},
    )
    assert_status(uploaded, 201)
    document = uploaded.json()["id"]
    original = recognized(case.client, manager, document)
    assert any(GENERAL_EXCERPT == line["text"] for page in original["pages"] for line in page["lines"])
    wait_for_template_indexes(case.client, {document})
    version = get(case, manager, f"{DOCUMENTS}/{document}")["version"]
    assert isinstance(version, str) and version
    purpose = case.client.put(f"{DOCUMENTS}/{document}/purpose", headers=manager, json={
        "purpose": "general", "version": version, "reviewed": True,
    })
    record_http("管理人登记已核实一般资料", purpose)
    assert_status(purpose, 204)
    clause = lookup(case, owner, GENERAL_QUESTION)
    assert "documents" in clause["saveable"]
    assert any(
        row.get("excerpt") == GENERAL_EXCERPT and row.get("read_only") is False for row in evidence(clause)
    )
    title = "本人私有指导书 " + GENERAL_EXCERPT
    response = save(case, owner, clause, title)
    assert_status(response, 201)
    receipt = response.json()
    guide = receipt["guide_id"]
    private = get(case, owner, f"{ASSETS}/{receipt['id']}")
    assert private["title"] == title and "confirmation" not in private
    assert_status(case.client.get(f"{ASSETS}/{receipt['id']}", headers=reader), 404)
    assert_status(case.client.get(f"{GUIDES}/{guide}", headers=reader), 404)
    pending = get(case, chair, f"{GUIDES}/{guide}")
    assert pending["title"] == "原文查证指导书" and pending["status"] == "pending"
    assert_status(activate(case, owner, guide, receipt["version"]), 403, 404)
    approval = activate(case, chair, guide, receipt["version"])
    assert_status(approval, 200)
    shared = get(case, reader, f"{GUIDES}/{guide}")
    visible = m4_list(case, reader, pending["title"])
    hidden = m4_list(case, reader, "ZXOPS941")
    assert shared["status"] == "active" and shared["title"] == pending["title"]
    assert listed(visible, guide) and not listed(hidden, guide)
    assert guide in consumed(case, reader, pending["object_type"])
    assert all("ZXOPS941" not in str(data) and GENERAL_EXCERPT not in str(data) for data in (shared, visible))


def test_ordinary_receivables_monitor_keeps_its_run_and_disable(operating_case: Site) -> None:
    case = operating_case
    owner, reader = case.sign_in("财务总监"), case.sign_in("销售总监")
    baseline = lookup(case, owner, RECEIVABLE_QUESTION)
    monitor = save(case, owner, baseline, "普通回款监控", kind="monitor")
    assert_status(monitor, 201)
    url = f"{ASSETS}/{monitor.json()['id']}"
    run = case.client.post(f"{url}/run", headers=owner)
    assert_status(run, 200)
    assert metrics(run.json()) == metrics(baseline)
    assert_status(case.client.get(url, headers=reader), 404)
    stopped = case.client.put(url, headers=owner, json={
        "title": "普通回款监控", "version": monitor.json()["version"], "status": "disabled",
    })
    assert_status(stopped, 200)
    assert stopped.json()["status"] == "disabled"
    assert_status(case.client.post(f"{url}/run", headers=owner), 409)


def legacy_confirmation(case: Site, owner: dict[str, str]) -> JsonObject:
    lookup_result = lookup(case, owner, SOURCE_QUESTION)
    _, source = source_form(lookup_result, (CONTRACT, CORRECTION), NUMBER, MATTER)
    assert source
    # 按旧持久化形状布置一条合成记录。旧物料的索引及权限修订引用
    # 不供本期使用，保留非空的历史内容和真实可定位的同厂合成原文。
    return {
        "actor_id": case.account("财务总监")["user_id"], "actor_name": "历史财务审批人",
        "confirmed_at": "2026-12-20T08:00:00+00:00", "contract": CONTRACT,
        "certificate": NUMBER, "matter": MATTER,
        "hit": {
            "source": source, "space": source["space_id"], "document": source["document_id"],
            "stamp": [1, source["document_version"], 0],
            "revision": "archived-legacy-index", "access_revision": [0, 0],
        },
    }


@pytest.mark.parametrize("legacy_status", ["pending", "active"])
def test_legacy_guide_is_removed_from_business_but_retains_authorized_history(
    case: Site, originals: dict[int, JsonObject], legacy_status: str,
) -> None:
    assert len(originals) == 2
    check_legacy_guide(case, legacy_status, with_confirmation=True)


@pytest.mark.parametrize("legacy_status", ["pending", "active"])
def test_unreleased_document_guide_without_provenance_is_historical_only(
    case: Site, legacy_status: str,
) -> None:
    check_legacy_guide(case, legacy_status, with_confirmation=False)


def old_document_route(row: ExplorationAsset) -> JsonObject:
    route = row.path["route"]
    assert isinstance(route, dict)
    return {**row.path, "route": {**route, "tools": ["documents"]}, "question": CLAUSE_QUESTION, "scopes": {}}


def check_legacy_guide(case: Site, legacy_status: str, *, with_confirmation: bool) -> None:
    owner, chair, reader = (case.sign_in(role) for role in ("财务总监", "老板", "销售总监"))
    ordinary = save(case, owner, lookup(case, owner, DELIVERY_QUESTION), "保留的普通指导书")
    assert_status(ordinary, 201)
    normal = ordinary.json()
    assert_status(activate(case, chair, normal["guide_id"], normal["version"]), 200)
    normal_record = get(case, reader, f"{GUIDES}/{normal['guide_id']}")

    title = "旧本人私有指导书"
    old = save(case, owner, lookup(case, owner, RECEIVABLE_QUESTION), title)
    assert_status(old, 201)
    asset, guide, version = (old.json()[key] for key in ("id", "guide_id", "version"))
    private_path, shared_path = f"{ASSETS}/{asset}", f"{GUIDES}/{guide}"
    if legacy_status == "active":
        assert_status(activate(case, chair, guide, version), 200)
    record = get(case, chair, shared_path)
    shared_title, object_type = record["title"], record["object_type"]
    assert record["status"] == legacy_status and listed(m4_list(case, chair, shared_title), guide)
    assert normal["guide_id"] in consumed(case, reader, normal_record["object_type"])
    assert (guide in consumed(case, reader, object_type)) == (legacy_status == "active")
    previous_package, _ = exported(case.client, case.admin, ["guides"])
    with independent_database(case) as db:
        codes = {row.native_id: row.code for row in db.scalars(select(PortableKey).where(
            PortableKey.workspace_id == case.id, PortableKey.kind == "guide",
            PortableKey.native_id.in_((guide, normal["guide_id"])),
        ))}
    assert set(codes) == {guide, normal["guide_id"]} and len(set(codes.values())) == 2
    assert set(codes.values()) <= {item["code"] for item in previous_package["sections"]["guides"]}

    actor_id = case.account("财务总监")["user_id"]
    decision = legacy_confirmation(case, owner) if with_confirmation else None
    with independent_database(case) as db, db.begin():
        row = db.get_one(ExplorationAsset, asset)
        old_path = old_document_route(row)
        if decision is not None:
            old_path["confirmation"] = decision
        row.path = old_path
    before = business_snapshot(case)

    review_queue = get(case, chair, f"{GUIDES}/pending?limit=200")
    shared_reads = [case.client.get(shared_path, headers=auth) for auth in (owner, chair, reader)]
    private = case.client.get(private_path, headers=owner)
    stranger = case.client.get(private_path, headers=reader)
    private_view = private.json() if private.status_code == 200 else {}
    history = get(case, owner, f"{private_path}/history")
    assert history["items"], "原个人历史应可查"
    personal_event = get(case, owner, f"{private_path}/history/{history['items'][0]['id']}")
    assert personal_event["after"]["id"] == asset and personal_event["actor_id"] == actor_id
    assert_status(case.client.get(f"{private_path}/history", headers=reader), 404)
    chair_history = get(case, chair, f"{shared_path}/events")
    assert chair_history["items"], "原审批历史应可查"
    guide_event = get(case, chair, f"{shared_path}/events/{chair_history['items'][0]['id']}")
    assert guide_event["id"] == chair_history["items"][0]["id"]
    versions = get(case, chair, f"{shared_path}/versions")
    assert versions["items"], "原模板版本应可查"
    package, _ = exported(case.client, case.admin, ["guides"])
    exported_codes = {item["code"] for item in package["sections"]["guides"]}
    with independent_database(case) as db:
        stored = db.get_one(ExplorationAsset, asset)
        stored_guide = db.get_one(Asset, guide)
        retained = stored.path == old_path and stored_guide.status == legacy_status

    checks = {
        "业务列表无旧模板": not any(listed(m4_list(case, auth), guide) for auth in (chair, reader)),
        "业务搜索无旧模板": not any(
            listed(m4_list(case, auth, shared_title), guide) for auth in (chair, reader)
        ),
        "审批队列无旧模板": not any(row["asset_id"] == guide for row in review_queue["items"]),
        "经营详情均不可用": all(response.status_code == 404 for response in shared_reads),
        "无消费": guide not in consumed(case, reader, object_type),
        "迁厂排除旧模板": codes[guide] not in exported_codes,
        "迁厂保留普通模板": codes[normal["guide_id"]] in exported_codes,
        "普通模板仍可消费": normal["guide_id"] in consumed(case, reader, normal_record["object_type"]),
        "本人延期详情": private.status_code == 200 and private_view.get("id") == asset
        and private_view.get("title") == title and private_view.get("status") == "deferred"
        and "confirmation" not in private_view and not private_view.get("guide_id"),
        "他人无权": stranger.status_code == 404,
        "历史只留安全内容": all(
            marker not in str(data)
            for data in (history, personal_event, chair_history, guide_event, versions, private_view)
            for marker in (*ORIGINAL_MARKERS, "confirmation")
        ),
        "业务拒绝不会泄露": all(
            marker not in response.text for response in (*shared_reads, stranger)
            for marker in ORIGINAL_MARKERS
        ),
        "合成库未删除": retained,
    }
    if legacy_status == "pending":
        refused = activate(case, chair, guide, version)
        actor = case.account("老板")["user_id"]
        record_http("旧待审 M4 激活", refused)
        checks["旧待审激活拒绝"] = refused.status_code in {404, 409}
        checks["旧待审拒绝审计"] = rejection_audit(
            case, refused, actor, {"rule.asset.rejected", "exploration.write.denied"},
        ) == (1, 1, True)
    checks["业务与版本历史未变化"] = business_snapshot(case) == before
    print(f"M4 {legacy_status} 旧确认={with_confirmation} 旧经营详情 HTTP={[response.status_code for response in shared_reads]} "
          f"旧本人详情 HTTP={private.status_code}")
    assert all(checks.values()), checks


def test_unreleased_document_monitor_without_provenance_cannot_rerun(case: Site) -> None:
    owner, reader = case.sign_in("财务总监"), case.sign_in("销售总监")
    answer = lookup(case, owner, RECEIVABLE_QUESTION)
    created = save(case, owner, answer, "中间版本资料监控", kind="monitor")
    assert_status(created, 201)
    asset = created.json()["id"]
    path = f"{ASSETS}/{asset}"
    before_conversion = case.client.post(f"{path}/run", headers=owner)
    assert_status(before_conversion, 200)
    assert metrics(before_conversion.json()) == metrics(answer)
    owners_history = get(case, owner, f"{path}/history")
    assert owners_history["items"]
    with independent_database(case) as db, db.begin():
        row = db.get_one(ExplorationAsset, asset)
        old_path = old_document_route(row)
        row.path = old_path
    before = business_snapshot(case)
    observations = get(case, owner, f"{path}/observations")
    with independent_database(case) as db:
        stored_before = db.get_one(ExplorationAsset, asset)
        last_run = stored_before.last_run_at
    detail = get(case, owner, path)
    refused = case.client.post(f"{path}/run", headers=owner)
    record_http("无来源旧资料监控重跑", refused)
    actor = case.account("财务总监")["user_id"]
    denied = rejection_audit(case, refused, actor, {"exploration.write.denied"})
    assert_status(case.client.get(path, headers=reader), 404)
    assert get(case, owner, f"{path}/history") == owners_history
    with independent_database(case) as db:
        stored = db.get_one(ExplorationAsset, asset)
        retained = stored.path == old_path and stored.last_run_at == last_run
    assert {
        "status": detail["status"], "run": refused.status_code, "retained": retained, "audit": denied,
        "observations_unchanged": get(case, owner, f"{path}/observations") == observations,
        "business_unchanged": business_snapshot(case) == before,
    } == {
        "status": "deferred", "run": 409, "retained": True, "audit": (1, 1, True),
        "observations_unchanged": True, "business_unchanged": True,
    }
