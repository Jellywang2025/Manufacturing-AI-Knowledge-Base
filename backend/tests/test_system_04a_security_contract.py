"""Spec-04a #27 AC-01。新增 HTTP 字段与路径均为拟定契约。"""

import csv
import io
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from secrets import token_urlsafe
from time import monotonic, sleep
from typing import cast

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from starlette.types import Receive, Scope, Send

from app.main import create_app
from tests import test_mcp_enterprise_contract as enterprise
from tests.test_analytics_overview_contract import Account, account
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    DEPARTMENTS,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    ROLES,
    USERS,
    JsonObject,
    admin_token,
    assert_no_plaintext,
    create_department,
    create_role,
    create_workspace,
    headers,
    mcp_token_payload,
    role_payload,
    serialized,
)

case = enterprise.case
local_model = enterprise.local_model

LOGIN = f"{API}/auth/login"
from test_system_contract import assert_status as assert_httpx_status

type PublicResponse = httpx.Response | httpx2.Response


def assert_status(response: PublicResponse, *expected: int) -> None:
    assert_httpx_status(cast(httpx.Response, response), *expected)


LOGOUT = f"{API}/auth/logout"
ME = f"{API}/auth/me"
# 拟定 POST /users/{id}/disable、/enable、/reset-password；沿用系统令牌撤销的动作路由风格。
AUDIT_CSV = f"{AUDIT_LOGS}/export"
DENIED = {401, 403}
SUCCESS = {200, 204}
PEER_A = "192.0.2.11"
PEER_B = "192.0.2.12"
ALLOWED_ORIGIN = "https://workbench.example.invalid"
ABSENT_ORIGIN = "https://other.example.invalid"


def sign_in(client: TestClient, username: str, password: str, peer: str = PEER_A) -> PublicResponse:
    return client.post(
        LOGIN, json={"username": username, "password": password}, headers={"X-Test-Peer": peer}
    )


def mcp_status(client: httpx.Client, token: str, workspace: int | str) -> int:
    # 真实回环 SSE。确认 SDK 已发送初始会话事件，然后关闭本次连接。
    with client.stream("GET", enterprise.SSE, headers=headers(token, workspace)) as response:
        if response.status_code == 200:
            assert response.headers["content-type"].startswith("text/event-stream")
            assert next(response.iter_lines(), "") == "event: endpoint"
        return response.status_code


def access(
    client: TestClient,
    protocol: httpx.Client,
    web: tuple[dict[str, str], ...],
    mcp: tuple[str, ...],
    workspace: int,
) -> dict[str, int]:
    outcomes = {
        f"web-{index}": client.get(ME, headers=auth).status_code
        for index, auth in enumerate(web, start=1)
    }
    for index, token in enumerate(mcp, start=1):
        outcomes[f"mcp-profile-{index}"] = client.get(
            ME, headers=headers(token, workspace)
        ).status_code
        outcomes[f"mcp-sse-{index}"] = mcp_status(protocol, token, workspace)
    return outcomes


def after_revocation(
    client: TestClient,
    protocol: httpx.Client,
    web: tuple[dict[str, str], ...],
    mcp: tuple[str, ...],
    workspace: int,
    *,
    accepted: bool,
    revoked: set[str] | None = None,
) -> tuple[dict[str, int], float]:
    started = monotonic()
    while True:
        outcomes = access(client, protocol, web, mcp, workspace)
        elapsed = monotonic() - started
        targeted = (outcomes[key] for key in (revoked or set(outcomes)))
        if set(targeted) <= DENIED or elapsed >= 1 or not accepted:
            return outcomes, elapsed
        sleep(0.025)


@pytest.mark.parametrize("action", ["disable", "logout"])
def test_ac01_web_logout_and_account_disable_revoke_the_expected_credentials(
    case: enterprise.Case, action: str
) -> None:
    enterprise.ready_green(case)
    client, target = case.client, case.users["ALL"]
    second_session = target.sign_in(client)
    if second_session == target.auth:
        # V1 JWT 按秒签发。同秒返回相同串时等待下一秒重新正常登录。
        sleep(1.05)
        second_session = target.sign_in(client)
    if second_session == target.auth:
        pytest.fail("两次会话仍返回同一凭据，无法验证全部会话吊销", pytrace=False)
    web = (target.auth, second_session)
    mcp = tuple(enterprise.issue(case, "ALL")[1] for _ in range(2))

    colleague = case.users["DEPT_ONLY"]
    colleague_token = enterprise.issue(case, "DEPT_ONLY")[1]
    other_dept = create_department(client, case.other_admin, "独立车间")["id"]
    other_role = create_role(client, case.other_admin, role_payload("DEPT_ONLY"))["id"]
    other = account(client, case.other_admin, "red27_other", other_dept, [other_role])
    other_token = client.post(
        MCP_TOKENS, headers=case.other_admin, json=mcp_token_payload(other.id)
    )
    assert_status(other_token, 201)
    other_mcp = headers(other_token.json()["plain_token"], other.workspace)

    with (
        enterprise.serve_http() as origin,
        httpx.Client(base_url=origin, trust_env=False, timeout=3) as protocol,
    ):
        assert set(access(client, protocol, web, mcp, case.workspace).values()) == {200}
        assert_status(client.get(ME, headers=other.auth), 200)
        assert_status(client.get(ME, headers=other_mcp), 200)
        assert mcp_status(protocol, mcp[0], other.workspace) in DENIED

        if action == "disable":
            changed = client.post(f"{USERS}/{target.id}/disable", headers=case.admin)
        else:
            changed = client.post(LOGOUT, headers=second_session)
        old_access, elapsed = after_revocation(
            client, protocol, web, mcp, case.workspace, accepted=changed.status_code in SUCCESS,
            revoked={"web-2"} if action == "logout" else None,
        )
        assert_status(client.get(ME, headers=colleague.auth), 200)
        assert mcp_status(protocol, colleague_token, case.workspace) == 200
        assert_status(client.get(ME, headers=other.auth), 200)
        assert_status(client.get(ME, headers=other_mcp), 200)

        observed = {"mutation": changed.status_code, **old_access}
        if action == "disable":
            observed["disabled-login"] = sign_in(
                client, target.username, EMPLOYEE_PASSWORD
            ).status_code
            observed["enable"] = client.post(
                f"{USERS}/{target.id}/enable", headers=case.admin
            ).status_code
        fresh = sign_in(client, target.username, EMPLOYEE_PASSWORD)
        observed["fresh-login"] = fresh.status_code
        if fresh.status_code == 200:
            fresh_web = headers(fresh.json()["access_token"], case.workspace)
            observed["fresh-web"] = client.get(ME, headers=fresh_web).status_code
        if changed.status_code in SUCCESS and observed.get("enable", 204) in SUCCESS:
            fresh_token = enterprise.issue(case, "ALL")[1]
            assert mcp_status(protocol, fresh_token, case.workspace) == 200
        observed.update(
            {
                f"still-revoked:{name}": status
                for name, status in access(client, protocol, web, mcp, case.workspace).items()
            }
        )
        expected = {"mutation": SUCCESS, "fresh-login": {200}, "fresh-web": {200}}
        for name in old_access:
            status = DENIED if action == "disable" or name == "web-2" else {200}
            expected[name] = status
            expected[f"still-revoked:{name}"] = status
        if action == "disable":
            expected.update({"disabled-login": DENIED, "enable": SUCCESS})

        failures = {key: status for key, status in observed.items() if status not in expected[key]}
        assert not failures, f"{action} 的状态与权限契约不符（HTTP 状态）{failures}"
        assert elapsed <= 1, f"{action} 完成后 {elapsed:.3f} 秒才确认目标凭据已拒绝"


@pytest.fixture
def client(isolated_env: dict[str, str]) -> Iterator[TestClient]:
    # 仅设置 ASGI 连接对端，移除测试控制头。路由、鉴权、限流、审计均使用真实应用。
    app = create_app()

    async def with_peer(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            peer = PEER_A
            request_headers = []
            for name, value in scope["headers"]:
                if name == b"x-test-peer":
                    peer = str(ip_address(value.decode("ascii")))
                else:
                    request_headers.append((name, value))
            scope = {**scope, "client": (peer, 45000), "headers": request_headers}
        await app(scope, receive, send)

    with TestClient(with_peer, base_url="https://testserver") as test_client:
        yield test_client


@dataclass(frozen=True, repr=False)
class Organization:
    admin: dict[str, str]
    other_admin: dict[str, str]
    employee: Account
    role: JsonObject


@pytest.fixture
def org(client: TestClient, isolated_env: dict[str, str]) -> Organization:
    admin = admin_token(client, isolated_env)
    org_id = create_workspace(client, admin, "red27-a", "红灯工作空间甲")["id"]
    other_id = create_workspace(client, admin, "red27-b", "红灯工作空间乙")["id"]
    auth, other_auth = headers(admin, org_id), headers(admin, other_id)
    dept = create_department(client, auth, "权限测试车间")["id"]
    role = create_role(
        client,
        auth,
        role_payload("DEPT_ONLY", permissions=["system:dept:read", "system:dept:create"]),
    )
    employee = account(client, auth, "red27_employee", dept, [role["id"]])
    return Organization(auth, other_auth, employee, role)


def test_ac01_user_admin_actions_require_permission_and_workspace(
    client: TestClient, org: Organization
) -> None:
    admin, other_admin, employee = org.admin, org.other_admin, org.employee
    disable = f"{USERS}/{employee.id}/disable"
    far_dept = create_department(client, other_admin, "空间乙独有部门")["id"]
    issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(employee.id))
    assert_status(issued, 201)
    mcp_auth = headers(issued.json()["plain_token"], employee.workspace)
    assert_status(client.get(ME, headers=mcp_auth), 200)
    paths = (
        ("匿名停用", client.post(disable), DENIED),
        ("普通员工停用", client.post(disable, headers=employee.auth), {403}),
        ("所选空间无该员工", client.post(disable, headers=other_admin), {403, 404}),
        ("匿名登出", client.post(LOGOUT), DENIED),
        ("企业 MCP 凭据登出", client.post(LOGOUT, headers=mcp_auth), DENIED),
        (
            "员工跨空间读取部门",
            client.get(
                DEPARTMENTS,
                headers=employee.auth | {"X-Workspace-Id": other_admin["X-Workspace-Id"]},
            ),
            {403},
        ),
    )
    unexpected = {
        label: response.status_code
        for label, response, want in paths
        if response.status_code not in want
    }
    assert_status(client.get(ME, headers=employee.auth), 200)
    assert_status(client.get(ME, headers=admin), 200)
    assert_status(client.get(ME, headers=mcp_auth), 200)
    own_departments = client.get(DEPARTMENTS, headers=employee.auth)
    assert_status(own_departments, 200)
    assert own_departments.json() and far_dept not in {row["id"] for row in own_departments.json()}
    assert not unexpected, f"鉴权结果不符（HTTP 状态）{unexpected}"


def test_ac01_role_permission_removed_from_existing_workbench_session(
    client: TestClient, org: Organization
) -> None:
    admin, employee, role = org.admin, org.employee, org.role
    create_department(client, employee.auth, "收回权限前可以创建")
    assert_status(client.get(DEPARTMENTS, headers=employee.auth), 200)
    payload = role_payload("DEPT_ONLY")
    assert_status(client.put(f"{ROLES}/{role['id']}", headers=admin, json=payload), 200)
    assert_status(client.get(DEPARTMENTS, headers=employee.auth), 401, 403)
    assert_status(client.get(DEPARTMENTS, headers=employee.sign_in(client)), 403)
    attempted_name = "撤权后应阻止的写入"
    assert_status(
        client.post(DEPARTMENTS, headers=employee.auth, json={"name": attempted_name}), 401, 403
    )
    departments = client.get(DEPARTMENTS, headers=admin)
    assert_status(departments, 200)
    assert attempted_name not in {row["name"] for row in departments.json()}


def test_ac01_admin_reset_invalidates_previous_password_and_session(
    client: TestClient, org: Organization
) -> None:
    admin, employee = org.admin, org.employee
    assert_status(client.get(ME, headers=employee.auth), 200)
    reset_password = token_urlsafe(24)
    changed = client.post(
        f"{USERS}/{employee.id}/reset-password",
        headers=admin,
        json={"new_password": reset_password},
    )
    old_session = client.get(ME, headers=employee.auth)
    old_login = sign_in(client, employee.username, EMPLOYEE_PASSWORD)
    new_login = sign_in(client, employee.username, reset_password)
    assert_no_plaintext(changed.text + new_login.text, reset_password)
    assert_status(changed, 200, 204)
    assert_status(old_session, 401, 403)
    assert_status(old_login, 401, 403)
    assert_status(new_login, 200)


def expect_security_headers(response: PublicResponse) -> None:
    problems = []
    if not response.headers.get("content-security-policy", "").strip():
        problems.append("Content-Security-Policy")
    if response.headers.get("x-frame-options", "").upper() not in {"DENY", "SAMEORIGIN"}:
        problems.append("X-Frame-Options")
    if response.headers.get("x-content-type-options", "").lower() != "nosniff":
        problems.append("X-Content-Type-Options")
    assert not problems, f"HTTP {response.status_code} 的安全头缺失或无效 {problems}"


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", f"{API}/health", None, 200),
        ("GET", ME, None, 401),
        ("POST", LOGIN, {}, 422),
        ("GET", f"{API}/missing-red27-route", None, 404),
    ],
)
def test_ac01_security_headers_apply_to_success_and_errors(
    client: TestClient, method: str, path: str, body: JsonObject | None, status: int
) -> None:
    response = client.request(method, path, json=body)
    assert_status(response, status)
    expect_security_headers(response)


@pytest.mark.parametrize("hsts_enabled", [True, False])
def test_ac01_configured_cors_and_hsts_use_public_http(
    isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, hsts_enabled: bool
) -> None:
    # 拟定显式允许的来源列表及 HTTPS 的 HSTS 开关。
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", f'["{ALLOWED_ORIGIN}"]')
    monkeypatch.setenv("SECURITY_HSTS_ENABLED", str(hsts_enabled).lower())
    with TestClient(create_app(), base_url="https://testserver") as client:
        preflight = {"Access-Control-Request-Method": "POST"}
        allowed = client.options(LOGIN, headers=preflight | {"Origin": ALLOWED_ORIGIN})
        excluded = client.options(LOGIN, headers=preflight | {"Origin": ABSENT_ORIGIN})
        good = client.get(f"{API}/health", headers={"Origin": ALLOWED_ORIGIN})
        error = client.get(ME, headers={"Origin": ALLOWED_ORIGIN})
        assert excluded.headers.get("access-control-allow-origin") is None
        observed = (
            allowed.headers.get("access-control-allow-origin"),
            good.headers.get("access-control-allow-origin"),
            error.headers.get("access-control-allow-origin"),
            "max-age=" in good.headers.get("strict-transport-security", ""),
            "max-age=" in error.headers.get("strict-transport-security", ""),
        )
        assert observed == (
            ALLOWED_ORIGIN,
            ALLOWED_ORIGIN,
            ALLOWED_ORIGIN,
            hsts_enabled,
            hsts_enabled,
        )


def wait_for_lockout(
    client: TestClient,
    dimension: str,
    account_name: str,
    wrong_password: str,
    *,
    peer_range: int = 0,
) -> PublicResponse:
    # 合成错误输入的有界验收预算。以首次出现 429 为信号，不固定命中次数。
    for index in range(32):
        username = f"red27_unknown_{index}" if dimension == "ip" else account_name
        peer = PEER_A if dimension == "ip" else f"198.51.100.{peer_range + index + 1}"
        response = sign_in(client, username, wrong_password, peer)
        assert_status(response, 401, 403, 429)
        if response.status_code == 429:
            return response
    pytest.fail(f"{dimension} 维度的连续登录失败未触发 429", pytrace=False)


@pytest.mark.parametrize("dimension", ["ip", "account"])
def test_ac01_login_lockout_is_independent_by_ip_and_account(
    client: TestClient,
    org: Organization,
    dimension: str,
) -> None:
    admin, employee, role = org.admin, org.employee, org.role
    peer_employee = account(
        client,
        admin,
        "red27_unlocked",
        client.get(ME, headers=employee.auth).json()["dept_id"],
        [role["id"]],
    )
    assert_status(sign_in(client, employee.username, EMPLOYEE_PASSWORD, PEER_B), 200)
    response = wait_for_lockout(client, dimension, employee.username, token_urlsafe(16))
    blocked_peer = PEER_A if dimension == "ip" else PEER_B
    blocked = sign_in(client, employee.username, EMPLOYEE_PASSWORD, blocked_peer)
    control_user = employee.username if dimension == "ip" else peer_employee.username
    control = sign_in(client, control_user, EMPLOYEE_PASSWORD, PEER_B)
    assert_status(blocked, 429)
    assert_status(control, 200)
    expect_security_headers(response)


@pytest.fixture
def short_initial_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    # 拟定测试使用短初始锁定，读 Retry-After 来等待完整一轮，避免强绑默认阈值。
    monkeypatch.setenv("LOGIN_LOCK_BASE_SECONDS", "1")


def test_ac01_repeated_account_lockout_increases_backoff(
    short_initial_lock: None, client: TestClient, isolated_env: dict[str, str]
) -> None:
    username = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
    wrong = token_urlsafe(16)
    first = wait_for_lockout(client, "account", username, wrong)
    first_delay = first.headers.get("retry-after", "")
    assert first_delay.isdecimal() and 0 < int(first_delay) <= 5
    sleep(int(first_delay) + 0.1)
    second = wait_for_lockout(client, "account", username, wrong, peer_range=64)
    second_delay = second.headers.get("retry-after", "")
    assert second_delay.isdecimal() and int(second_delay) > int(first_delay)


@pytest.fixture
def audit_activity(client: TestClient, org: Organization) -> tuple[str, str, int, str]:
    admin, employee, role = org.admin, org.employee, org.role
    role_path = f"{ROLES}/{role['id']}"
    payload = role_payload("DEPT_ONLY", permissions=role["permissions"])
    assert_status(client.put(role_path, headers=admin, json=payload | {"name": "窗口外角色"}), 200)
    start = datetime.now(UTC).isoformat()
    assert_status(client.put(role_path, headers=admin, json=payload | {"name": "审计角色甲"}), 200)
    change = client.put(
        role_path,
        headers=admin | {"X-Test-Peer": PEER_B},
        json=payload | {"name": "审计角色乙"},
    )
    assert_status(change, 200)
    create_department(client, employee.auth, "审计访客部门")
    end = datetime.now(UTC).isoformat()
    create_department(client, admin, "窗口外部门")
    actor_id = client.get(ME, headers=admin).json()["user_id"]
    return start, end, actor_id, change.headers.get("x-request-id", "")


def test_ac01_audit_fields_and_actual_before_after(
    client: TestClient,
    org: Organization,
    audit_activity: tuple[str, str, int, str],
) -> None:
    admin, role = org.admin, org.role
    _, _, actor_id, request_id = audit_activity
    response = client.get(AUDIT_LOGS, headers=admin)
    assert_status(response, 200)
    updates = [
        row
        for row in response.json()
        if row["action"] == "role.update" and row["resource_id"] == role["id"]
    ]
    assert len(updates) == 3
    latest = max(updates, key=lambda row: row["id"])
    assert latest["user_id"] == actor_id
    # 拟定兼容既有 action，另增中文 action_label 与 diff.before/after。
    expected_fields = {"ip", "request_id", "actor_name", "action_label", "diff"}
    assert expected_fields <= latest.keys(), f"审计缺字段 {expected_fields - latest.keys()}"
    assert latest["ip"] == PEER_B
    assert request_id and latest["request_id"] == request_id
    assert latest["actor_name"].strip()
    assert any("\u4e00" <= char <= "\u9fff" for char in latest["action_label"])
    assert latest["diff"]["before"]["name"] == "审计角色甲"
    assert latest["diff"]["after"]["name"] == "审计角色乙"


def test_ac01_audit_uses_operator_name_not_just_login_id(
    client: TestClient, org: Organization
) -> None:
    admin, employee, role = org.admin, org.employee, org.role
    profile = client.get(ME, headers=employee.auth)
    actor_name = "陈小程"
    # 拟定员工编辑复用 PUT 和 dept_id/role_ids，并可设置 display_name。
    updated = client.put(
        f"{USERS}/{employee.id}",
        headers=admin,
        json={
            "display_name": actor_name,
            "dept_id": profile.json()["dept_id"],
            "role_ids": [role["id"]],
        },
    )
    assert_status(updated, 200, 204)
    dept = create_department(client, employee.sign_in(client), "按姓名追溯部门")
    rows = client.get(AUDIT_LOGS, headers=admin).json()
    matching = [
        row
        for row in rows
        if row["action"] == "department.create" and row["resource_id"] == dept["id"]
    ]
    assert len(matching) == 1
    assert matching[0]["actor_name"] == actor_name


@pytest.mark.parametrize("filter_type", ["time", "actor", "action", "page"])
def test_ac01_audit_filters_and_pagination(
    client: TestClient,
    org: Organization,
    audit_activity: tuple[str, str, int, str],
    filter_type: str,
) -> None:
    admin, employee = org.admin, org.employee
    start, end, actor_id, _ = audit_activity
    # 拟定 start_at/end_at、user_id、action、offset，沿用 V1 limit 与数组返回。
    params = {
        "time": {"start_at": start, "end_at": end},
        "actor": {"user_id": str(employee.id)},
        "action": {"action": "role.update"},
        "page": {
            "start_at": start,
            "end_at": end,
            "user_id": str(actor_id),
            "action": "role.update",
            "limit": "1",
        },
    }[filter_type]
    response = client.get(AUDIT_LOGS, headers=admin, params=params)
    assert_status(response, 200)
    rows = response.json()
    assert rows
    if filter_type == "time":
        assert len(rows) == 3
        bounds = datetime.fromisoformat(start), datetime.fromisoformat(end)
        assert all(
            bounds[0] <= datetime.fromisoformat(row["created_at"]) <= bounds[1] for row in rows
        )
    elif filter_type == "actor":
        assert {row["user_id"] for row in rows} == {employee.id}
    elif filter_type == "action":
        assert [row["action"] for row in rows] == ["role.update"] * 3
    else:
        next_page = client.get(AUDIT_LOGS, headers=admin, params=params | {"offset": "1"})
        empty_page = client.get(AUDIT_LOGS, headers=admin, params=params | {"offset": "2"})
        assert_status(next_page, 200)
        assert_status(empty_page, 200)
        (first_row,), (second_row,) = rows, next_page.json()
        assert first_row["id"] != second_row["id"]
        assert empty_page.json() == []


def test_ac01_audit_csv_respects_scope_filters_and_keeps_credentials_private(
    client: TestClient,
    org: Organization,
    audit_activity: tuple[str, str, int, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    admin, other_admin, employee = org.admin, org.other_admin, org.employee
    start, end, actor_id, request_id = audit_activity
    issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(employee.id))
    assert_status(issued, 201)
    plain_mcp = issued.json()["plain_token"]
    params = {"start_at": start, "end_at": end, "user_id": actor_id, "action": "role.update"}
    exported = client.get(AUDIT_CSV, headers=admin, params=params)
    full_export = client.get(AUDIT_CSV, headers=admin)
    other_export = client.get(AUDIT_CSV, headers=other_admin, params=params)
    missing_permission = client.get(AUDIT_CSV, headers=employee.auth)
    anonymous = client.get(AUDIT_CSV)
    mcp_export = client.get(AUDIT_CSV, headers=headers(plain_mcp, employee.workspace))
    listing = client.get(AUDIT_LOGS, headers=admin)
    assert_status(listing, 200)
    assert_no_plaintext(
        serialized(listing.json())
        + full_export.text
        + exported.text
        + other_export.text
        + caplog.text,
        plain_mcp,
        EMPLOYEE_PASSWORD,
        employee.auth["Authorization"].removeprefix("Bearer "),
    )
    observed = {
        "export": exported.status_code,
        "full-export": full_export.status_code,
        "other-workspace": other_export.status_code,
        "missing-permission": missing_permission.status_code,
        "anonymous": anonymous.status_code,
        "mcp": mcp_export.status_code,
    }
    expected = {
        "export": {200},
        "full-export": {200},
        "other-workspace": {200},
        "missing-permission": {403},
        "anonymous": DENIED,
        "mcp": DENIED,
    }
    unexpected = {key: value for key, value in observed.items() if value not in expected[key]}
    assert not unexpected, f"CSV 导出权限或入口状态不符 {unexpected}"
    assert exported.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(exported.text.removeprefix("\ufeff"))))
    assert [row["action"] for row in rows] == ["role.update", "role.update"]
    assert request_id in {row["request_id"] for row in rows}
    assert list(csv.DictReader(io.StringIO(other_export.text.removeprefix("\ufeff")))) == []
