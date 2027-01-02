"""#62 经营查证写入审计，通过公开入口核对独立数据库中的提交结果。"""

from collections.abc import Iterator
from threading import Event
from typing import cast

import pytest
from anyio import Event as AsyncEvent
from anyio import move_on_after
from fastapi.testclient import TestClient
from sqlalchemy import Row, Table, create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.modules.exploration.models import AssetEvent, DraftSource, ExplorationAsset
from app.modules.harness.models import Followup, HistoryEntry, Outbox, Proposal
from app.modules.ingestion.quality_models import DataGap
from app.modules.rule_assets.models import Asset as RuleAsset
from app.modules.rule_assets.models import AssetEvent as RuleEvent
from app.modules.rule_assets.models import AssetVersion as RuleVersion
from app.modules.system.models import AuditLog
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import (
    DRAFTS,
    QUERY,
    RECEIVABLE_QUESTION,
    Site,
    assert_pending,
    draft_intent,
    get,
    sandbox,
)
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
)

pytestmark = pytest.mark.slow
ASSETS = f"{API}/exploration/assets"
DENIED = "exploration.write.denied"
ASSET_CREATED = "exploration.asset.create"
ASSET_UPDATED = "exploration.asset.update"
DRAFT_CREATED = "exploration.draft.create"


@pytest.fixture
def audit_site(
    open_client: OpenClient, isolated_env: dict[str, str], request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Site]:
    # 纯经营用例不消费扫描件，避免识别和索引轮流抢占 SQLite 的唯一连接。
    if "reference_document" not in request.fixturenames:
        monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        client.base_url = "https://testserver"
        yield sandbox(client, admin_token(client, isolated_env), "hx-e1293-audit")


@pytest.fixture
def observer(audit_site: Site) -> Iterator[sessionmaker[Session]]:
    # 从独立连接验证持久化，避免同一 SQLite 连接读到请求未提交的结果。
    engine = create_engine(
        audit_site.app.state.database_engine.url, poolclass=NullPool, hide_parameters=True,
    )
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


def audit_checkpoint(observer: sessionmaker[Session]) -> int:
    with observer() as db:
        return db.scalar(select(func.max(AuditLog.id))) or 0


def assert_audit(
    site: Site,
    observer: sessionmaker[Session],
    since: int,
    request: PublicResponse,
    expected: tuple[str, ...],
    *,
    role: str | None = None,
    resource_id: int | None = None,
) -> None:
    with observer() as db:
        # 全库核对，避免用户或空间筛选掩盖错误归属的第二条记录。
        rows = db.scalars(select(AuditLog).where(
            AuditLog.id > since, AuditLog.action.startswith("exploration."),
        ).order_by(AuditLog.id)).all()

    response = site.client.get(AUDIT_LOGS, headers=site.admin, params={"limit": 200})
    assert response.status_code == 200
    page = response.json()
    assert len(page) == int(response.headers["X-Total-Count"]), "合成审计样本必须在同一页完整返回"
    visible = sorted(
        (item for item in page if item["id"] > since and item["action"].startswith("exploration.")),
        key=lambda item: item["id"],
    )
    api_actions = tuple(item["action"] for item in visible)
    db_actions = tuple(row.action for row in rows)
    assert (api_actions, db_actions) == (expected, expected)

    if expected:
        assert role is not None
        actor = site.account(role)["user_id"]
        request_id = request.headers["X-Request-ID"]
        for item, row in zip(visible, rows, strict=True):
            same_event = (
                item["id"] == row.id
                and item["user_id"] == row.user_id == actor
                and row.workspace_id == site.id
                and item["request_id"] == row.request_id == request_id
                and item["resource_id"] == row.resource_id
            )
            assert same_event, "审计接口和持久化记录必须对应同一真实主体、空间和请求"
            if row.action == DENIED:
                neutral = (
                    row.resource_id is None and row.diff is None and item["diff"] is None
                    and row.mcp_token_id is None and row.fde_mcp_token_id is None
                    and item["mcp_token_id"] is None and item["fde_mcp_token_id"] is None
                )
                assert neutral, "中性拒绝不应记录目标、业务快照或令牌"
            elif resource_id is not None:
                assert row.resource_id == resource_id


def business_state(observer: sessionmaker[Session]) -> dict[str, tuple[Row, ...]]:
    # 数据库由测试独占，比较整行可同时发现新增及原行被覆盖，包含业务版本与历史。
    models = (
        ExplorationAsset, AssetEvent, RuleAsset, RuleVersion, RuleEvent, DraftSource,
        Proposal, HistoryEntry, Outbox, Followup, DataGap,
    )
    with observer() as db:
        state = {}
        for model in models:
            table = cast(Table, model.__table__)
            state[table.name] = tuple(db.execute(select(table).order_by(table.c.id)))
        return state


def assert_business_unchanged(
    observer: sessionmaker[Session], before: dict[str, tuple[Row, ...]],
) -> None:
    after = business_state(observer)
    changed = [name for name in before if before[name] != after[name]]
    assert not changed, "拒绝或故障改变了业务表"


def receivables_result(site: Site, auth: dict[str, str]) -> JsonObject:
    response = site.client.post(QUERY, headers=auth, json=site.question(RECEIVABLE_QUESTION))
    assert response.status_code == 200
    result = response.json()
    assert result["saveable"] == ["receivables"]
    assert result["follow_up"]
    return result


def test_monitor_current_update_then_stale_update_audits_once(
    audit_site: Site, observer: sessionmaker[Session],
) -> None:
    site = audit_site
    role = "财务总监"
    finance = site.sign_in(role)
    source = receivables_result(site, finance)
    since = audit_checkpoint(observer)
    created = site.client.post(ASSETS, headers=finance, json={
        "kind": "monitor", "title": "回款核对", "follow_up": source["follow_up"],
    })
    assert created.status_code == 201
    receipt = created.json()
    assert receipt["version"] == 1
    asset_id = receipt["id"]
    assert_audit(site, observer, since, created, (ASSET_CREATED,), role=role, resource_id=asset_id)
    path = f"{ASSETS}/{asset_id}"

    since = audit_checkpoint(observer)
    updated = site.client.put(path, headers=finance, json={
        "version": 1, "title": "已核回款", "status": "disabled",
    })
    assert updated.status_code == 200
    assert_audit(site, observer, since, updated, (ASSET_UPDATED,), role=role, resource_id=asset_id)
    asset = get(site, finance, path)
    history = get(site, finance, f"{path}/history")
    assert (asset["version"], asset["status"], asset["title"]) == (2, "disabled", "已核回款")
    assert history["total"] == 2
    assert {item["version"] for item in history["items"]} == {1, 2}

    before = business_state(observer)
    since = audit_checkpoint(observer)
    stale = site.client.put(path, headers=finance, json={
        "version": 1, "title": "过期编辑", "status": "active",
    })
    assert stale.status_code == 409
    assert "版本" in stale.json()["detail"]
    detail_unchanged = get(site, finance, path) == asset
    history_unchanged = get(site, finance, f"{path}/history") == history
    assert detail_unchanged and history_unchanged
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, stale, (DENIED,), role=role)


@pytest.fixture
def reference_document(audit_site: Site) -> tuple[str, str, str]:
    # 通过上传入口等到原件识别、索引完成，再核验同一工作空间的一成一拒。
    contract = "PACT-285"
    old = "凭证号 RV-85 对应验收签字的旧记载有误。"
    corrected = "更正：凭证号 RV-85 对应到货交接复核。"
    original = f"合同编号：{contract}\n{old}\n{corrected}"
    seed_documents(
        audit_site, [["poc-a", "east", contract, f"{contract}:p1", original, old, True]], plant="poc-a",
    )
    return contract, old, corrected


def test_reference_only_guide_save_is_denied_and_audited(
    audit_site: Site, observer: sessionmaker[Session], reference_document: tuple[str, str, str],
) -> None:
    site = audit_site
    role = "财务总监"
    finance = site.sign_in(role)
    ordinary = receivables_result(site, finance)
    since = audit_checkpoint(observer)
    saved = site.client.post(ASSETS, headers=finance, json={
        "kind": "guide", "title": "回款查证", "follow_up": ordinary["follow_up"],
    })
    assert saved.status_code == 201
    assert saved.json()["status"] == "pending" and saved.json()["guide_id"]
    assert_audit(site, observer, since, saved, (ASSET_CREATED,), role=role,
                 resource_id=saved.json()["id"])

    contract, old, corrected = reference_document
    lookup = site.client.post(QUERY, headers=finance, json=site.question(
        f"查 {contract} 的凭证号 RV-85 原文", space_id=site.seed["knowledge_space_id"],
    ))
    assert lookup.status_code == 200
    source = lookup.json()
    assert source["status"] == "partial" and "documents" not in source["saveable"]
    assert source["follow_up"]
    expected_original = {item["excerpt"] for item in source["evidence"]} == {old, corrected}
    assert expected_original and all(row["page_no"] == 1 and row["bbox"] for row in source["evidence"])

    listing = get(site, finance, ASSETS)
    before = business_state(observer)
    since = audit_checkpoint(observer)
    denied = site.client.post(ASSETS, headers=finance, json={
        "kind": "guide", "title": "仅原文另存", "follow_up": source["follow_up"],
    })
    assert denied.status_code == 409
    listing_unchanged = get(site, finance, ASSETS) == listing
    assert listing_unchanged
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, denied, (DENIED,), role=role)


def test_read_only_actor_cannot_create_and_has_one_denial_audit(
    audit_site: Site, observer: sessionmaker[Session],
) -> None:
    site = audit_site
    role = "销售专员"
    sales = site.sign_in(role)
    looked_up = site.client.post(QUERY, headers=sales, json=site.question(RECEIVABLE_QUESTION))
    assert looked_up.status_code == 200
    source = looked_up.json()
    assert source["saveable"] == []
    listing = get(site, sales, ASSETS)
    before = business_state(observer)
    since = audit_checkpoint(observer)
    denied = site.client.post(ASSETS, headers=sales, json={
        "kind": "guide", "title": "只读角色另存",
        "follow_up": source["follow_up"] or "e1293-read-only",
    })
    assert denied.status_code == 403
    listing_unchanged = get(site, sales, ASSETS) == listing
    assert listing_unchanged
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, denied, (DENIED,), role=role)


def test_draft_denial_is_audited_once_and_valid_draft_is_not_denied(
    audit_site: Site, observer: sessionmaker[Session],
) -> None:
    site = audit_site
    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    intent = draft_intent(site, chair)
    before = business_state(observer)
    since = audit_checkpoint(observer)
    denied = site.client.post(DRAFTS, headers=sales, json=intent)
    assert denied.status_code == 403
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, denied, (DENIED,), role="销售专员")

    since = audit_checkpoint(observer)
    created = site.client.post(DRAFTS, headers=chair, json=intent)
    assert created.status_code == 201
    assert_pending(site, chair, created.json(), intent)
    assert_audit(site, observer, since, created, (DRAFT_CREATED,), role="老板")


def test_closed_draft_conflict_keeps_history_and_has_one_denial_audit(
    audit_site: Site, observer: sessionmaker[Session],
) -> None:
    site = audit_site
    chair = site.sign_in("老板")
    intent = draft_intent(site, chair)
    created = site.client.post(DRAFTS, headers=chair, json=intent)
    assert created.status_code == 201
    receipt = created.json()
    path = f"{API}/harness/proposals/{receipt['proposal_id']}"
    decided = site.client.post(f"{path}/decisions", headers=chair, json={
        "version": receipt["version"], "fact_version": receipt["fact_version"],
        "action": "reject", "reason": "合成演练，维持原单",
    })
    assert decided.status_code == 200
    card = get(site, chair, path)
    assert card["status"] == "rejected" and card["version"] == receipt["version"] + 1
    before = business_state(observer)
    since = audit_checkpoint(observer)

    denied = site.client.post(DRAFTS, headers=chair, json=intent)
    assert denied.status_code == 409
    card_unchanged = get(site, chair, path) == card
    assert card_unchanged
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, denied, (DENIED,), role="老板")


def test_unauthenticated_save_has_no_business_actor_or_write(
    audit_site: Site, observer: sessionmaker[Session],
) -> None:
    site = audit_site
    finance = site.sign_in("财务总监")
    source = receivables_result(site, finance)
    before = business_state(observer)
    since = audit_checkpoint(observer)
    denied = site.client.post(
        ASSETS, headers={"X-Workspace-Id": str(site.id)}, json={
            "kind": "monitor", "title": "未登录提交", "follow_up": source["follow_up"],
        },
    )
    assert denied.status_code == 401
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, denied, ())


def test_sqlite_ingress_timeout_before_auth_has_no_business_denial(
    audit_site: Site, observer: sessionmaker[Session],
) -> None:
    site = audit_site
    lock = site.app.state.sqlite_session_lock
    if lock is None:
        pytest.skip("本例只复现 SQLite 入站会话门闩")

    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    intent = draft_intent(site, chair)
    before = business_state(observer)
    since = audit_checkpoint(observer)
    reached = Event()
    portal = site.client.portal
    assert portal is not None
    release = portal.call(AsyncEvent)

    async def occupy_ingress() -> None:
        async with lock:
            reached.set()
            with move_on_after(3):
                await release.wait()

    holder = portal.start_task_soon(occupy_ingress)
    try:
        assert reached.wait(3)
        timed_out = site.client.post(DRAFTS, headers=sales, json=intent)
    finally:
        portal.call(release.set)
        holder.result(4)

    assert timed_out.status_code == 503
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, timed_out, ())


@pytest.mark.parametrize(
    ("failure", "status"),
    [(TimeoutError, 503), (RuntimeError, 500)],
    ids=["db-timeout", "system-error"],
)
def test_authenticated_draft_storage_failure_rolls_back_without_denial_audit(
    audit_site: Site, observer: sessionmaker[Session], failure: type[Exception], status: int,
) -> None:
    site = audit_site
    chair = site.sign_in("老板")
    intent = draft_intent(site, chair)
    before = business_state(observer)
    since = audit_checkpoint(observer)
    engine = site.app.state.database_engine
    reached = Event()

    def fail_first_audit_insert(_connection, _cursor, sql: str, *_args) -> None:
        if sql.lstrip().lower().startswith("insert into sys_audit_log ") and not reached.is_set():
            reached.set()
            raise failure("合成存储故障")

    # 仅在真实 SQL 写入边界注入一次故障，认证、业务操作和回滚仍走应用。
    event.listen(engine, "before_cursor_execute", fail_first_audit_insert)
    try:
        client = TestClient(site.app, base_url=str(site.client.base_url), raise_server_exceptions=False)
        try:
            response = client.post(DRAFTS, headers=chair, json=intent)
        finally:
            client.close()
    finally:
        event.remove(engine, "before_cursor_execute", fail_first_audit_insert)

    assert reached.is_set(), "请求应到达已核权草稿的审计写入"
    assert response.status_code == status
    assert "合成存储故障" not in response.text
    assert_business_unchanged(observer, before)
    assert_audit(site, observer, since, response, ())
