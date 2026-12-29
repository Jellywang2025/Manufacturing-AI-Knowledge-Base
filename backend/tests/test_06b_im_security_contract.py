"""#57 AC-03。通过正式应用验证身份、原卡处置与隔离评测。"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, timedelta
from secrets import token_urlsafe
from threading import Event
from time import monotonic, time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.infra.worker_queue import Queue, Task
from app.main import create_app
from app.worker import execute
from tests.im_security_06b.platforms import (
    PROVIDERS,
    Click,
    Member,
    Platform,
    Provider,
    SentCard,
    Settings,
    click,
)
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    DEPARTMENTS,
    EMPLOYEE_PASSWORD,
    ROLES,
    USERS,
    JsonObject,
    PublicResponse,
    admin_token,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

IM = f"{API}/im"
ME = f"{API}/auth/me"
HARNESS = f"{API}/harness"
COMMITMENTS = f"{API}/otc/commitments"
DENIED = (401, 403)


@dataclass(repr=False)
class App:
    client: TestClient
    app: FastAPI
    token: str

    def auth(self, workspace: int) -> dict[str, str]:
        return headers(self.token, workspace)

    @property
    def sessions(self) -> sessionmaker[Session]:
        return self.app.state.session_factory


@pytest.fixture
def app(isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[App]:
    def no_network(_transport: object, _request: httpx.Request) -> httpx.Response:
        pytest.fail("IM 请求绕过注入的外部平台替身", pytrace=False)

    async def no_async_network(_transport: object, _request: httpx.Request) -> httpx.Response:
        pytest.fail("IM 请求绕过注入的外部平台替身", pytrace=False)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_async_network)
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", '["https://testserver"]')
    production = create_app()
    with TestClient(production, base_url="https://testserver") as client:
        yield App(client, production, admin_token(client, isolated_env))


def workspace(app: App, name: str) -> int:
    return create_workspace(app.client, app.token, name, "AC-03 合成组织")["id"]


def profile(app: App, auth: dict[str, str]) -> JsonObject:
    response = app.client.get(ME, headers=auth)
    assert_status(response, 200)
    return response.json()


def users(app: App, site: int) -> list[JsonObject]:
    response = app.client.get(USERS, headers=app.auth(site), params={"status": "all"})
    assert_status(response, 200)
    return response.json()


def configure(app: App, site: int, platform: Platform) -> int:
    app.app.state.im_transport = platform.transport
    config = platform.config
    response = app.client.put(
        f"{IM}/providers/{config.provider}", headers=app.auth(site), json=config.payload()
    )
    assert_status(response, 200, 201)
    body = response.json()
    assert (body["provider"], body["tenant_id"], body["app_id"]) == (
        config.provider,
        config.tenant,
        config.app,
    )
    assert not ({"app_secret", "callback_token", "encoding_key"} & body.keys())
    for secret in (config.secret, config.token, config.key):
        if secret and secret in response.text:
            pytest.fail("配置出口回显了合成密钥", pytrace=False)
    assert isinstance(body["id"], int) and body["id"] > 0
    return body["id"]


def employees(app: App, site: int, provider: Provider) -> dict[str, JsonObject]:
    response = app.client.get(
        f"{IM}/employees", headers=app.auth(site), params={"provider": provider}
    )
    assert_status(response, 200)
    return {row["external_id"]: row for row in response.json()["items"]}


def sync(app: App, site: int, platform: Platform) -> dict[str, JsonObject]:
    before = len(platform.calls)
    response = app.client.post(
        f"{IM}/providers/{platform.config.provider}/sync", headers=app.auth(site)
    )
    assert_status(response, 200, 201, 202)
    assert response.json()["sync_id"]
    assert platform.calls[before:], "组织同步未请求平台的通讯录"
    return employees(app, site, platform.config.provider)


def activate(
    app: App,
    site: int,
    employee_id: int,
    user_id: int,
    roles: list[int],
    scope: str,
    *,
    auth: dict[str, str] | None = None,
) -> PublicResponse:
    return app.client.post(
        f"{IM}/employees/{employee_id}/activate",
        headers=auth or app.auth(site),
        json={"user_id": user_id, "role_ids": roles, "data_scope": scope},
    )


def start_oauth(app: App, provider: Provider, site: int) -> str:
    response = app.client.get(f"{IM}/oauth/{provider}/start", params={"workspace_id": site})
    assert_status(response, 200)
    url = urlsplit(response.json()["authorization_url"])
    assert url.scheme == "https"
    assert (
        url.hostname
        in {
            "feishu": {"open.feishu.cn", "accounts.feishu.cn"},
            "dingtalk": {"login.dingtalk.com"},
            "wecom": {"open.weixin.qq.com"},
        }[provider]
    )
    query = parse_qs(url.query)
    assert query.get("redirect_uri") == [f"https://testserver/im/oauth/{provider}/callback"]
    assert not ({"access_token", "session", "jwt"} & query.keys())
    (state,) = query["state"]
    assert state
    return state


def oauth_callback(app: App, provider: Provider, state: str, code: str) -> PublicResponse:
    return app.client.post(f"{IM}/oauth/{provider}/callback", json={"state": state, "code": code})


def deny_oauth(response: PublicResponse) -> None:
    assert_status(response, *DENIED)
    assert "access_token" not in response.json()
    assert "location" not in response.headers


@pytest.mark.parametrize("provider", PROVIDERS)
def test_ac03_sync_and_admin_binding_preserve_local_roles_and_whitelist_oauth(
    app: App, provider: Provider
) -> None:
    site = workspace(app, "red06b-a")
    other = workspace(app, "red06b-b")
    selected = create_role(
        app.client, app.auth(site), role_payload("DEPT_ONLY", permissions=["system:dept:read"])
    )
    local_only = create_role(
        app.client, app.auth(site), role_payload("ALL", permissions=["system:dept:create"])
    )
    unrelated = create_role(app.client, app.auth(site), role_payload("SELF_ONLY"))
    foreign_role = create_role(app.client, app.auth(other), role_payload("DEPT_ONLY"))
    department = create_department(app.client, app.auth(site), "权限部")
    employee = create_employee(
        app.client,
        app.auth(site),
        {
            **employee_payload("red06b-local", department["id"], selected["id"]),
            "role_ids": [selected["id"], local_only["id"]],
        },
    )
    local_login = login(app.client, employee["username"], EMPLOYEE_PASSWORD)
    local_auth = headers(local_login["access_token"], site)
    assert profile(app, local_auth)["data_scope"] == "ALL"
    baseline = users(app, site)

    platform = Platform(Settings.example(provider))
    configure(app, site, platform)
    rows = sync(app, site, platform)
    for member in (platform.active, platform.pending, platform.disabled):
        row = rows[member.external_id]
        assert row["status"] == "pending" and row["user_id"] is None
    if platform.retired.external_id in rows:
        assert rows[platform.retired.external_id]["status"] == "disabled"
        assert rows[platform.retired.external_id]["user_id"] is None
    assert users(app, site) == baseline
    employee_id = rows[platform.active.external_id]["id"]
    assert_status(
        activate(
            app, site, employee_id, employee["id"], [selected["id"]], "DEPT_ONLY", auth=local_auth
        ),
        403,
    )
    for role_ids, scope in (
        ([], "DEPT_ONLY"),
        ([selected["id"]], "ALL"),
        ([unrelated["id"]], "SELF_ONLY"),
        ([foreign_role["id"]], "DEPT_ONLY"),
    ):
        assert_status(
            activate(app, site, employee_id, employee["id"], role_ids, scope), 403, 404, 422
        )
    assert employees(app, site, provider)[platform.active.external_id]["status"] == "pending"

    def bind(member: Member) -> None:
        assert_status(
            activate(
                app,
                site,
                rows[member.external_id]["id"],
                employee["id"],
                [selected["id"]],
                "DEPT_ONLY",
            ),
            200,
            201,
            204,
        )

    bind(platform.active)
    # 单独使用另一名本站用户测试停用关联，避免把多个外部身份绑定到同一本地账号。
    to_disable = create_employee(
        app.client,
        app.auth(site),
        employee_payload(
            "red06b-disabled-binding",
            department["id"],
            selected["id"],
        ),
    )
    disabled_id = rows[platform.disabled.external_id]["id"]
    assert_status(
        activate(app, site, disabled_id, to_disable["id"], [selected["id"]], "DEPT_ONLY"),
        200,
        201,
        204,
    )
    disabled_state = start_oauth(app, provider, site)
    disabled_login = oauth_callback(app, provider, disabled_state, platform.code(platform.disabled))
    assert_status(disabled_login, 200)
    disabled_auth = headers(disabled_login.json()["access_token"], site)
    assert profile(app, disabled_auth)["user_id"] == to_disable["id"]
    assert_status(
        app.client.post(f"{IM}/employees/{disabled_id}/disable", headers=app.auth(site)), 200, 204
    )
    assert_status(app.client.get(ME, headers=disabled_auth), *DENIED)

    baseline = users(app, site)
    for member, foreign in (
        (platform.pending, False),
        (platform.disabled, False),
        (platform.active, True),
        (Member("unknown_contract_member"), False),
    ):
        state = start_oauth(app, provider, site)
        deny_oauth(oauth_callback(app, provider, state, platform.code(member, foreign)))
    assert users(app, site) == baseline

    # 模拟不持有发起浏览器 cookie 的客户端重交实际签发的 state。
    unbound_state = start_oauth(app, provider, site)
    app.client.cookies.clear()
    before = len(platform.calls)
    deny_oauth(oauth_callback(app, provider, unbound_state, platform.code(platform.active)))
    assert len(platform.calls) == before
    state = start_oauth(app, provider, site)
    accepted = oauth_callback(app, provider, state, platform.code(platform.active))
    assert_status(accepted, 200)
    assert "location" not in accepted.headers
    im_auth = headers(accepted.json()["access_token"], site)
    target = profile(app, im_auth)
    assert target["user_id"] == employee["id"] and target["workspace_id"] == site
    assert target["role_ids"] == [selected["id"]] and target["data_scope"] == "DEPT_ONLY"
    assert_status(app.client.get(DEPARTMENTS, headers=im_auth), 200)
    assert_status(app.client.post(DEPARTMENTS, headers=im_auth, json={"name": "不得写入"}), 403)
    assert_status(app.client.get(ME, headers={**im_auth, "X-Workspace-Id": str(other)}), *DENIED)
    deny_oauth(oauth_callback(app, provider, state, platform.code(platform.active)))

    # 另一空间配置了同平台，收到同外部标识也不能复用本空间激活记录。
    other_platform = Platform(Settings.example(provider, "b"))
    configure(app, other, other_platform)
    other_rows = sync(app, other, other_platform)
    assert other_rows[platform.active.external_id]["status"] == "pending"
    other_state = start_oauth(app, provider, other)
    deny_oauth(
        oauth_callback(app, provider, other_state, other_platform.code(other_platform.active))
    )
    assert users(app, other) == []

    app.app.state.im_transport = platform.transport
    platform.members[0] = Member(platform.active.external_id, retired=True)
    assert sync(app, site, platform)[platform.active.external_id]["status"] == "disabled"
    state = start_oauth(app, provider, site)
    deny_oauth(oauth_callback(app, provider, state, platform.code(platform.active)))
    assert_status(app.client.get(ME, headers=im_auth), *DENIED)
    assert users(app, site) == baseline
    assert set(profile(app, local_auth)["role_ids"]) == {selected["id"], local_only["id"]}
    platform.offline = True
    before = len(platform.calls)
    local_session = login(app.client, employee["username"], EMPLOYEE_PASSWORD)
    assert profile(app, headers(local_session["access_token"], site))["user_id"] == employee["id"]
    assert len(platform.calls) == before


@pytest.mark.parametrize("provider", PROVIDERS)
def test_ac03_forged_oauth_state_denied_before_platform_exchange(
    app: App, provider: Provider
) -> None:
    platform = Platform(Settings.example(provider))
    app.app.state.im_transport = platform.transport
    deny_oauth(oauth_callback(app, provider, token_urlsafe(24), platform.code(platform.active)))
    assert platform.calls == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_ac03_local_password_login_works_with_im_offline(app: App, provider: Provider) -> None:
    site = workspace(app, "red06b-offline")
    department = create_department(app.client, app.auth(site), "断网车间")
    role = create_role(
        app.client, app.auth(site), role_payload("DEPT_ONLY", permissions=["system:dept:read"])
    )
    employee = create_employee(
        app.client,
        app.auth(site),
        employee_payload("red06b-offline-worker", department["id"], role["id"]),
    )
    platform = Platform(Settings.example(provider))
    platform.offline = True
    app.app.state.im_transport = platform.transport
    session = login(app.client, employee["username"], EMPLOYEE_PASSWORD)
    auth = headers(session["access_token"], site)
    assert profile(app, auth)["user_id"] == employee["id"]
    assert_status(app.client.get(DEPARTMENTS, headers=auth), 200)
    assert platform.calls == []


def postgres_only(app: App) -> None:
    if app.app.state.database_engine.dialect.name != "postgresql":
        pytest.skip("使用 tests.test_system_04a_postgres 插件运行独占 PostgreSQL 事务用例")


@dataclass(repr=False)
class Huaxing:
    site: int
    chair: dict[str, str]
    chair_id: int
    sales: dict[str, str]
    day: date
    chair_username: str
    chair_password: SecretStr


def huaxing(app: App) -> Huaxing:
    response = app.client.post(
        f"{API}/workspaces/sandbox/otc", headers=headers(app.token), json={"code": "red06b-huaxing"}
    )
    assert_status(response, 201)
    data = response.json()
    site = data["workspace"]["id"]
    accounts = {row["role"]: row for row in data["accounts"]}

    def sign_in(role: str) -> tuple[dict[str, str], SecretStr]:
        row = accounts[role]
        password = row["initial_password"]
        session = login(app.client, row["username"], password)
        if session["must_change_password"]:
            new_password = token_urlsafe(24)
            assert_status(
                app.client.post(
                    f"{API}/auth/change-password",
                    headers=headers(session["access_token"]),
                    json={"old_password": password, "new_password": new_password},
                ),
                200,
                204,
            )
            password = new_password
            session = login(app.client, row["username"], password)
        return headers(session["access_token"], site), SecretStr(password)

    chair, chair_password = sign_in("老板")
    sales, _ = sign_in("销售专员")
    return Huaxing(
        site=site,
        chair=chair,
        chair_id=accounts["老板"]["user_id"],
        sales=sales,
        day=date.fromisoformat(data["business_date"]),
        chair_username=accounts["老板"]["username"],
        chair_password=chair_password,
    )


def drain(app: App) -> None:
    queue = Queue(app.sessions)
    for _ in range(64):
        claim = queue.claim(kinds=("harness_event",))
        if claim is None:
            return
        execute(app.app, queue, claim)
        with app.sessions() as db:
            assert db.scalar(select(Task.error).where(Task.id == claim.id)) is None, (
                "Harness 生产消费记录了任务失败"
            )
    pytest.fail("Harness 生产队列的立即任务未收敛", pytrace=False)


@dataclass(repr=False)
class Delivery:
    platform: Platform
    config_id: int
    employee_id: int
    card: JsonObject
    sent: SentCard
    approval: str
    value: JsonObject

    @property
    def proposal_path(self) -> str:
        return f"{HARNESS}/proposals/{self.card['proposal_id']}"

    def press(
        self,
        *,
        member: str | None = None,
        message: str | None = None,
        tenant: str | None = None,
        action: str | None = None,
        signed: bool = True,
        form: JsonObject | None = None,
        timestamp: int | None = None,
    ) -> Click:
        value = self.sent.feishu_value(action) if action in {"reject", "exception"} else self.value
        return click(
            self.platform.config,
            member or self.platform.active.external_id,
            message or self.sent.message,
            action or self.approval,
            tenant=tenant,
            signed=signed,
            value=value,
            form=form,
            timestamp=timestamp,
        )

    def callback(self, app: App, request: Click) -> PublicResponse:
        return app.client.post(
            f"{IM}/callbacks/{self.platform.config.provider}/{self.config_id}",
            content=request.body,
            headers=request.headers,
            params=request.query,
        )


def deliver(app: App, case: Huaxing, provider: Provider) -> Delivery:
    platform = Platform(Settings.example(provider))
    config = configure(app, case.site, platform)
    employee = sync(app, case.site, platform)[platform.active.external_id]
    actor = profile(app, case.chair)
    assert_status(
        activate(
            app, case.site, employee["id"], case.chair_id, actor["role_ids"], actor["data_scope"]
        ),
        200,
        201,
        204,
    )
    response = app.client.post(f"{HARNESS}/scan", headers=case.chair)
    assert_status(response, 202)
    assert response.json()["queued"] > 0
    drain(app)
    inbox = app.client.get(
        f"{HARNESS}/inbox", headers=case.chair, params={"kind": "proposal", "risk": "commitment"}
    )
    assert_status(inbox, 200)
    (card,) = [
        item
        for item in inbox.json()["items"]
        if item["assignee_id"] == case.chair_id and "approve" in item["actions"]
    ]
    assert card["workspace_id"] == case.site and card["risk"] == "commitment"
    commitment = app.client.get(f"{COMMITMENTS}/{int(card['object_id'])}", headers=case.sales)
    assert_status(commitment, 200)
    source = commitment.json()
    assert source["priority"] is True
    addressed = [
        record for record in platform.sent if platform.active.external_id in str(record.body)
    ]
    if len(addressed) > 1:
        # 两个风险实例均可能发给 chair，利用原卡来源单号区分。
        addressed = [record for record in addressed if source["sales_order_no"] in str(record.body)]
    assert len(addressed) == 1, "应从正式发卡记录唯一找到 chair 的重点承诺原卡"
    (sent,) = addressed
    approval = {"feishu": "approve", "dingtalk": "approve-button", "wecom": None}[provider]
    if provider == "wecom":
        approval = sent.wecom_approval_key()
    assert approval
    value = sent.feishu_value(approval) if provider == "feishu" else {}
    return Delivery(platform, config, employee["id"], card, sent, approval, value)


def approved_events(app: App, case: Huaxing, delivery: Delivery) -> list[str]:
    with app.sessions() as db:
        return list(
            db.scalars(
                text("""
            SELECT event_id FROM harness_outbox
            WHERE workspace_id = :workspace AND proposal_id = :proposal
              AND event_type = 'proposal.approved'
            ORDER BY event_id
        """),
                {"workspace": case.site, "proposal": delivery.card["proposal_id"]},
            )
        )


def proposal(app: App, case: Huaxing, delivery: Delivery) -> JsonObject:
    response = app.client.get(delivery.proposal_path, headers=case.chair)
    assert_status(response, 200)
    return response.json()


def approved(app: App, case: Huaxing, delivery: Delivery) -> tuple[JsonObject, str]:
    result = proposal(app, case, delivery)
    assert result["version"] == delivery.card["version"] + 1
    assert result["status"] == "approved"
    (event_id,) = approved_events(app, case, delivery)
    assert event_id
    return result, event_id


def rejected_audits(app: App, case: Huaxing, delivery: Delivery) -> list[JsonObject]:
    audit = app.client.get(
        AUDIT_LOGS, headers=app.auth(case.site), params={"action": "harness.decision.denied"}
    )
    assert_status(audit, 200)
    return [row for row in audit.json() if row["resource_id"] == delivery.card["proposal_id"]]


def wait_for_contenders(app: App, blocker: int, count: int) -> None:
    if count == 1:
        wait_for_blocked_session(app.sessions, blocker)
        return
    # A second contender may wait behind the first tuple waiter, which itself waits on the holder.
    deadline = monotonic() + 8
    with app.sessions() as observer:
        while True:
            waiting = observer.scalar(
                text("""
                WITH RECURSIVE chain(pid) AS (
                    SELECT CAST(:blocker AS integer)
                    UNION
                    SELECT activity.pid FROM pg_stat_activity AS activity
                    JOIN chain ON chain.pid = ANY(pg_blocking_pids(activity.pid))
                    WHERE activity.datname = current_database() AND activity.query LIKE '%harness_proposal%'
                ) SELECT count(*) - 1 FROM chain
            """),
                {"blocker": blocker},
            )
            observer.rollback()
            if waiting is not None and waiting >= count:
                return
            assert monotonic() < deadline, "两个正式处置入口未同时等待同一提案锁"
            Event().wait(0.05)


def lock_proposal(db: Session, case: Huaxing, delivery: Delivery) -> int:
    locked = db.scalar(
        text("""
        SELECT id FROM harness_proposal WHERE workspace_id = :workspace AND id = :proposal FOR UPDATE
    """),
        {"workspace": case.site, "proposal": delivery.card["proposal_id"]},
    )
    assert locked == delivery.card["proposal_id"]
    return backend_pid(db)


def receipt_refreshed(delivery: Delivery, request: Click, response: PublicResponse) -> None:
    if (
        delivery.platform.config.provider == "feishu"
        and response.status_code == 200
        and "application/json" in response.headers.get("content-type", "")
    ):
        inline = response.json().get("card")
        if inline is not None:
            assert inline["type"] == "raw" and inline["data"]
            assert delivery.platform.updates == []
            return
    ((path, payload),) = delivery.platform.updates
    match delivery.platform.config.provider:
        case "feishu":
            assert path.endswith(f"/{delivery.sent.message}") or payload.get("token")
        case "dingtalk":
            assert (
                payload["outTrackId"] == delivery.sent.message
                and payload["cardData"]["cardParamMap"]
            )
        case "wecom":
            assert request.response_code and payload["response_code"] == request.response_code
            assert int(payload["agentid"]) == int(delivery.platform.config.app)
            assert payload["userids"] == [delivery.platform.active.external_id]


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("provider", PROVIDERS)
def test_ac03_only_valid_bound_click_approves_and_exact_replay_does_not_refresh_again(
    app: App, provider: Provider
) -> None:
    postgres_only(app)
    case = huaxing(app)
    delivery = deliver(app, case, provider)
    original = proposal(app, case, delivery)
    assert approved_events(app, case, delivery) == []
    wrong = {
        "签名": delivery.press(signed=False),
        "时效": delivery.press(timestamp=int(time()) - 25 * 3600),
        "租户": delivery.press(tenant="unrelated_contract_tenant"),
        "未激活操作者": delivery.press(member=delivery.platform.pending.external_id),
        "无匹配操作者": delivery.press(member="unbound_contract_member"),
        "原卡": delivery.press(message="unrelated_contract_card"),
        "动作": delivery.press(action="unlisted-contract-action"),
    }
    for label, invalid in wrong.items():
        rejected = delivery.callback(app, invalid)
        assert rejected.status_code in DENIED, (
            f"{provider} 错绑 {label} 返回 HTTP {rejected.status_code}"
        )
        assert proposal(app, case, delivery) == original
        assert approved_events(app, case, delivery) == []
        assert delivery.platform.updates == []

    request = delivery.press()
    accepted = delivery.callback(app, request)
    assert_status(accepted, 200, 204)
    result, event = approved(app, case, delivery)
    receipt_refreshed(delivery, request, accepted)
    updates = list(delivery.platform.updates)
    replay = delivery.callback(app, request)
    assert_status(replay, 200, 204, 409)
    assert proposal(app, case, delivery) == result
    assert approved_events(app, case, delivery) == [event]
    assert delivery.platform.updates == updates


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("action", ["reject", "exception"])
def test_ac03_feishu_original_card_accepts_reason_and_arbitrary_exception_date(
    app: App, action: str
) -> None:
    postgres_only(app)
    case = huaxing(app)
    delivery = deliver(app, case, "feishu")
    initial = proposal(app, case, delivery)
    reason = "原卡自由填写：客户已提供当批书面回执"
    # 选择与 24/48 小时提醒、自然周和常见预设均无关的工作空间业务日期。
    expiry = (case.day + timedelta(days=19)).isoformat()
    form = {"reason": reason}
    if action == "exception":
        form["expires_on"] = expiry
    request = delivery.press(action=action, form=form)
    result = delivery.callback(app, request)
    assert_status(result, 200, 204)
    receipt_refreshed(delivery, request, result)
    current = proposal(app, case, delivery)
    assert current["version"] == initial["version"] + 1 and current["status"] != initial["status"]
    assert approved_events(app, case, delivery) == []
    if action == "exception":
        ledger = app.client.get(f"{API}/knowledge/rule-assets/exceptions", headers=case.chair)
        assert_status(ledger, 200)
        assert any(
            row["expires_on"] == expiry and row["reason"] == reason
            for row in ledger.json()["items"]
        )
    else:
        audit = app.client.get(AUDIT_LOGS, headers=app.auth(case.site))
        assert_status(audit, 200)
        assert any(
            row["resource_id"] == initial["proposal_id"] and reason in str(row["diff"])
            for row in audit.json()
        )


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("provider", PROVIDERS)
def test_ac03_web_and_im_wait_for_same_card_and_only_one_approves(
    app: App, provider: Provider
) -> None:
    postgres_only(app)
    case = huaxing(app)
    delivery = deliver(app, case, provider)
    command = {
        "action": "approve",
        "version": delivery.card["version"],
        "fact_version": delivery.card["fact_version"],
    }
    im_request = delivery.press()
    assert approved_events(app, case, delivery) == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        with app.sessions.begin() as holder:
            pid = lock_proposal(holder, case, delivery)
            web = pool.submit(
                app.client.post,
                f"{delivery.proposal_path}/decisions",
                headers=case.chair,
                json=command,
            )
            im = pool.submit(delivery.callback, app, im_request)
            wait_for_contenders(app, pid, 2)
            assert not web.done() and not im.done()
        web_result, im_result = web.result(timeout=12), im.result(timeout=12)
    assert (web_result.status_code, im_result.status_code) in {(200, 409), (409, 200), (409, 204)}
    _, event = approved(app, case, delivery)
    if web_result.status_code == 200:
        assert web_result.json()["event_id"] == event
        assert delivery.platform.updates == []
    else:
        receipt_refreshed(delivery, im_request, im_result)


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("change", ["role", "binding", "fact"])
def test_ac03_im_waiter_rechecks_revocation_and_fact_changes(
    app: App, provider: Provider, change: str
) -> None:
    postgres_only(app)
    case = huaxing(app)
    delivery = deliver(app, case, provider)
    original = proposal(app, case, delivery)
    prior_audits = rejected_audits(app, case, delivery)

    def change_authority_or_fact() -> None:
        if change == "fact":
            target = f"{COMMITMENTS}/{int(delivery.card['object_id'])}"
            prior = app.client.get(target, headers=case.sales)
            assert_status(prior, 200)
            assert prior.json()["priority"] is True
            amended = app.client.patch(target, headers=case.sales, json={"priority": False})
            assert_status(amended, 200)
            assert amended.json()["priority"] is False
        elif change == "binding":
            assert_status(
                app.client.post(
                    f"{IM}/employees/{delivery.employee_id}/disable", headers=app.auth(case.site)
                ),
                200,
                204,
            )
        else:
            (role_id,) = profile(app, case.chair)["role_ids"]
            role_url = f"{ROLES}/{role_id}"
            response = app.client.get(role_url, headers=app.auth(case.site))
            assert_status(response, 200)
            role = response.json()
            revised_role = {k: role[k] for k in ("code", "name", "data_scope", "custom_dept_ids")}
            assert "harness:decide" in role["permissions"]
            revised_role["permissions"] = [
                permission for permission in role["permissions"] if permission != "harness:decide"
            ]
            assert_status(
                app.client.put(role_url, headers=app.auth(case.site), json=revised_role), 200
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        with app.sessions.begin() as holder:
            pid = lock_proposal(holder, case, delivery)
            waiter = pool.submit(delivery.callback, app, delivery.press())
            wait_for_contenders(app, pid, 1)
            assert not waiter.done()
            pool.submit(change_authority_or_fact).result(timeout=8)
            assert not waiter.done() and approved_events(app, case, delivery) == []
        result = waiter.result(timeout=12)
    assert_status(result, *((409,) if change == "fact" else DENIED))
    observer = case
    if change == "role":
        assert_status(app.client.get(delivery.proposal_path, headers=case.chair), 401)
        session = login(app.client, case.chair_username, case.chair_password.get_secret_value())
        observer = replace(case, chair=headers(session["access_token"], case.site))
    after = proposal(app, observer, delivery)
    assert (after["status"], after["version"]) == (original["status"], original["version"])
    assert approved_events(app, case, delivery) == [] and delivery.platform.updates == []
    assert len(rejected_audits(app, case, delivery)) == len(prior_audits) + 1


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("mode", ["replay", "shadow"])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_ac03_eval_leaves_real_business_notification_and_event_state_untouched(
    app: App,
    mode: str,
    provider: Provider,
) -> None:
    postgres_only(app)
    case = huaxing(app)
    delivery = deliver(app, case, provider)

    def live_state() -> tuple[list, ...]:
        with app.sessions() as db:
            return tuple(
                list(db.scalars(text(query), {"ws": case.site}))
                for query in (
                    "SELECT to_jsonb(p) FROM harness_proposal p WHERE workspace_id = :ws ORDER BY id",
                    "SELECT to_jsonb(e) FROM harness_outbox e WHERE workspace_id = :ws ORDER BY event_id",
                    "SELECT to_jsonb(t) FROM worker_task t WHERE workspace_id = :ws ORDER BY id",
                    "SELECT to_jsonb(c) FROM otc_commitment c WHERE workspace_id = :ws ORDER BY id",
                    "SELECT to_jsonb(b) FROM otc_bank_receipt b WHERE workspace_id = :ws ORDER BY id",
                )
            )

    prior = live_state()
    assert prior[0] and prior[1] and prior[3]
    external = list(delivery.platform.calls)
    assert_status(app.client.post(f"{IM}/replay", headers=case.chair, json={"mode": mode}), 403)
    response = app.client.post(f"{IM}/replay", headers=app.auth(case.site), json={"mode": mode})
    assert_status(response, 200)
    summary = response.json()
    assert summary["total"] >= 30
    assert (
        summary["false_triggers"]
        == summary["duplicate_executions"]
        == summary["stale_executions"]
        == 0
    )
    assert 0.90 <= summary["agreement_rate"] <= 1
    assert live_state() == prior
    assert delivery.platform.calls == external
