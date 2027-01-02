"""AC-02。真实会话在等待经营写事务时注销，应以认证失败退出。"""

import json
from asyncio import Lock
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Literal, cast
from unittest.mock import patch

import pytest
from anyio import Event as AsyncEvent
from anyio import fail_after
from sqlalchemy import Table, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.audit_actions import audit_request
from app.exploration_asset import ExplorationSource
from app.modules.exploration.models import AssetEvent, ExplorationAsset, MonitorObservation
from app.modules.system.models import AuditLog, WebSessionRevocation
from tests.test_spec07_exploration_protected import DRAFTS, INBOX, Site, draft_intent, get, sandbox
from tests.test_spec07_write_audit import (
    ASSET_CREATED,
    ASSET_UPDATED,
    ASSETS,
    DENIED,
    audit_checkpoint,
    business_state,
    observer,
    receivables_result,
)
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
)

__all__ = ["observer"]
pytestmark = pytest.mark.slow
FINANCE = "财务总监"
SALES = "销售专员"
CHAIR = "老板"
LOGOUT = f"{API}/auth/logout"
PROFILE = f"{API}/auth/me"
AUTH_DETAIL = "登录凭证无效或已过期"


@pytest.fixture
def audit_site(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Site]:
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        client.base_url = "https://testserver"
        yield sandbox(client, admin_token(client, isolated_env), "hx-e1369-lock-auth")


def save_form(site: Site, auth: dict[str, str], title: str) -> JsonObject:
    source = receivables_result(site, auth)
    return {"kind": "monitor", "title": title, "follow_up": source["follow_up"]}


def create_monitor(site: Site, auth: dict[str, str]) -> PublicResponse:
    response = site.client.post(ASSETS, headers=auth, json=save_form(site, auth, "回款历史见证"))
    assert response.status_code == 201
    assert response.json()["version"] == 1
    return response


def monitor_view(site: Site, auth: dict[str, str], path: str) -> JsonObject:
    return {
        "list": get(site, auth, ASSETS),
        "detail": get(site, auth, path),
        "history": get(site, auth, f"{path}/history"),
    }


def persisted_state(observer: sessionmaker[Session]) -> dict[str, tuple[object, ...]]:
    state: dict[str, tuple[object, ...]] = dict(business_state(observer))
    with observer() as db:
        for model in (ExplorationSource, MonitorObservation):
            table = cast(Table, model.__table__)
            state[table.name] = tuple(db.execute(select(table).order_by(model.id)))
    return state


def revocation_count(observer: sessionmaker[Session]) -> int:
    with observer() as db:
        return db.scalar(select(func.count()).select_from(WebSessionRevocation)) or 0


def evidence(tmp_path: Path, name: str, value: JsonObject) -> None:
    (tmp_path / f"{name}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


def receipt(response: PublicResponse) -> JsonObject:
    return {
        "status": response.status_code,
        "request_id": response.headers.get("X-Request-ID"),
        "method": response.request.method,
        "path": response.request.url.path,
        "bearer_challenge": response.headers.get("WWW-Authenticate") == "Bearer",
        "detail": response.json().get("detail") if response.status_code in (401, 403, 409, 503) else None,
    }


def audit_rows(
    site: Site, observer: sessionmaker[Session], since: int, *responses: PublicResponse,
) -> JsonObject:
    ids = {response.headers["X-Request-ID"] for response in responses}
    with observer() as db:
        rows = db.scalars(select(AuditLog).where(
            AuditLog.id > since,
            AuditLog.request_id.in_(ids) | AuditLog.action.startswith("exploration."),
        ).order_by(AuditLog.id)).all()
    public = site.client.get(AUDIT_LOGS, headers=site.admin, params={"limit": 200})
    assert public.status_code == 200
    page = public.json()
    assert len(page) == int(public.headers["X-Total-Count"])
    return {
        "database": [{
            "id": row.id, "action": row.action, "request_id": row.request_id,
            "user_id": row.user_id, "resource_id": row.resource_id, "workspace_id": row.workspace_id,
            "has_diff": row.diff is not None,
            "has_token": row.mcp_token_id is not None or row.fde_mcp_token_id is not None,
        } for row in rows],
        "public": [{
            "id": row["id"], "action": row["action"], "request_id": row["request_id"],
            "user_id": row["user_id"], "resource_id": row["resource_id"],
            "has_diff": row["diff"] is not None,
            "has_token": row["mcp_token_id"] is not None or row["fde_mcp_token_id"] is not None,
        } for row in reversed(page) if row["id"] > since and (
            row["request_id"] in ids or row["action"].startswith("exploration.")
        )],
    }


def assert_audit_reads(site: Site, result: JsonObject) -> None:
    rows = result["database"]
    assert all(row["workspace_id"] == site.id for row in rows)
    comparable = [{key: value for key, value in row.items() if key != "workspace_id"} for row in rows]
    assert sorted(result["public"], key=lambda row: row["id"]) == comparable


def assert_audit_for(
    rows: list[JsonObject], response: PublicResponse, action: str, actor: int, resource: int | None = None,
) -> None:
    matches = [row for row in rows if row["request_id"] == response.headers["X-Request-ID"]]
    assert len(matches) == 1
    [row] = matches
    assert (row["action"], row["user_id"], row["resource_id"]) == (action, actor, resource)
    if action == DENIED:
        assert not row["has_diff"] and not row["has_token"]


def logout_while_waiting(
    site: Site, auth: dict[str, str], path: str, form: JsonObject, tmp_path: Path,
) -> tuple[PublicResponse, PublicResponse, list[str]]:
    engine = site.app.state.database_engine
    assert engine.dialect.name == "sqlite"
    lock: Lock = site.app.state.sqlite_session_lock
    portal = site.client.portal
    assert portal is not None
    reached_entry = Event()
    finish_entry = Event()
    holder_acquired = Event()
    release_holder = portal.call(AsyncEvent)
    timeline: list[str] = []
    arrivals: list[str | None] = []
    arrival_signals = (Event(), Event(), Event())
    acquire = lock.acquire
    first_responses: JsonObject = {}
    writer_id: str | None = None
    logout_id: str | None = None

    def pause_entry_checkin(_connection: object, _record: object) -> None:
        nonlocal writer_id
        trace = audit_request.get()
        if writer_id is None and trace is not None:
            writer_id = trace.request_id
            timeline.append("entry_connection_checkin")
            reached_entry.set()
            assert finish_entry.wait(3), "入口释放同步点超时"

    def record_sql(
        _connection: object, _cursor: object, sql: str, *_args: object,
    ) -> None:
        nonlocal logout_id
        trace = audit_request.get()
        if writer_id is None or trace is None:
            return
        statement = " ".join(sql.casefold().split())
        if statement.startswith("insert into sys_web_session_revocation "):
            logout_id = trace.request_id
            timeline.append("logout_revocation_insert")
        if trace.request_id == writer_id:
            if statement.startswith("update sys_workspace set id=sys_workspace.id"):
                timeline.append("draft_workspace_write_lock")
            elif statement.startswith("insert into exploration_stop "):
                timeline.append("draft_source_insert")
            elif statement.startswith("select sys_workspace.id from sys_workspace"):
                timeline.append("workspace_lock_query")
            elif statement.startswith("select sys_web_session_revocation.identifier"):
                timeline.append("writer_revocation_recheck")

    def record_commit(_session: Session) -> None:
        trace = audit_request.get()
        if trace and trace.request_id == logout_id:
            timeline.append("logout_commit")

    async def hold_sqlite_gate() -> None:
        async with lock:
            timeline.append("holder_acquired")
            holder_acquired.set()
            with fail_after(5):
                await release_holder.wait()
            timeline.append("holder_released")

    async def observe_acquire() -> bool:
        # 用入口事务的归还点排除首次获取。交接给 FIFO 等待者时 locked() 可暂为假。
        observe = writer_id is not None and len(arrivals) < len(arrival_signals)
        trace = audit_request.get()
        request_id = trace.request_id if trace else None
        if observe:
            arrivals.append(request_id)
            arrival_signals[len(arrivals) - 1].set()
        acquired = await acquire()
        if observe and request_id == writer_id:
            timeline.append("writer_gate_acquired")
        return acquired

    def post(name: str, url: str, body: JsonObject | None = None) -> PublicResponse:
        response = site.client.post(url, headers=auth, json=body)
        first_responses[name] = receipt(response)
        return response

    event.listen(engine, "checkin", pause_entry_checkin)
    event.listen(engine, "after_cursor_execute", record_sql)
    event.listen(Session, "after_commit", record_commit)
    try:
        with patch.object(lock, "acquire", observe_acquire), ThreadPoolExecutor(max_workers=2) as threads:
            write = threads.submit(post, "write", path, form)
            holder = None
            try:
                assert reached_entry.wait(3), "业务提交未到达入口认证读事务的返还点"
                holder = portal.start_task_soon(hold_sqlite_gate)
                assert arrival_signals[0].wait(3), "真实闸的持有者未进入队列"
                logout = threads.submit(post, "logout", LOGOUT)
                assert arrival_signals[1].wait(3), "公开注销未进入真实闸队列"
                timeline.append("logout_queued_before_writer")
                finish_entry.set()
                assert holder_acquired.wait(3)
                assert arrival_signals[2].wait(3), "经营写事务未进入真实闸队列"
                timeline.append("logout_and_writer_waiting_on_sqlite_gate")
            finally:
                finish_entry.set()
                portal.call(release_holder.set)
                if holder is not None:
                    holder.result(4)
            logout_response = logout.result(4)
            write_response = write.result(4)
            assert writer_id == write_response.headers["X-Request-ID"]
            assert logout_id == logout_response.headers["X-Request-ID"]
            assert arrivals == [None, logout_id, writer_id]
            return logout_response, write_response, timeline
    finally:
        event.remove(Session, "after_commit", record_commit)
        event.remove(engine, "after_cursor_execute", record_sql)
        event.remove(engine, "checkin", pause_entry_checkin)
        evidence(tmp_path, "first-responses", first_responses)
        evidence(tmp_path, "lock-order", {
            "steps": timeline, "queued_request_ids": arrivals,
            "write_id": writer_id, "logout_id": logout_id,
        })


def assert_unauthenticated(response: PublicResponse) -> None:
    assert response.status_code == 401
    assert response.headers.get("WWW-Authenticate") == "Bearer"
    assert response.json().get("detail") == AUTH_DETAIL


def assert_unchanged(
    site: Site, observer: sessionmaker[Session], tmp_path: Path, since: int,
    before: dict[str, tuple[object, ...]], original: JsonObject, current: JsonObject,
    response: PublicResponse, *other: PublicResponse, **extra: object,
) -> JsonObject:
    after = persisted_state(observer)
    changed_tables = [name for name in before if before[name] != after[name]]
    audits = audit_rows(site, observer, since, response, *other)
    evidence(tmp_path, "outcome", {
        "write": receipt(response), "other_requests": [receipt(item) for item in other],
        "changed_business_tables": changed_tables,
        "business_row_counts_before": {name: len(rows) for name, rows in before.items()},
        "business_row_counts_after": {name: len(rows) for name, rows in after.items()},
        "public_unchanged": sorted(name for name in original if original[name] == current[name]),
        "public_asset_version_before": original["detail"]["version"],
        "public_asset_version_after": current["detail"]["version"],
        "history_versions_before": sorted(row["version"] for row in original["history"]["items"]),
        "history_versions_after": sorted(row["version"] for row in current["history"]["items"]),
        "audit": audits, **extra,
    })
    assert original == current
    assert not changed_tables, "拒绝请求不得改变任何业务表"
    assert_audit_reads(site, audits)
    return audits


@pytest.mark.parametrize("kind", ["asset", "draft"], ids=["LA01-asset", "LA02-draft"])
def test_ac02_lock_wait_logout_is_authentication_failure(
    audit_site: Site, observer: sessionmaker[Session], tmp_path: Path, kind: Literal["asset", "draft"],
) -> None:
    site = audit_site
    role = FINANCE if kind == "asset" else CHAIR
    auth = site.sign_in(role)
    witness = site.sign_in(role)
    existing = create_monitor(site, witness).json()
    monitor = f"{ASSETS}/{existing['id']}"
    path, form = (
        (ASSETS, save_form(site, auth, "等待写入的新回款监控")) if kind == "asset"
        else (DRAFTS, draft_intent(site, auth))
    )
    prior = monitor_view(site, witness, monitor)
    if kind == "draft":
        prior["inbox"] = get(site, witness, f"{INBOX}?kind=proposal")
    before = persisted_state(observer)
    revoked_before = revocation_count(observer)
    since = audit_checkpoint(observer)

    logout, response, timeline = logout_while_waiting(site, auth, path, form, tmp_path)

    old_profile = site.client.get(PROFILE, headers=auth)
    current = monitor_view(site, witness, monitor)
    if kind == "draft":
        current["inbox"] = get(site, witness, f"{INBOX}?kind=proposal")
    revoked_after = revocation_count(observer)
    audits = assert_unchanged(
        site, observer, tmp_path, since, before, prior, current, response, logout, old_profile,
        session_revocations_before=revoked_before, session_revocations_after=revoked_after,
    )

    assert logout.status_code == 204
    assert revoked_after == revoked_before + 1
    assert_unauthenticated(old_profile)
    stages = ["entry_connection_checkin", "logout_queued_before_writer", "holder_acquired",
              "logout_and_writer_waiting_on_sqlite_gate", "holder_released",
              "logout_revocation_insert", "logout_commit", "writer_gate_acquired"]
    if kind == "draft":
        stages.extend(["draft_workspace_write_lock", "draft_source_insert"])
    stages.extend(["workspace_lock_query", "writer_revocation_recheck"])
    positions = [timeline.index(stage) for stage in stages]
    assert positions == sorted(set(positions)), timeline
    assert_unauthenticated(response)
    assert_audit_for(audits["database"], logout, "auth.logout", site.account(role)["user_id"])
    assert [row["action"] for row in audits["database"]] == ["auth.logout"], (
        "锁后失效是认证失败，经营拒绝及成功审计均须为空"
    )


@pytest.mark.parametrize("kind", ["stale", "disabled"], ids=["LA03-version", "LA04-owner"])
def test_ac02_authorized_business_refusal_keeps_exactly_one_neutral_audit(
    audit_site: Site, observer: sessionmaker[Session], tmp_path: Path, kind: Literal["stale", "disabled"],
) -> None:
    site = audit_site
    auth = site.sign_in(FINANCE)
    monitor = f"{ASSETS}/{create_monitor(site, auth).json()['id']}"
    form = {"version": 1, "title": "回款已核", "status": "disabled"}
    disabled = site.client.put(monitor, headers=auth, json=form)
    assert disabled.status_code == 200 and disabled.json()["version"] == 2
    original = monitor_view(site, auth, monitor)
    assert original["detail"]["status"] == "disabled"
    assert {row["version"] for row in original["history"]["items"]} == {1, 2}
    before, since = persisted_state(observer), audit_checkpoint(observer)

    response = (
        site.client.put(monitor, headers=auth, json=form) if kind == "stale"
        else site.client.post(f"{monitor}/run", headers=auth)
    )

    evidence(tmp_path, "first-responses", {"write": receipt(response)})
    audits = assert_unchanged(
        site, observer, tmp_path, since, before, original, monitor_view(site, auth, monitor), response,
    )
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "资产版本已变化，请刷新后重试" if kind == "stale" else "监控卡片当前未启用"
    )
    assert len(audits["database"]) == 1
    assert_audit_for(audits["database"], response, DENIED, site.account(FINANCE)["user_id"])


@pytest.mark.parametrize("actor", ["sales", "anonymous"], ids=["LA05-permission", "LA06-ingress"])
def test_ac02_entry_authentication_and_authenticated_permission_refusals_are_distinct(
    audit_site: Site, observer: sessionmaker[Session], tmp_path: Path,
    actor: Literal["sales", "anonymous"],
) -> None:
    site = audit_site
    owner = site.sign_in(FINANCE)
    monitor = f"{ASSETS}/{create_monitor(site, owner).json()['id']}"
    auth = site.sign_in(SALES) if actor == "sales" else {"X-Workspace-Id": str(site.id)}
    form = save_form(site, owner, "禁止新增的回款监控")
    original = monitor_view(site, owner, monitor)
    before, since = persisted_state(observer), audit_checkpoint(observer)

    response = site.client.post(ASSETS, headers=auth, json=form)

    evidence(tmp_path, "first-responses", {"write": receipt(response)})
    audits = assert_unchanged(
        site, observer, tmp_path, since, before, original, monitor_view(site, owner, monitor), response,
    )
    if actor == "sales":
        assert response.status_code == 403
        assert len(audits["database"]) == 1
        assert_audit_for(audits["database"], response, DENIED, site.account(SALES)["user_id"])
    else:
        assert_unauthenticated(response)
        assert audits["database"] == []


def test_ac02_normal_monitor_write_has_matching_history_and_success_audit(
    audit_site: Site, observer: sessionmaker[Session], tmp_path: Path,
) -> None:
    site = audit_site
    auth = site.sign_in(FINANCE)
    since = audit_checkpoint(observer)
    created = create_monitor(site, auth)
    asset_id = created.json()["id"]
    monitor = f"{ASSETS}/{asset_id}"
    updated = site.client.put(monitor, headers=auth, json={
        "version": 1, "title": "回款已核", "status": "disabled",
    })
    evidence(tmp_path, "first-responses", {"create": receipt(created), "update": receipt(updated)})
    public = monitor_view(site, auth, monitor)
    with observer() as db:
        row = db.get_one(ExplorationAsset, asset_id)
        versions = [(entry.id, entry.version, entry.status) for entry in db.scalars(
            select(AssetEvent).where(AssetEvent.asset_id == asset_id).order_by(AssetEvent.version),
        )]
    public_versions = sorted(
        ((entry["id"], entry["version"], entry["status"]) for entry in public["history"]["items"]),
        key=lambda entry: entry[1],
    )
    audits = audit_rows(site, observer, since, created, updated)
    evidence(tmp_path, "outcome", {
        "create": receipt(created), "update": receipt(updated),
        "public": {"id": public["detail"]["id"], "version": public["detail"]["version"],
                   "status": public["detail"]["status"], "history": public_versions},
        "database": {"id": row.id, "version": row.version, "status": row.status, "history": versions},
        "audit": audits,
    })
    assert updated.status_code == 200
    assert updated.json()["version"] == 2
    assert public["list"]["total"] == 1 and public["list"]["items"][0]["id"] == asset_id
    assert (row.version, row.status) == (public["detail"]["version"], public["detail"]["status"])
    assert (row.version, row.status) == (2, "disabled")
    assert public["history"]["total"] == 2 and versions == public_versions
    assert [(version, status) for _, version, status in versions] == [(1, "active"), (2, "disabled")]
    assert_audit_reads(site, audits)
    actor = site.account(FINANCE)["user_id"]
    assert len(audits["database"]) == 2
    assert_audit_for(audits["database"], created, ASSET_CREATED, actor, asset_id)
    assert_audit_for(audits["database"], updated, ASSET_UPDATED, actor, asset_id)
