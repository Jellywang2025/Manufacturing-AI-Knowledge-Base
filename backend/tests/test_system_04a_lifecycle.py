"""组织生命周期与在途权限的真实 HTTP 契约。"""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, text
from sqlalchemy.engine import Engine, make_url

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.main import create_app
from tests.test_analytics_overview_contract import account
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
