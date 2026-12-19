"""组织生命周期与在途权限的真实 HTTP 契约。"""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from json import dumps
from pathlib import Path
from secrets import token_urlsafe
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.engine import Engine, make_url

from app.core import security
from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.main import create_app
from app.modules.knowledge.service import read_eligible_user_ids
from tests.test_analytics_overview_contract import account
from tests.test_fde_checklist_contract import CHECKLISTS, ITEMS, NOTES, create_note
from tests.test_knowledge_library_contract import (
    ORIGINAL,
    SPACES,
    Member,
    create_space,
    document_url,
)
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    DEPARTMENTS,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    ROLES,
    USERS,
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    mcp_token_payload,
    role_payload,
)

ME = f"{API}/auth/me"


def setup(client: TestClient, env: dict[str, str]):
    token = admin_token(client, env)
    workspace = create_workspace(client, token, "lifecycle", "组织生命周期")
    auth = headers(token, workspace["id"])
    return auth, workspace["id"]


def issue(client: TestClient, auth: dict[str, str], user_id: ObjectId) -> dict[str, str]:
    issued = client.post(MCP_TOKENS, headers=auth, json=mcp_token_payload(user_id))
    assert_status(issued, 201)
    return headers(issued.json()["plain_token"])


def test_revocation_audit_preserves_the_previous_password_requirement(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin, _ = setup(client, isolated_env)
        dept = create_department(client, admin, "撤权审计部门")["id"]
        role = create_role(client, admin, role_payload("SELF_ONLY"))["id"]
        employee = account(client, admin, "revocation_log", dept, [role])
        path = f"{USERS}/{employee.id}"
        assert_status(client.post(f"{path}/kick", headers=admin), 204)
        for _ in range(2):
            changed = client.post(
                f"{path}/reset-password", headers=admin, json={"new_password": token_urlsafe(24)},
            )
            assert_status(changed, 204)
        logs = client.get(AUDIT_LOGS, headers=admin)
        assert_status(logs, 200)
        entries = sorted(
            (row for row in logs.json() if row["resource_id"] == employee.id
             and row["action"] in ("user.kick", "user.reset_password")),
            key=lambda row: row["id"],
        )
        assert [row["action"] for row in entries] == [
            "user.kick", "user.reset_password", "user.reset_password",
        ]
        for row, (old, new) in zip(entries, [(False, False), (False, True), (True, True)], strict=True):
            diff = row["diff"]
            version = diff["before"]["auth_version"]
            assert diff == {
                "before": {"auth_version": version, "must_change_password": old},
                "after": {"auth_version": version + 1, "must_change_password": new},
            }


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_csv_uses_live_audit_permission_at_first_data_query(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("使用独立 PostgreSQL 请求验证流式导出期间权限收回")
    with open_client() as client:
        admin, _ = setup(client, isolated_env)
        dept = create_department(client, admin, "审计部门")["id"]
        role = create_role(client, admin, role_payload("ALL", permissions=["system:audit:read"]))["id"]
        reader = account(client, admin, "audit_export_reader", dept, [role])
        path = f"{AUDIT_LOGS}/export"
        first = client.get(path, headers=reader.auth)
        assert_status(first, 200)
        assert list(csv.DictReader(io.StringIO(first.text.lstrip("\ufeff"))))

        app = client.app
        assert isinstance(app, FastAPI)
        engine: Engine = app.state.session_factory.kw["bind"]
        reading, continue_read = Event(), Event()

        def pause_query(_conn, _cursor, statement, _parameters, _context, _many) -> None:
            if "FROM sys_audit_log" in statement and "ORDER BY" in statement:
                reading.set()
                assert continue_read.wait(8)

        event.listen(engine, "before_cursor_execute", pause_query)
        try:
            with ThreadPoolExecutor(max_workers=1) as workers:
                exported = workers.submit(client.get, path, headers=reader.auth)
                try:
                    assert reading.wait(6)
                    assert_status(client.post(f"{ROLES}/{role}/disable", headers=admin), 204)
                finally:
                    continue_read.set()
                result = exported.result(timeout=6)
        finally:
            event.remove(engine, "before_cursor_execute", pause_query)
        assert_status(result, 200)
        assert list(csv.DictReader(io.StringIO(result.text.lstrip("\ufeff")))) == []
        assert_status(client.get(path, headers=reader.auth), 401)


def test_ac01_configured_login_window_outlives_the_idle_backoff_expiry(
    open_client: OpenClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 10.0

    def clock() -> float:
        return now

    monkeypatch.setattr(security, "monotonic", clock)
    monkeypatch.setenv("LOGIN_WINDOW_SECONDS", "1800")
    monkeypatch.setenv("LOGIN_ACCOUNT_LIMIT", "3")
    with open_client() as client:
        login = {"username": "synthetic-probe", "password": "incorrect-synthetic"}
        for _ in range(2):
            assert_status(client.post(f"{API}/auth/login", json=login), 401)
        now += 901
        assert_status(client.post(f"{API}/auth/login", json=login), 401)
        assert_status(client.post(f"{API}/auth/login", json=login), 429)


def test_ac01_moving_and_disabling_department_reclaims_old_sessions_and_keeps_the_tree_consistent(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin, _ = setup(client, isolated_env)
        old = create_department(client, admin, "原部门")["id"]
        new = create_department(client, admin, "新部门")["id"]
        branch = create_department(client, admin, "小组", parent_id=old)["id"]
        leaf = create_department(client, admin, "下级", parent_id=branch)["id"]
        role = create_role(
            client, admin, role_payload("DEPT_AND_CHILD", permissions=["system:dept:read"])
        )["id"]
        employee = account(client, admin, "branch_employee", leaf, [role])
        token = issue(client, admin, employee.id)
        assert_status(
            client.put(
                f"{DEPARTMENTS}/{old}", headers=admin, json={"name": "原部门", "parent_id": leaf}
            ),
            409,
        )
        move = client.put(
            f"{DEPARTMENTS}/{branch}", headers=admin, json={"name": "小组", "parent_id": new}
        )
        assert_status(move, 200)
        assert (
            client.get(f"{DEPARTMENTS}/{leaf}", headers=admin).json()["ancestors"]
            == f"0,{new},{branch}"
        )
        assert_status(client.get(ME, headers=employee.auth), 401)
        assert_status(client.get(ME, headers=token), 401)
        latest = employee.sign_in(client)
        assert_status(client.post(f"{DEPARTMENTS}/{new}/disable", headers=admin), 204)
        assert_status(client.get(ME, headers=latest), 401)
        assert_status(
            client.post(
                f"{API}/auth/login",
                json={"username": employee.username, "password": EMPLOYEE_PASSWORD},
            ),
            401,
        )
        assert_status(client.post(f"{DEPARTMENTS}/{new}/enable", headers=admin), 204)
        assert_status(client.get(ME, headers=latest), 401)
        assert_status(client.get(ME, headers=employee.sign_in(client)), 200)
        assert_status(client.delete(f"{DEPARTMENTS}/{new}", headers=admin), 409)


def test_ac01_reassignment_delete_role_and_saved_operator_names(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin, _ = setup(client, isolated_env)
        left = create_department(client, admin, "生产组")["id"]
        right = create_department(client, admin, "质量组")["id"]
        grants = ["system:dept:create", "system:audit:read"]
        first = create_role(client, admin, role_payload("DEPT_ONLY", permissions=grants))["id"]
        second = create_role(client, admin, role_payload("SELF_ONLY"))["id"]
        employee = account(client, admin, "audit_employee", left, [first])
        user_url = f"{USERS}/{employee.id}"
        assert_status(client.put(user_url, headers=admin, json={"display_name": "=2+2"}), 200)
        created = create_department(client, employee.auth, "私有合成审计快照")
        assert_status(client.put(user_url, headers=admin, json={"display_name": "李工"}), 200)
        event_filter = {"user_id": employee.id, "action": "department.create"}
        (row,) = client.get(AUDIT_LOGS, headers=employee.auth, params=event_filter).json()
        assert row["actor_name"] == "=2+2" and row["resource_id"] == created["id"]
        assert row == client.get(f"{AUDIT_LOGS}/{row['id']}", headers=admin).json()
        result = client.get(f"{AUDIT_LOGS}/export", headers=employee.auth, params=event_filter)
        (exported,) = csv.DictReader(io.StringIO(result.text.removeprefix("\ufeff")))
        assert exported["actor_name"] == "'=2+2" and exported["request_id"] == row["request_id"]
        assert_status(client.put(user_url, headers=employee.auth, json={"role_ids": [second]}), 403)
        assert_status(client.delete(f"{ROLES}/{first}", headers=admin), 409)
        old_token = issue(client, admin, employee.id)
        assigned = client.put(
            user_url, headers=admin, json={"dept_id": right, "role_ids": [second]}
        )
        assert_status(assigned, 200)
        assert assigned.json()["role_ids"] == [second] and assigned.json()["data_scopes"] == [
            "SELF_ONLY"
        ]
        assert_status(client.get(ME, headers=employee.auth), 401)
        assert_status(client.get(ME, headers=old_token), 401)
        new_auth = employee.sign_in(client)
        assert_status(client.post(DEPARTMENTS, headers=new_auth, json={"name": "无权创建"}), 403)
        assert_status(client.delete(f"{ROLES}/{first}", headers=admin), 204)
        (deleted,) = client.get(
            ROLES, headers=admin, params={"status": "deleted", "limit": 1}
        ).json()
        assert deleted["id"] == first and not deleted["is_active"] and deleted["deleted_at"]
        (removed,) = client.get(AUDIT_LOGS, headers=admin, params={"action": "role.delete"}).json()
        assert removed["diff"]["before"]["is_active"] and not removed["diff"]["after"]["is_active"]
        assert_status(client.delete(user_url, headers=admin), 204)
        assert client.get(USERS, headers=admin, params={"q": "audit_employee"}).json() == []
        (deleted_user,) = client.get(USERS, headers=admin, params={"status": "deleted"}).json()
        assert deleted_user["id"] == employee.id
        assert_status(client.post(f"{user_url}/enable", headers=admin), 404)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_revoked_admin_cannot_commit_organization_write_after_entry(
    isolated_env: dict[str, str],
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("在途请求并发通过 PostgreSQL 行锁与组织事务锁验证")
    control = make_engine(DatabaseSettings(database_url=SecretStr(isolated_env["DATABASE_URL"])))
    app = create_app()
    try:
        with TestClient(app) as client:
            admin, workspace = setup(client, isolated_env)
            engine: Engine = app.state.session_factory.kw["bind"]
            reached_write = Event()

            def observe(_conn, _cursor, statement, _params, _context, _many) -> None:
                if "pg_advisory_xact_lock(73572100" in statement:
                    reached_write.set()

            event.listen(engine, "before_cursor_execute", observe)
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    with control.begin() as blocked:
                        blocked.execute(
                            text("SELECT pg_advisory_xact_lock(73572100, :ws)"), {"ws": workspace}
                        )
                        update = executor.submit(
                            client.post,
                            DEPARTMENTS,
                            headers=admin,
                            json={"name": "应拒绝的在途写入"},
                        )
                        assert reached_write.wait(5)
                        assert_status(
                            client.post(
                                f"{API}/auth/logout",
                                headers={"Authorization": admin["Authorization"]},
                            ),
                            204,
                        )
                    assert_status(update.result(timeout=5), 401)
            finally:
                event.remove(engine, "before_cursor_execute", observe)
            with control.connect() as conn:
                assert (
                    conn.scalar(
                        text("SELECT count(*) FROM sys_dept WHERE name = '应拒绝的在途写入'")
                    )
                    == 0
                )
    finally:
        control.dispose()


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_concurrent_employee_token_issuance_is_covered_by_account_kick(
    isolated_env: dict[str, str],
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("并发签发与撤销通过 PostgreSQL 独立事务验证")
    app = create_app()
    with TestClient(app) as client:
        admin, _ = setup(client, isolated_env)
        department = create_department(client, admin, "并发发证部门")["id"]
        role = create_role(client, admin, role_payload("SELF_ONLY"))["id"]
        employee = account(client, admin, "parallel_employee", department, [role])
        engine: Engine = app.state.session_factory.kw["bind"]
        inserted, kicking, proceed = Event(), Event(), Event()

        def observe_kick(_conn, _cursor, statement, _params, _context, _many) -> None:
            if inserted.is_set() and "pg_advisory_xact_lock(73572100" in statement:
                kicking.set()

        def pause_issue(_conn, _cursor, statement, _params, _context, _many) -> None:
            if statement.startswith("INSERT INTO sys_mcp_token"):
                inserted.set()
                assert proceed.wait(8)

        event.listen(engine, "before_cursor_execute", observe_kick)
        event.listen(engine, "after_cursor_execute", pause_issue)
        try:
            with ThreadPoolExecutor(max_workers=2) as requests:
                issuer = requests.submit(issue, client, admin, employee.id)
                try:
                    assert inserted.wait(5)
                    kick = requests.submit(
                        client.post, f"{USERS}/{employee.id}/kick", headers=admin
                    )
                    assert kicking.wait(5)
                finally:
                    proceed.set()
                stale = issuer.result(timeout=5)
                assert_status(kick.result(timeout=5), 204)
                assert_status(client.get(ME, headers=stale), 401)
                assert_status(client.get(ME, headers=employee.auth), 401)
        finally:
            event.remove(engine, "before_cursor_execute", observe_kick)
            event.remove(engine, "after_cursor_execute", pause_issue)
        assert_status(client.get(ME, headers=issue(client, admin, employee.id)), 200)


@pytest.mark.parametrize("target", ["acl", "checklist", "checklist-noop", "note-noop"])
@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_revoked_admin_cannot_commit_in_flight_private_write(
    isolated_env: dict[str, str],
    target: str,
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("用 PostgreSQL 锁住真实业务记录后，在另一请求中撤权")
    control = make_engine(DatabaseSettings(database_url=SecretStr(isolated_env["DATABASE_URL"])))
    app = create_app()
    try:
        with TestClient(app) as client:
            admin, workspace = setup(client, isolated_env)
            if target == "acl":
                space = create_space(client, admin, "ACL 事务验证", [])
                created = client.post(
                    f"{API}/knowledge/spaces/{space}/documents",
                    headers=admin,
                    data={"metadata": '{"scope_type":"COMPANY"}'},
                    files={"file": ("synthetic.pdf", ORIGINAL, "application/pdf")},
                )
                assert_status(created, 201)
                row_id = created.json()["id"]
                path, method = document_url(row_id, "acl"), "PUT"
                payload, action, table = (
                    {"scope_type": "USER"},
                    "knowledge.document.acl",
                    "kb_document",
                )
            else:
                item = client.get(CHECKLISTS, headers=admin).json()["items"][0]
                row_id = item["id"]
                path, method = f"{ITEMS}/{row_id}", "PATCH"
                payload, action, table = (
                    {"status": "COMPLETED"},
                    "fde.item.update",
                    "fde_checklist_item",
                )
                if target == "checklist-noop":
                    payload = {"status": item["status"]}
                elif target == "note-noop":
                    content = "同值更新的合成治理纪要"
                    note = create_note(client, admin, row_id, content=content)
                    path, payload, action = f"{NOTES}/{note['id']}", {"content": content}, "fde.note.update"
                if target.endswith("-noop"):
                    assert_status(client.patch(path, headers=admin, json=payload), 200)

            app_engine: Engine = app.state.session_factory.kw["bind"]
            waiting = Event()

            def observe(_conn, _cursor, statement, _params, _context, _many) -> None:
                if table in statement and "FOR UPDATE" in statement:
                    waiting.set()

            event.listen(app_engine, "before_cursor_execute", observe)
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    with control.begin() as blocked:
                        lock = (
                            "SELECT id FROM kb_document WHERE id=:row FOR UPDATE"
                            if target == "acl"
                            else "SELECT id FROM fde_checklist_item WHERE id=:row FOR UPDATE"
                        )
                        blocked.execute(text(lock), {"row": row_id})
                        change = executor.submit(
                            client.request, method, path, headers=admin, json=payload
                        )
                        assert waiting.wait(6)
                        assert_status(
                            client.post(
                                f"{API}/auth/logout",
                                headers={"Authorization": admin["Authorization"]},
                            ),
                            204,
                        )
                    assert_status(change.result(timeout=6), 401, 403, 404)
            finally:
                event.remove(app_engine, "before_cursor_execute", observe)

            with control.connect() as conn:
                verify = (
                    "SELECT scope_type FROM kb_document WHERE id=:row"
                    if target == "acl"
                    else "SELECT status FROM fde_checklist_item WHERE id=:row"
                )
                assert conn.scalar(text(verify), {"row": row_id}) == (
                    "COMPANY" if target == "acl" else "PENDING"
                )
                assert (
                    conn.scalar(
                        text("""
                    SELECT count(*) FROM sys_audit_log WHERE workspace_id=:workspace AND action=:action
                """),
                        {"workspace": workspace, "action": action},
                    )
                    == 0
                )
    finally:
        control.dispose()


@pytest.mark.parametrize("target", ["members", "acl"])
@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_knowledge_writes_lock_existing_parties_in_department_revocation_order(
    open_client: OpenClient, isolated_env: dict[str, str], target: str,
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("使用 PostgreSQL 验证成员、授权和部门撤权的加锁顺序")
    control = make_engine(DatabaseSettings(database_url=SecretStr(isolated_env["DATABASE_URL"])))
    try:
        with open_client() as client:
            admin, _ = setup(client, isolated_env)
            dept = create_department(client, admin, "并发授权部门")["id"]
            role = create_role(client, admin, role_payload("ALL", permissions=[
                "knowledge:read", "knowledge:manage",
            ]))["id"]
            old = account(client, admin, "previous_grantee", dept, [role])
            actor = account(client, admin, "access_writer", dept, [role])
            assert int(old.id) < int(actor.id)
            members = [Member(actor.id, actor.username, actor.auth)]
            if target == "members":
                members.append(Member(old.id, old.username, old.auth))
            space = create_space(client, admin, "并发授权空间", members)
            metadata = {"scope_type": "COMPANY"}
            if target == "acl":
                metadata = {"scope_type": "USER", "user_grants": [
                    {"user_id": old.id, "access": "READ"},
                    {"user_id": actor.id, "access": "READ"},
                ]}
            upload = client.post(
                f"{SPACES}/{space}/documents", headers=admin,
                data={"metadata": dumps(metadata)},
                files={"file": ("synthetic.pdf", ORIGINAL, "application/pdf")},
            )
            assert_status(upload, 201)
            if target == "members":
                path, payload = f"{SPACES}/{space}", {"name": "调整成员", "member_ids": [actor.id]}
            else:
                path, payload = document_url(upload.json()["id"], "acl"), {"scope_type": "COMPANY"}

            with ThreadPoolExecutor(max_workers=2) as workers:
                with control.begin() as blocked, control.connect().execution_options(
                    isolation_level="AUTOCOMMIT"
                ) as observer:
                    blocked.execute(text("SELECT id FROM sys_user WHERE id=:id FOR UPDATE"), {"id": old.id})
                    pid = blocked.scalar(text("SELECT pg_backend_pid()"))
                    waiting = text("""
                        WITH RECURSIVE waiting(pid) AS (
                            SELECT CAST(:holder AS integer)
                            UNION
                            SELECT activity.pid FROM pg_stat_activity AS activity
                            JOIN waiting ON waiting.pid = ANY(pg_blocking_pids(activity.pid))
                            WHERE activity.datname = current_database()
                        )
                        SELECT count(*) - 1 FROM waiting
                    """)
                    change = workers.submit(client.put, path, headers=actor.auth, json=payload)
                    deadline = monotonic() + 5
                    while not observer.scalar(waiting, {"holder": pid}) and monotonic() < deadline:
                        sleep(0.02)
                    assert observer.scalar(waiting, {"holder": pid})
                    assert observer.scalar(text("SELECT id FROM sys_user WHERE id=:id FOR UPDATE NOWAIT"), {
                        "id": actor.id,
                    }) == actor.id
                    disable = workers.submit(client.post, f"{DEPARTMENTS}/{dept}/disable", headers=admin)
                    while observer.scalar(waiting, {"holder": pid}) < 2 and monotonic() < deadline:
                        sleep(0.02)
                    assert observer.scalar(waiting, {"holder": pid}) >= 2
                assert_status(disable.result(timeout=6), 204)
                assert_status(change.result(timeout=6), (200 if target == "members" else 204), 401, 403, 404)
            assert_status(client.put(path, headers=actor.auth, json=payload), 401)
    finally:
        control.dispose()


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_fde_attachment_upload_releases_db_locks_and_cleans_up_after_revocation(
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("通过 PostgreSQL 并行请求验证对象存储期间可撤销网页会话")
    app = create_app()
    with TestClient(app) as client:
        admin, _ = setup(client, isolated_env)
        item = client.get(CHECKLISTS, headers=admin).json()["items"][0]["id"]
        storage = app.state.storage_provider
        put = storage.put
        stored, proceed = Event(), Event()

        def pause_after_store(*args, **kwargs):
            result = put(*args, **kwargs)
            stored.set()
            assert proceed.wait(8)
            return result

        monkeypatch.setattr(storage, "put", pause_after_store)
        with ThreadPoolExecutor(max_workers=2) as requests:
            upload = requests.submit(
                client.post,
                f"{ITEMS}/{item}/attachments",
                headers=admin,
                files={"file": ("synthetic.txt", b"synthetic", "text/plain")},
            )
            try:
                assert stored.wait(6)
                logout = requests.submit(
                    client.post,
                    f"{API}/auth/logout",
                    headers={"Authorization": admin["Authorization"]},
                )
                assert_status(logout.result(timeout=4), 204)
            finally:
                proceed.set()
            assert_status(upload.result(timeout=6), 401)
        assert not any(
            path.is_file() for path in Path(isolated_env["STORAGE_LOCAL_ROOT"]).rglob("*")
        )


@pytest.mark.parametrize("inactive", ["account", "role", "ancestor"])
def test_ac01_preindex_reader_query_excludes_disabled_auth_subjects(
    isolated_env: dict[str, str],
    inactive: str,
) -> None:
    app = create_app()
    with TestClient(app) as client:
        admin, workspace = setup(client, isolated_env)
        parent = create_department(client, admin, "资料访问上级")["id"]
        child = create_department(client, admin, "资料访问基层", parent)["id"]
        role = create_role(
            client, admin, role_payload("SELF_ONLY", permissions=["knowledge:read"])
        )["id"]
        reader = account(client, admin, "sole_reader", child, [role])
        candidates = {int(reader.id)}
        with app.state.session_factory() as db:
            assert read_eligible_user_ids(db, workspace, candidates) == candidates
        target = {
            "account": f"{USERS}/{reader.id}",
            "role": f"{ROLES}/{role}",
            "ancestor": f"{DEPARTMENTS}/{parent}",
        }
        assert_status(client.post(f"{target[inactive]}/disable", headers=admin), 204)
        with app.state.session_factory() as db:
            assert read_eligible_user_ids(db, workspace, candidates) == set()
