import json
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import unquote, urlsplit

import jwt
import pytest
import yaml
from cryptography.fernet import Fernet, InvalidToken
from fastapi.testclient import TestClient
from httpx import Response as HttpResponse
from httpx2 import Response

from tests.raw_warehouse_support import raw_at, rows_at

type OpenClient = Callable[[], AbstractContextManager[TestClient]]
# TestClient 使用 httpx2，真实 HTTP 联验继续使用 httpx。
type PublicResponse = Response | HttpResponse
type ObjectId = int | str
type JsonObject = dict[str, Any]

API = "/api/v1"
WORKSPACES = f"{API}/workspaces"
DEPARTMENTS = f"{API}/system/depts"
ROLES = f"{API}/system/roles"
USERS = f"{API}/system/users"
MCP_TOKENS = f"{API}/system/mcp-tokens"
AUDIT_LOGS = f"{API}/system/audit-logs"
MODEL_SETTINGS = f"{API}/system/settings/model"
CHANGED_PASSWORD = "TestOnly-UpdatedPass!2026"
EMPLOYEE_PASSWORD = "TestOnly-EmployeePass!2026"
DEPT_CREATE_PERMISSION = "system:dept:create"
MODEL_OVERRIDE = {
    "base_url": "https://llm-override.invalid/v1",
    "model_name": "override-fixture-model",
    "api_key": "sk-live-secret-9876",
}

DEPLOY_DIR = Path(__file__).resolve().parents[2] / "deploy"

REQUIRED_ENV_NAMES = {
    "BOOTSTRAP_FDE_ADMIN_USERNAME",
    "BOOTSTRAP_FDE_ADMIN_PASSWORD",
    "APP_SECRET_ENCRYPTION_KEY",
    "DATABASE_URL",
    "MINIO_ENDPOINT",
    "DEFAULT_LLM_BASE_URL",
    "DEFAULT_LLM_API_KEY",
    "DEFAULT_LLM_MODEL",
}
PLACEHOLDER = re.compile(
    r"\$\{[^}]+\}|<[^>]+>|(?:your|replace|change|example|placeholder|dummy|generate)(?:[-_].+)?",
    re.IGNORECASE,
)


def assert_status(response: PublicResponse, *expected: int) -> None:
    status = response.status_code
    if status in expected:
        return

    try:
        request = response.request
        method, path = request.method, request.url.path
    except (AttributeError, RuntimeError):
        raise AssertionError(f"HTTP 响应返回 {status}，预期 {expected}") from None

    message = f"{method} {path} 返回 {status}，预期 {expected}"
    if status == 409 and method == "POST" and re.fullmatch(
        r"/api/v1/knowledge/spaces/[0-9]+/questions(?:/stream)?", path,
    ):
        category = "unclassified"
        try:
            body = response.json() if response.is_stream_consumed else None
            detail = body.get("detail") if isinstance(body, dict) else None
            if isinstance(detail, str):
                category = {
                    "问答索引暂未就绪，请稍后重试": "index_not_ready",
                    "问答检索暂忙，请稍后重试": "retrieval_busy",
                    "可用资料或模型设置已变化，请重新提问": "sources_changed",
                }.get(detail, category)
        except Exception:  # noqa: BLE001 - 响应适配器异常不应覆盖原状态或泄露解码内容。
            category = "unclassified"
        message += f"（问答失败分类：{category}）"
    raise AssertionError(message)


def headers(token: str, workspace_id: ObjectId | None = None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {token}"}
    if workspace_id is not None:
        result["X-Workspace-Id"] = str(workspace_id)
    return result


def login(client: TestClient, username: str, password: str) -> JsonObject:
    response = client.post(f"{API}/auth/login", json={"username": username, "password": password})
    assert_status(response, 200)
    return response.json()


def bootstrap_login(client: TestClient, environment: dict[str, str]) -> JsonObject:
    return login(
        client,
        environment["BOOTSTRAP_FDE_ADMIN_USERNAME"],
        environment["BOOTSTRAP_FDE_ADMIN_PASSWORD"],
    )


def change_bootstrap_password(
    client: TestClient, environment: dict[str, str], initial_token: str
) -> None:
    response = client.post(
        f"{API}/auth/change-password",
        headers=headers(initial_token),
        json={
            "old_password": environment["BOOTSTRAP_FDE_ADMIN_PASSWORD"],
            "new_password": CHANGED_PASSWORD,
        },
    )
    assert_status(response, 200, 204)


def admin_token(client: TestClient, environment: dict[str, str]) -> str:
    initial = bootstrap_login(client, environment)
    change_bootstrap_password(client, environment, initial["access_token"])
    return login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)[
        "access_token"
    ]


def create_workspace(client: TestClient, token: str, code: str, name: str) -> JsonObject:
    response = client.post(WORKSPACES, headers=headers(token), json={"code": code, "name": name})
    assert_status(response, 200, 201)
    return response.json()


def create_department(
    client: TestClient, auth: dict[str, str], name: str, parent_id: ObjectId | None = None
) -> JsonObject:
    response = client.post(DEPARTMENTS, headers=auth, json={"name": name, "parent_id": parent_id})
    assert_status(response, 200, 201)
    return response.json()


def role_payload(
    scope: str,
    *,
    custom_dept_ids: list[ObjectId] | None = None,
    permissions: list[str] | None = None,
) -> JsonObject:
    return {
        "code": scope.lower(),
        "name": f"企业角色 {scope}",
        "data_scope": scope,
        "custom_dept_ids": custom_dept_ids or [],
        "permissions": permissions or [],
    }


def create_role(client: TestClient, auth: dict[str, str], payload: JsonObject) -> JsonObject:
    response = client.post(ROLES, headers=auth, json=payload)
    assert_status(response, 200, 201)
    return response.json()


def employee_payload(username: str, dept_id: ObjectId, role_id: ObjectId) -> JsonObject:
    return {
        "username": username,
        "password": EMPLOYEE_PASSWORD,
        "dept_id": dept_id,
        "role_ids": [role_id],
    }


def create_employee(client: TestClient, auth: dict[str, str], payload: JsonObject) -> JsonObject:
    response = client.post(USERS, headers=auth, json=payload)
    assert_status(response, 200, 201)
    return response.json()


def mcp_token_payload(user_id: ObjectId, *, lifetime: timedelta = timedelta(hours=1)) -> JsonObject:
    return {
        "name": "车间查询令牌",
        "bound_user_id": user_id,
        "expires_at": (datetime.now(UTC) + lifetime).isoformat(),
    }


def save_model_settings(client: TestClient, auth: dict[str, str]) -> Response:
    response = client.put(MODEL_SETTINGS, headers=auth, json=MODEL_OVERRIDE)
    assert_status(response, 200, 204)
    return response


def persisted_rows(tmp_path: Path, table: str) -> list[JsonObject]:
    # 表名来自验收条款，用于验证持久化的审计及凭据保护边界。
    with closing(sqlite3.connect(tmp_path / "test.db")) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(f"SELECT * FROM {table}")]


def serialized(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def assert_no_plaintext(surface: str, *credentials: str) -> None:
    if any(credential in surface for credential in credentials):
        pytest.fail("响应、持久化记录或日志含明文凭据", pytrace=False)


def test_ac01_public_registration_is_forbidden_and_creates_no_user(
    open_client: OpenClient, tmp_path: Path
) -> None:
    with open_client() as client:
        response = client.post(
            f"{API}/auth/register",
            json={
                "username": "public_signup",
                "password": EMPLOYEE_PASSWORD,
                "email": "signup@example.invalid",
                "name": "公开注册测试",
            },
        )
        assert_status(response, 403)
        assert_status(client.post(f"{API}/auth/register", json={}), 403)
        assert all(
            row["username"] != "public_signup" for row in persisted_rows(tmp_path, "sys_user")
        )


def test_ac01_bootstrap_admin_signs_in_changes_password_and_can_sign_in_after_restart(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    username = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
    with open_client() as client:
        initial = bootstrap_login(client, isolated_env)
        assert initial["must_change_password"] is True
        assert jwt.get_unverified_header(initial["access_token"])["alg"].lower() != "none"
        change_bootstrap_password(client, isolated_env, initial["access_token"])

    with open_client() as restarted:
        old_login = restarted.post(
            f"{API}/auth/login",
            json={
                "username": username,
                "password": isolated_env["BOOTSTRAP_FDE_ADMIN_PASSWORD"],
            },
        )
        assert_status(old_login, 401, 403)
        updated = login(restarted, username, CHANGED_PASSWORD)
        assert updated["must_change_password"] is False
        workspace = create_workspace(restarted, updated["access_token"], "factory-a", "工厂 A")
        profile = restarted.get(
            f"{API}/auth/me", headers=headers(updated["access_token"], workspace["id"])
        )
        assert_status(profile, 200)
        assert profile.json()["is_fde_admin"] is True


def test_ac01_workspaces_use_separate_raw_namespaces(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        factory_a = create_workspace(client, token, "factory-a", "工厂 A")
        factory_b = create_workspace(client, token, "factory-b", "工厂 B")
        listed = client.get(WORKSPACES, headers=headers(token))
        assert_status(listed, 200)
        assert {item["id"]: (item["code"], item["name"]) for item in listed.json()} == {
            factory_a["id"]: ("factory-a", "工厂 A"),
            factory_b["id"]: ("factory-b", "工厂 B"),
        }
        assert factory_a["id"] != factory_b["id"]

        workspace_a, workspace_b = str(factory_a["id"]), str(factory_b["id"])
        for workspace, marker in ((workspace_a, "工厂 A"), (workspace_b, "工厂 B")):
            with raw_at(isolated_env, workspace) as raw:
                assert not raw.layouts
                raw.land("raw_marker", ("marker",), 1, "fixture", datetime.now(UTC), [((marker,), marker)])
                raw.connection.commit()
        with raw_at(isolated_env, workspace_a) as raw_a, raw_at(isolated_env, workspace_b) as raw_b:
            assert rows_at(raw_a, "raw_marker", ("marker",)) == [("工厂 A",)]
            assert rows_at(raw_b, "raw_marker", ("marker",)) == [("工厂 B",)]



@pytest.mark.parametrize("namespace", ["fde-archive", "raw-uploads"])
def test_ac01_object_storage_returns_private_keys_and_isolates_workspace_objects(
    open_client: OpenClient, isolated_env: dict[str, str], namespace: str
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace_a = str(create_workspace(client, token, "factory-a", "工厂 A")["id"])
        workspace_b = str(create_workspace(client, token, "factory-b", "工厂 B")["id"])
        store = import_module("app.infra.minio_client").create_storage_provider()
        relative_key = "batch/report.xlsx"
        key_a = store.put(namespace, workspace_a, relative_key, b"factory A")
        key_b = store.put(namespace, workspace_b, relative_key, b"factory B")
        assert key_a == f"{namespace}/{workspace_a}/{relative_key}"
        assert key_b == f"{namespace}/{workspace_b}/{relative_key}"
        assert store.get(namespace, workspace_a, relative_key) == b"factory A"
        assert store.get(namespace, workspace_b, relative_key) == b"factory B"
        store.delete(namespace, workspace_a, relative_key)
        try:
            assert store.get(namespace, workspace_a, relative_key) is None
        except FileNotFoundError:
            pass
        assert store.get(namespace, workspace_b, relative_key) == b"factory B"


@pytest.mark.parametrize(
    ("namespace", "workspace_id", "relative_key"),
    [
        pytest.param("fde-archive", "factory-a", "../escape.txt", id="parent-segment"),
        pytest.param("raw-uploads", "factory-a", r"..\escape.txt", id="windows-parent-segment"),
        pytest.param("raw-uploads", "../factory-b", "data.xlsx", id="workspace-escape"),
        pytest.param("unknown-namespace", "factory-a", "data.xlsx", id="unknown-namespace"),
    ],
)
def test_ac01_object_storage_refuses_invalid_paths_for_every_operation(
    open_client: OpenClient, namespace: str, workspace_id: str, relative_key: str
) -> None:
    with open_client():
        store = import_module("app.infra.minio_client").create_storage_provider()
        with pytest.raises(ValueError):
            store.put(namespace, workspace_id, relative_key, b"fixture data")
        with pytest.raises(ValueError):
            store.get(namespace, workspace_id, relative_key)
        with pytest.raises(ValueError):
            store.delete(namespace, workspace_id, relative_key)


def test_ac01_object_storage_rejects_absolute_keys(open_client: OpenClient, tmp_path: Path) -> None:
    with open_client():
        store = import_module("app.infra.minio_client").create_storage_provider()
        absolute = tmp_path / "absolute-key.txt"
        windows_path = PureWindowsPath(absolute)
        if not windows_path.drive:
            windows_path = PureWindowsPath("C:/", *absolute.parts[1:])
        for key in (absolute.as_posix().split(":", 1)[-1], str(windows_path)):
            with pytest.raises(ValueError):
                store.put("raw-uploads", "factory-a", key, b"fixture data")
            with pytest.raises(ValueError):
                store.get("raw-uploads", "factory-a", key)
            with pytest.raises(ValueError):
                store.delete("raw-uploads", "factory-a", key)
        assert not absolute.exists()


def test_ac01_enterprise_user_cannot_target_another_workspace(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        factory_a = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        factory_b = create_workspace(client, token, "factory-b", "工厂 B")["id"]
        admin_a, admin_b = headers(token, factory_a), headers(token, factory_b)
        dept_a = create_department(client, admin_a, "工厂 A 部门")["id"]
        dept_b = create_department(client, admin_b, "工厂 B 部门")["id"]
        role_a = create_role(client, admin_a, role_payload("SELF_ONLY"))["id"]
        role_b = create_role(client, admin_b, role_payload("SELF_ONLY"))["id"]
        create_employee(client, admin_a, employee_payload("employee_a", dept_a, role_a))
        employee_token = login(client, "employee_a", EMPLOYEE_PASSWORD)["access_token"]
        own_auth = headers(employee_token, factory_a)
        foreign_auth = headers(employee_token, factory_b)

        own_profile = client.get(f"{API}/auth/me", headers=own_auth)
        assert_status(own_profile, 200)
        assert own_profile.json()["workspace_id"] == factory_a
        for path in (f"{API}/auth/me", DEPARTMENTS, ROLES, MODEL_SETTINGS):
            assert_status(client.get(path, headers=foreign_auth), 403, 404)
        for path in (DEPARTMENTS, ROLES, MODEL_SETTINGS):
            response = client.get(path, headers=own_auth, params={"workspace_id": factory_b})
            assert_status(response, 403, 404)
        assert_status(
            client.get(f"{DEPARTMENTS}/{dept_b}/descendants", headers=own_auth),
            403,
            404,
        )
        cross_user = client.post(
            USERS,
            headers=own_auth,
            params={"workspace_id": factory_b},
            json=employee_payload("cross_workspace_user", dept_b, role_b),
        )
        assert_status(cross_user, 403, 404)


def test_ac02_department_tree_reports_ancestor_paths_and_exact_descendants(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")
        auth = headers(token, workspace["id"])
        root = create_department(client, auth, "总公司")
        center = create_department(client, auth, "制造中心", root["id"])
        workshop = create_department(client, auth, "组装车间", center["id"])
        sibling = create_department(client, auth, "财务中心", root["id"])

        listing = client.get(DEPARTMENTS, headers=auth)
        assert_status(listing, 200)
        by_id = {item["id"]: item for item in listing.json()}
        expected = {
            root["id"]: ("总公司", None, "0"),
            center["id"]: ("制造中心", root["id"], f"0,{root['id']}"),
            workshop["id"]: (
                "组装车间",
                center["id"],
                f"0,{root['id']},{center['id']}",
            ),
            sibling["id"]: ("财务中心", root["id"], f"0,{root['id']}"),
        }
        for created in (root, center, workshop, sibling):
            name, parent_id, ancestors = expected[created["id"]]
            for row in (created, by_id[created["id"]]):
                assert (row["name"], row["ancestors"]) == (name, ancestors)
                if parent_id is None:
                    assert row["parent_id"] in (None, 0, "0")
                else:
                    assert row["parent_id"] == parent_id
        for dept_id, descendants in (
            (root["id"], {center["id"], workshop["id"], sibling["id"]}),
            (center["id"], {workshop["id"]}),
            (workshop["id"], set()),
        ):
            response = client.get(f"{DEPARTMENTS}/{dept_id}/descendants", headers=auth)
            assert_status(response, 200)
            assert {item["id"] for item in response.json()} == descendants


def test_ac02_roles_persist_all_data_scopes_selected_departments_and_permissions(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")
        auth = headers(token, workspace["id"])
        selected = [
            create_department(client, auth, name)["id"] for name in ("制造中心", "仓储中心")
        ]
        create_department(client, auth, "财务中心")
        scopes = ["ALL", "CUSTOM_DEPT", "DEPT_AND_CHILD", "DEPT_ONLY", "SELF_ONLY"]
        desired_roles = [
            role_payload(
                scope,
                custom_dept_ids=selected if scope == "CUSTOM_DEPT" else [],
                permissions=[DEPT_CREATE_PERMISSION] if scope == "DEPT_ONLY" else [],
            )
            for scope in scopes
        ]
        created_ids = [create_role(client, auth, role)["id"] for role in desired_roles]
        assert len(set(created_ids)) == len(scopes)

        listing = client.get(ROLES, headers=auth)
        assert_status(listing, 200)
        by_id = {role["id"]: role for role in listing.json()}
        for role_id, expected in zip(created_ids, desired_roles, strict=True):
            stored = by_id[role_id]
            for field in ("code", "name", "data_scope"):
                assert stored[field] == expected[field]
            assert set(stored["permissions"]) == set(expected["permissions"])
            assert set(stored["custom_dept_ids"]) == set(expected["custom_dept_ids"])


def test_ac02_data_scope_all_does_not_grant_missing_operation_permissions(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        admin = headers(token, workspace)
        dept_id = create_department(client, admin, "总公司")["id"]
        role_id = create_role(client, admin, role_payload("ALL"))["id"]
        employee = create_employee(client, admin, employee_payload("operator", dept_id, role_id))
        employee_token = login(client, "operator", EMPLOYEE_PASSWORD)["access_token"]
        auth = headers(employee_token, workspace)

        for path, payload in (
            (DEPARTMENTS, {"name": "未授权部门", "parent_id": dept_id}),
            (ROLES, role_payload("SELF_ONLY")),
            (MCP_TOKENS, mcp_token_payload(employee["id"])),
        ):
            assert_status(client.post(path, headers=auth, json=payload), 403)
        assert_status(client.put(MODEL_SETTINGS, headers=auth, json=MODEL_OVERRIDE), 403)


def test_ac02_web_jwt_and_scoped_mcp_token_share_permission_context(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        other_workspace = create_workspace(client, token, "factory-b", "工厂 B")["id"]
        admin = headers(token, workspace)
        dept_id = create_department(client, admin, "制造中心")["id"]
        child_id = create_department(client, admin, "组装车间", dept_id)["id"]
        sibling_id = create_department(client, admin, "财务中心")["id"]
        role_id = create_role(
            client,
            admin,
            role_payload("DEPT_AND_CHILD", permissions=[DEPT_CREATE_PERMISSION]),
        )["id"]
        employee = create_employee(client, admin, employee_payload("operator", dept_id, role_id))
        web_token = login(client, "operator", EMPLOYEE_PASSWORD)["access_token"]
        issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(employee["id"]))
        assert_status(issued, 200, 201)
        mcp_token = issued.json()["plain_token"]

        expected = {
            "workspace_id": workspace,
            "user_id": employee["id"],
            "is_fde_admin": False,
            "role_ids": [role_id],
            "dept_id": dept_id,
            "data_scope": "DEPT_AND_CHILD",
            "permissions": [DEPT_CREATE_PERMISSION],
        }
        contexts = []
        for credential in (web_token, mcp_token):
            me = client.get(f"{API}/auth/me", headers=headers(credential))
            assert_status(me, 200)
            profile = me.json()
            assert {field: profile[field] for field in expected} == expected
            assert profile["is_fde_admin"] is False
            descendants = set(profile["dept_descendants"])
            assert child_id in descendants
            assert sibling_id not in descendants
            assert descendants <= {dept_id, child_id}
            contexts.append(descendants)
        assert contexts[0] == contexts[1]
        assert_status(
            client.get(f"{API}/auth/me", headers=headers(mcp_token, other_workspace)),
            403,
            404,
        )


def test_ac02_mcp_token_plaintext_is_one_time_and_revocation_is_immediate(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        admin = headers(token, workspace)
        dept_id = create_department(client, admin, "总公司")["id"]
        role_id = create_role(client, admin, role_payload("SELF_ONLY"))["id"]
        employee = create_employee(client, admin, employee_payload("operator", dept_id, role_id))
        issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(employee["id"]))
        assert_status(issued, 200, 201)
        token_id, plain_token = issued.json()["id"], issued.json()["plain_token"]
        assert isinstance(plain_token, str) and plain_token

        listed = client.get(MCP_TOKENS, headers=admin)
        assert_status(listed, 200)
        listed_token = next(item for item in listed.json() if item["id"] == token_id)
        assert "plain_token" not in listed_token
        assert any(
            value for field, value in listed_token.items() if "prefix" in field or "mask" in field
        )

        stored_rows = persisted_rows(tmp_path, "sys_mcp_token")
        stored_token = next(row for row in stored_rows if str(row["id"]) == str(token_id))
        assert stored_token["token_hash"]
        assert any(
            value for field, value in stored_token.items() if "prefix" in field or "mask" in field
        )
        assert_no_plaintext(listed.text + serialized(stored_rows), plain_token)

        mcp = headers(plain_token)
        assert_status(client.get(f"{API}/auth/me", headers=mcp), 200)
        revoked = client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=admin)
        assert_status(revoked, 200, 204)
        assert_no_plaintext(revoked.text, plain_token)
        assert_status(client.get(f"{API}/auth/me", headers=mcp), 401)


def test_ac02_already_expired_mcp_token_cannot_authenticate(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        admin = headers(token, workspace)
        dept_id = create_department(client, admin, "总公司")["id"]
        role_id = create_role(client, admin, role_payload("SELF_ONLY"))["id"]
        employee = create_employee(client, admin, employee_payload("operator", dept_id, role_id))
        expired = client.post(
            MCP_TOKENS,
            headers=admin,
            json=mcp_token_payload(employee["id"], lifetime=-timedelta(hours=1)),
        )
        assert_status(expired, 200, 201, 400, 422)
        if expired.is_success:
            auth = headers(expired.json()["plain_token"])
            assert_status(client.get(f"{API}/auth/me", headers=auth), 401)


def test_ac02_critical_operations_are_persisted_and_audit_views_do_not_expose_credentials(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path
) -> None:
    def audited[T](action: str, operation: Callable[[], T]) -> T:
        before = len(persisted_rows(tmp_path, "sys_audit_log"))
        result = operation()
        assert len(persisted_rows(tmp_path, "sys_audit_log")) > before, f"{action} 缺少新审计记录"
        return result

    with open_client() as client:
        initial = audited("登录", lambda: bootstrap_login(client, isolated_env))
        change_bootstrap_password(client, isolated_env, initial["access_token"])
        token = login(client, isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)[
            "access_token"
        ]
        workspace = audited(
            "创建工作空间",
            lambda: create_workspace(client, token, "factory-a", "工厂 A"),
        )["id"]
        auth = headers(token, workspace)
        dept = audited("创建部门", lambda: create_department(client, auth, "总公司"))["id"]
        role = audited("创建角色", lambda: create_role(client, auth, role_payload("SELF_ONLY")))[
            "id"
        ]
        employee = audited(
            "创建用户",
            lambda: create_employee(client, auth, employee_payload("operator", dept, role)),
        )
        issued = audited(
            "签发 MCP Token",
            lambda: client.post(MCP_TOKENS, headers=auth, json=mcp_token_payload(employee["id"])),
        )
        assert_status(issued, 200, 201)
        token_id = issued.json()["id"]
        revoked = audited(
            "吊销 MCP Token",
            lambda: client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=auth),
        )
        assert_status(revoked, 200, 204)
        audited("更新模型设置", lambda: save_model_settings(client, auth))

        audit = client.get(AUDIT_LOGS, headers=auth)
        assert_status(audit, 200)
        audit_entries = audit.json()
        assert isinstance(audit_entries, list) and audit_entries
        assert_no_plaintext(
            audit.text + serialized(persisted_rows(tmp_path, "sys_audit_log")),
            isolated_env["BOOTSTRAP_FDE_ADMIN_PASSWORD"],
            CHANGED_PASSWORD,
            EMPLOYEE_PASSWORD,
            isolated_env["DEFAULT_LLM_API_KEY"],
            MODEL_OVERRIDE["api_key"],
            issued.json()["plain_token"],
            initial["access_token"],
            token,
        )


def test_ac04_model_settings_default_to_masked_environment_configuration(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        response = client.get(MODEL_SETTINGS, headers=headers(token, workspace))
        assert_status(response, 200)
        view = response.json()
        assert view["base_url"] == isolated_env["DEFAULT_LLM_BASE_URL"]
        assert view["model_name"] == isolated_env["DEFAULT_LLM_MODEL"]
        assert view["api_key_masked"] == "****4321"
        assert_no_plaintext(response.text, isolated_env["DEFAULT_LLM_API_KEY"])


def test_ac04_model_override_is_fernet_encrypted_persisted_and_masked(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path
) -> None:
    credentials = (MODEL_OVERRIDE["api_key"], isolated_env["DEFAULT_LLM_API_KEY"])

    def assert_masked_override(response: Response) -> None:
        assert_status(response, 200)
        view = response.json()
        assert view["base_url"] == MODEL_OVERRIDE["base_url"]
        assert view["model_name"] == MODEL_OVERRIDE["model_name"]
        assert view["api_key_masked"] == "****9876"
        assert_no_plaintext(response.text, *credentials)

    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        saved = save_model_settings(client, auth)
        assert_no_plaintext(saved.text, *credentials)
        assert_masked_override(client.get(MODEL_SETTINGS, headers=auth))

        stored = serialized(persisted_rows(tmp_path, "sys_config"))
        assert_no_plaintext(stored, *credentials)
        fernet = Fernet(isolated_env["APP_SECRET_ENCRYPTION_KEY"].encode("ascii"))
        encrypted_values = re.findall(r"gA[A-Za-z0-9_-]{98,}={0,2}", stored)
        decrypted_values = []
        for encrypted in encrypted_values:
            try:
                decrypted_values.append(fernet.decrypt(encrypted.encode("ascii")))
            except InvalidToken:
                continue
        if not any(
            MODEL_OVERRIDE["api_key"].encode("ascii") in value for value in decrypted_values
        ):
            pytest.fail(
                "sys_config 未找到能用 APP_SECRET_ENCRYPTION_KEY 解密的模型 Key",
                pytrace=False,
            )

    with open_client() as restarted:
        token = login(restarted, isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)[
            "access_token"
        ]
        assert_masked_override(restarted.get(MODEL_SETTINGS, headers=headers(token, workspace)))


def test_ac04_mock_connection_test_succeeds_without_exposing_credentials(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        save_model_settings(client, auth)
        for _ in range(2):
            result = client.post(f"{MODEL_SETTINGS}/test", headers=auth)
            assert_status(result, 200)
            assert result.json()["success"] is True
            assert_no_plaintext(
                result.text,
                MODEL_OVERRIDE["api_key"],
                isolated_env["DEFAULT_LLM_API_KEY"],
            )
    assert_no_plaintext(caplog.text, MODEL_OVERRIDE["api_key"], isolated_env["DEFAULT_LLM_API_KEY"])


def test_ac04_invalid_model_config_does_not_leak_credentials_in_errors_or_audit(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    invalid_key = "sk-test-invalid-config-2468"
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        rejected = client.put(
            MODEL_SETTINGS,
            headers=auth,
            json={
                "base_url": "not-a-url",
                "model_name": "invalid-fixture",
                "api_key": invalid_key,
            },
        )
        assert_status(rejected, 400, 422)
        audit = client.get(AUDIT_LOGS, headers=auth)
        assert_status(audit, 200)
        assert_no_plaintext(
            rejected.text + audit.text + serialized(persisted_rows(tmp_path, "sys_audit_log")),
            invalid_key,
            isolated_env["DEFAULT_LLM_API_KEY"],
        )
    assert_no_plaintext(caplog.text, invalid_key, isolated_env["DEFAULT_LLM_API_KEY"])


def test_ac08_compose_publishes_only_app_from_four_core_services() -> None:
    compose_path = DEPLOY_DIR / "docker-compose.yml"
    assert compose_path.is_file(), "AC-08 缺少 deploy/docker-compose.yml"

    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8-sig"))
    services = compose["services"]
    assert set(services) == {"app", "worker", "postgres", "minio"}
    assert services["app"].get("ports"), "应用必须配置宿主机端口"
    assert not services["worker"].get("ports"), "后台任务容器仅使用容器私有网络"
    assert not services["postgres"].get("ports"), "PostgreSQL 仅使用容器私有网络"
    assert not services["minio"].get("ports"), "MinIO 仅使用容器私有网络"


def test_ac08_env_example_documents_required_variables_with_placeholder_secrets() -> None:
    example_path = DEPLOY_DIR / ".env.example"
    assert example_path.is_file(), "AC-08 缺少 deploy/.env.example"

    entries = dict(
        re.findall(
            r"^\s*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*([^\r\n]*)",
            example_path.read_text(encoding="utf-8-sig"),
            re.MULTILINE,
        )
    )
    missing_names = REQUIRED_ENV_NAMES - entries.keys()
    assert not missing_names, f"环境模板缺少变量 {sorted(missing_names)}"

    secrets = {
        name: value.split(" #", 1)[0].strip().strip("\"'")
        for name, value in entries.items()
        if name == "SECRET_KEY"
        or name.endswith(
            (
                "_PASSWORD",
                "_API_KEY",
                "_SECRET",
                "_SECRET_KEY",
                "_ENCRYPTION_KEY",
                "_SIGNING_KEY",
                "_TOKEN",
            )
        )
    }
    database_url = entries["DATABASE_URL"].split(" #", 1)[0].strip().strip("\"'")
    if database_url and not PLACEHOLDER.fullmatch(database_url):
        secrets["DATABASE_URL 中的密码"] = unquote(urlsplit(database_url).password or "")
    for name, value in secrets.items():
        assert not value or PLACEHOLDER.fullmatch(value), f"{name} 应留空或使用显式占位符"
