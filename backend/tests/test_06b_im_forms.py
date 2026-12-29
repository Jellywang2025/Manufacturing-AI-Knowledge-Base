"""AC-03 IM 切片契约。S2 替身仅用于观察统一处置，真状态机由独立验收覆盖。"""

import json
from base64 import b64encode
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from secrets import token_bytes
from threading import Event
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import (
    BindingCheck,
    DecisionCommand,
    DecisionReceipt,
    Notification,
    ProposalCard,
    Provider,
)
from app.modules.im.provider import PlatformError
from app.modules.system.models import WebSessionRevocation
from tests.im_security_06b.platforms import Click, Platform, SentCard, Settings, click
from tests.test_06b_im_security_contract import (
    API,
    IM,
    App,
    activate,
    configure,
    oauth_callback,
    sync,
    workspace,
)
from tests.test_06b_im_security_contract import app as _protected_app
from tests.test_system_contract import (
    AUDIT_LOGS,
    EMPLOYEE_PASSWORD,
    PublicResponse,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    login,
    role_payload,
)

im_app = _protected_app


class DecisionObserver:
    """仅记录受保护入口实际给 S2 的命令和原身份。"""

    def __init__(self, case: ProposalCard):
        self.card = case
        self.commands: list[DecisionCommand] = []
        self.fail_after_binding = False
        self.readable = True

    def get(self, db: Session, actor: PermissionContext, proposal_id: int) -> ProposalCard:
        assert actor.user_id == self.card.assignee_id and proposal_id == self.card.proposal_id
        if not self.readable:
            raise HTTPException(404, "未找到可访问的提案")
        return self.card

    def decide(
        self,
        db: Session,
        actor: PermissionContext,
        proposal_id: int,
        command: DecisionCommand,
        *,
        channel: str,
        check_binding: BindingCheck,
    ) -> DecisionReceipt:
        assert channel == "im" and check_binding is not None
        assert actor.role_ids and actor.user_id == self.card.assignee_id
        check_binding(db, actor)
        if self.fail_after_binding or any(
            item.version == command.version for item in self.commands
        ):
            raise HTTPException(409, "提案已处置")
        self.commands.append(command)
        return DecisionReceipt(
            proposal_id=proposal_id,
            version=command.version + 1,
            status="handled",
            message="处置已提交",
            event_id="im-test-receipt",
        )


class CardPlatform(Platform):
    update_offline = False
    receipt_started: Event | None = None
    release_receipt: Event | None = None
    revoke_session: Callable[[], None] | None = None
    org_matches = True
    omit_oauth_org = False
    token_offline = False
    omit_send_code = False

    def respond(self, request: httpx.Request) -> httpx.Response:
        if self.token_offline and request.url.path in {
            "/open-apis/auth/v3/tenant_access_token/internal",
            f"/v1.0/oauth2/{self.config.tenant}/token",
            "/cgi-bin/gettoken",
        }:
            return httpx.Response(503)
        if request.url.path == f"/v1.0/oauth2/{self.config.tenant}/token":
            return (
                httpx.Response(200, json={"access_token": "ding-contract"})
                if self.org_matches
                else httpx.Response(400, json={"code": "unauthorized.client"})
            )
        if (
            self.receipt_started is not None
            and request.method == "PATCH"
            and request.url.path.startswith("/open-apis/im/v1/messages/")
        ):
            content = json.loads(json.loads(request.content)["content"])
            if content["header"]["title"]["content"] == "处置回执":
                self.receipt_started.set()
                assert self.release_receipt is not None and self.release_receipt.wait(8)
        if (
            self.revoke_session is not None
            and request.url.path == "/open-apis/contact/v3/departments/0/children"
        ):
            self.revoke_session()
            self.revoke_session = None
        if self.update_offline and request.url.path in {
            "/v1.0/card/instances",
            "/cgi-bin/message/update_template_card",
        }:
            raise httpx.ConnectError("合成平台刷新连接失败", request=request)
        if request.url.path == "/cgi-bin/message/send":
            payload = json.loads(request.content)
            if payload["template_card"]["card_type"] == "text_notice":
                self.sent.append(SentCard("readonly-cc", payload))
                return httpx.Response(200, json={"errcode": 0, "msgid": "readonly-cc"})
        response = super().respond(request)
        if request.url.path == "/v1.0/oauth2/userAccessToken":
            payload = response.json()
            if self.omit_oauth_org:
                payload.pop("corpId", None)
            return httpx.Response(200, json=payload)
        if request.url.path == "/cgi-bin/message/send":
            if self.omit_send_code:
                return response
            return httpx.Response(
                200, json={**response.json(), "response_code": "synthetic-one-use-code"}
            )
        return response


def setup_card(
    app: App, platform: CardPlatform, *, escalated: bool = False
) -> tuple[int, int, DecisionObserver, SentCard]:
    site = workspace(app, "im-form-sandbox")
    department = create_department(app.client, app.auth(site), "本地决策部门")
    role = create_role(
        app.client,
        app.auth(site),
        role_payload(
            "SELF_ONLY",
            permissions=["harness:read", "harness:decide"],
        ),
    )
    employee = create_employee(
        app.client,
        app.auth(site),
        employee_payload(
            "im-form-observer",
            department["id"],
            role["id"],
        ),
    )
    login(app.client, employee["username"], EMPLOYEE_PASSWORD)
    config_id = configure(app, site, platform)
    row = sync(app, site, platform)[platform.active.external_id]
    assert_status(activate(app, site, row["id"], employee["id"], [role["id"]], "SELF_ONLY"), 200)
    card = ProposalCard(
        workspace_id=site,
        proposal_id=1,
        version=1,
        risk="receivable",
        object_id="TEST-AR-101",
        fact_version="fact-1",
        assignee_id=employee["id"],
        status="pending",
        level="high",
        facts={},
        impact={},
        options=[],
        actions=[] if escalated else ["approve", "reject", "exception"],
    )
    observer = DecisionObserver(card)
    app.app.state.harness = observer
    notice = Notification(
        "im-test-created",
        site,
        card.proposal_id,
        card.version,
        card.assignee_id,
        "escalated" if escalated else "created",
    )
    app.app.state.im.notify(notice)
    app.app.state.im.notify(replace(notice, event_id="im-test-retry"))
    (sent,) = platform.sent
    assert "TEST-AR-101" in str(sent.body)
    return site, config_id, observer, sent


@pytest.mark.parametrize("kind", ["dingtalk", "wecom"])
@pytest.mark.parametrize("action", ["reject", "exception"])
def test_ac03_embedded_form_uses_bound_actor_and_returns_original_card_receipt(
    im_app: App,
    kind: Provider,
    action: str,
) -> None:
    app = im_app
    platform = CardPlatform(Settings.example(kind))
    site, _config, observer, sent = setup_card(app, platform)
    href = (
        sent.body["cardData"]["cardParamMap"]["formUrl"]
        if kind == "dingtalk"
        else next(
            button["url"]
            for button in sent.body["template_card"]["button_list"]
            if button.get("type") == 1
        )
    )
    if kind == "dingtalk":
        app_link = urlsplit(href)
        assert app_link.hostname == "applink.dingtalk.com"
        query = parse_qs(app_link.query)
        assert query["target"] == ["panel"]
        href = query["url"][0]
    path = f"{API}{urlsplit(href).path}"
    assert_status(app.client.get(path), 401)
    launch = app.client.get(path + "/start")
    assert_status(launch, 200)
    state = parse_qs(urlsplit(launch.json()["authorization_url"]).query)["state"][0]
    foreign = oauth_callback(app, kind, state, platform.code(platform.pending))
    assert_status(foreign, 403)
    assert observer.commands == []
    launch = app.client.get(path + "/start")
    state = parse_qs(urlsplit(launch.json()["authorization_url"]).query)["state"][0]
    session = oauth_callback(app, kind, state, platform.code(platform.active))
    assert_status(session, 200)
    assert session.json() == {"form_path": path.removeprefix(API)}
    assert "HttpOnly" in session.headers["Set-Cookie"]
    assert app.client.get(path).json()["actions"] == ["reject", "exception"]
    reason = "自由填写：客户先签收替代批次，预计下周补交这一批"
    expiry = (date.today() + timedelta(days=19)).isoformat()
    body = {
        "action": action,
        "reason": reason,
        **({"expires_on": expiry} if action == "exception" else {}),
    }
    assert_status(
        app.client.post(path, json=body, headers={"Origin": "https://unauthorized.invalid"}), 403
    )
    platform.update_offline = True
    response = app.client.post(path, json=body, headers={"Origin": "https://testserver"})
    assert_status(response, 200)
    assert response.json()["refresh_status"] == "failed"
    (submitted,) = observer.commands
    assert submitted.action == action and submitted.reason == reason
    assert submitted.expires_on == (date.fromisoformat(expiry) if action == "exception" else None)
    assert platform.updates == []
    assert_status(app.client.post(path, json=body, headers={"Origin": "https://testserver"}), 200)
    assert len(observer.commands) == 1 and platform.updates == []
    platform.update_offline = False
    rows = app.client.get(
        f"{IM}/history?kind=receipt&status=failed", headers=app.auth(site)
    ).json()["items"]
    (record,) = rows
    receipt_id = record["detail"]["receipt_id"]
    refreshed = app.client.post(f"{IM}/receipts/{receipt_id}/refresh", headers=app.auth(site))
    assert_status(refreshed, 200)
    assert refreshed.json()["refresh_status"] == "refreshed"
    ((_endpoint, payload),) = platform.updates
    if kind == "dingtalk":
        assert payload["outTrackId"] == platform.sent[0].message
    else:
        assert payload["response_code"] == "synthetic-one-use-code"
        assert payload["userids"] == [platform.active.external_id]
    assert len(observer.commands) == 1


@pytest.mark.parametrize("kind", ["feishu", "dingtalk", "wecom"])
def test_ac03_updates_same_recipient_card_and_rejects_old_action(
    im_app: App, kind: Provider
) -> None:
    app = im_app
    config = Settings.example(kind)
    if kind == "wecom":
        config = replace(config, key=b64encode(token_bytes(32)).decode().rstrip("="))
    platform = CardPlatform(config)
    site, config_id, observer, sent = setup_card(app, platform)
    old = observer.card
    observer.card = old.model_copy(update={"version": 2, "fact_version": "fact-2"})
    update = Notification("im-mutation-v2", site, old.proposal_id, 2, old.assignee_id, "created")
    app.app.state.im.notify(update)
    app.app.state.im.notify(replace(update, event_id="retry-for-same-version"))
    assert len(platform.sent) == 1
    ((endpoint, replaced),) = platform.updates
    if kind == "feishu":
        assert endpoint.endswith(sent.message)
        approval = old_approval = "approve"
        value = SentCard(sent.message, replaced).feishu_value("approve")
        old_value = sent.feishu_value("approve")
    elif kind == "dingtalk":
        assert replaced["outTrackId"] == sent.message
        approval = old_approval = "approve-button"
        old_value = {"cardVersion": sent.body["cardData"]["cardParamMap"]["cardVersion"]}
        value = {"cardVersion": replaced["cardData"]["cardParamMap"]["cardVersion"]}
    else:
        assert replaced["template_card"]["task_id"] == sent.message
        approval = SentCard(sent.message, replaced).wecom_approval_key()
        old_approval = sent.wecom_approval_key()
        value = old_value = {}
    path = f"{IM}/callbacks/{kind}/{config_id}"
    old_click = click(
        config, platform.active.external_id, sent.message, old_approval, value=old_value
    )
    assert_status(
        app.client.post(
            path, content=old_click.body, headers=old_click.headers, params=old_click.query
        ),
        403,
    )
    assert len(_denial_records(app, site)) == 1
    assert observer.commands == []
    current_click = click(config, platform.active.external_id, sent.message, approval, value=value)
    for _ in range(2):
        assert_status(
            app.client.post(
                path,
                content=current_click.body,
                headers=current_click.headers,
                params=current_click.query,
            ),
            200,
        )
    (approved,) = observer.commands
    assert approved.version == 2 and approved.fact_version == "fact-2"
    assert len(platform.updates) == 2


@pytest.mark.parametrize("kind", ["feishu", "dingtalk", "wecom"])
def test_ac03_readonly_escalation_is_still_delivered(im_app: App, kind: Provider) -> None:
    platform = CardPlatform(Settings.example(kind))
    _site, _config, observer, sent = setup_card(im_app, platform, escalated=True)
    if kind == "feishu":
        assert "callback" not in sent.body["content"] and "查看原单与证据" in sent.body["content"]
    elif kind == "dingtalk":
        fields = sent.body["cardData"]["cardParamMap"]
        assert fields["approveVisible"] == "false" and fields["detailUrl"] and not fields["formUrl"]
    else:
        assert sent.body["template_card"]["card_type"] == "text_notice"
        assert "button_list" not in sent.body["template_card"]
    assert observer.commands == []


def _post_click(
    app: App, config_id: int, platform: CardPlatform, sent: SentCard, action: str, *, value=None
) -> tuple[PublicResponse, Click]:
    envelope = click(
        platform.config, platform.active.external_id, sent.message, action, value=value
    )
    result = app.client.post(
        f"{IM}/callbacks/{platform.config.provider}/{config_id}",
        content=envelope.body,
        headers=envelope.headers,
        params=envelope.query,
    )
    return result, envelope


def _form_path(sent: SentCard) -> str:
    return (
        API
        + urlsplit(
            next(
                button["url"]
                for button in sent.body["template_card"]["button_list"]
                if button.get("type") == 1
            )
        ).path
    )


def _form_login(app: App, path: str, platform: CardPlatform) -> None:
    launched = app.client.get(path + "/start")
    assert_status(launched, 200)
    state = parse_qs(urlsplit(launched.json()["authorization_url"]).query)["state"][0]
    assert_status(
        oauth_callback(app, platform.config.provider, state, platform.code(platform.active)), 200
    )


def _wecom_form_button(sent: SentCard) -> str:
    return next(
        button["key"]
        for button in sent.body["template_card"]["button_list"]
        if button["text"] == "开启表单"
    )


def _denial_records(app: App, site: int):
    return app.client.get(
        AUDIT_LOGS, headers=app.auth(site), params={"action": "harness.decision.denied"}
    ).json()


@pytest.mark.parametrize("action", ["reject", "exception"])
def test_ac03_wecom_replaced_card_can_prepare_code_and_complete_form(
    im_app: App, action: str
) -> None:
    config = replace(Settings.example("wecom"), key=b64encode(token_bytes(32)).decode().rstrip("="))
    platform = CardPlatform(config)
    site, config_id, observer, original = setup_card(im_app, platform)
    _form_login(im_app, _form_path(original), platform)
    old = observer.card
    observer.card = old.model_copy(update={"version": 2, "fact_version": "fact-2"})
    im_app.app.state.im.notify(
        Notification("im-wecom-v2", site, old.proposal_id, 2, old.assignee_id, "created")
    )
    ((_endpoint, body),) = platform.updates
    current = SentCard(original.message, body)
    path = _form_path(current)
    assert_status(im_app.client.get(path), 401)  # 相同浏览器已有另一张卡的合法凭据。
    _form_login(im_app, path, platform)
    view = im_app.client.get(path)
    assert_status(view, 200)
    assert view.json()["needs_form_code"] is True
    assert_status(
        im_app.client.post(
            path,
            json={"action": "reject", "reason": "还未取码"},
            headers={"Origin": "https://testserver"},
        ),
        409,
    )
    (unlock,) = [
        button["key"]
        for button in body["template_card"]["button_list"]
        if button["text"] == "开启表单"
    ]
    first, proof = _post_click(im_app, config_id, platform, current, unlock)
    assert_status(first, 200)
    duplicate = im_app.client.post(
        f"{IM}/callbacks/wecom/{config_id}",
        content=proof.body,
        headers=proof.headers,
        params=proof.query,
    )
    assert_status(duplicate, 200)
    assert observer.commands == [] and len(platform.updates) == 1
    form = {"action": action, "reason": "成套件按客户书面确认分批签收"}
    if action == "exception":
        form["expires_on"] = (date.today() + timedelta(days=23)).isoformat()
    result = im_app.client.post(path, json=form, headers={"Origin": "https://testserver"})
    assert_status(result, 200)
    assert result.json()["refresh_status"] == "refreshed"
    assert platform.updates[-1][1]["response_code"] == proof.response_code
    assert len(platform.sent) == 1 and len(observer.commands) == 1


def test_ac03_old_receipt_cannot_overtake_original_card_replacement(im_app: App) -> None:
    platform = CardPlatform(Settings.example("feishu"))
    site, config_id, observer, sent = setup_card(im_app, platform)
    original = observer.card
    platform.receipt_started, platform.release_receipt = Event(), Event()
    latest = Notification(
        "im-card-new", site, original.proposal_id, 2, original.assignee_id, "created"
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            _post_click,
            im_app,
            config_id,
            platform,
            sent,
            "approve",
            value=sent.feishu_value("approve"),
        )
        try:
            assert platform.receipt_started.wait(5)
            observer.card = original.model_copy(update={"version": 2, "fact_version": "fact-2"})
            with pytest.raises(PlatformError):
                im_app.app.state.im.notify(latest)
        finally:
            platform.release_receipt.set()
        assert_status(pending.result(timeout=8)[0], 200)
    platform.receipt_started = None
    im_app.app.state.im.notify(latest)
    assert len(platform.sent) == 1 and len(platform.updates) == 2
    assert SentCard(sent.message, platform.updates[-1][1]).feishu_value(
        "approve"
    ) != sent.feishu_value("approve")


def test_ac03_known_revoked_callback_adds_one_denial_audit(im_app: App) -> None:
    platform = CardPlatform(Settings.example("feishu"))
    site, config_id, observer, sent = setup_card(im_app, platform)
    row = im_app.client.get(f"{IM}/employees?provider=feishu", headers=im_app.auth(site)).json()[
        "items"
    ]
    employee = next(entry for entry in row if entry["external_id"] == platform.active.external_id)
    assert_status(
        im_app.client.post(f"{IM}/employees/{employee['id']}/disable", headers=im_app.auth(site)),
        200,
    )
    result, proof = _post_click(
        im_app, config_id, platform, sent, "approve", value=sent.feishu_value("approve")
    )
    assert_status(result, 403)
    assert_status(
        im_app.client.post(
            f"{IM}/callbacks/feishu/{config_id}",
            content=proof.body,
            headers=proof.headers,
            params=proof.query,
        ),
        403,
    )
    records = im_app.client.get(
        AUDIT_LOGS, headers=im_app.auth(site), params={"action": "harness.decision.denied"}
    ).json()
    (record,) = records
    assert record["resource_id"] == observer.card.proposal_id
    assert observer.commands == [] and platform.updates == []


def test_ac03_sync_loses_authority_during_directory_request_and_leaves_terminal_history(
    im_app: App,
) -> None:
    site = workspace(im_app, "im-sync-revocation")
    platform = CardPlatform(Settings.example("feishu"))
    configure(im_app, site, platform)
    admin = im_app.app.state.session_tokens.session(im_app.token)

    def revoke() -> None:
        with im_app.sessions.begin() as db:
            db.add(WebSessionRevocation(identifier=admin.identifier, expires_at=admin.expires_at))

    platform.revoke_session = revoke
    denied = im_app.client.post(f"{IM}/providers/feishu/sync", headers=im_app.auth(site))
    assert_status(denied, 401, 403)
    with im_app.sessions() as db:
        from sqlalchemy import select

        from app.modules.im.models import ImHistory

        assert db.scalar(select(ImHistory.status).where(ImHistory.kind == "sync")) == "cancelled"


def test_ac03_dingtalk_wrong_tenant_cannot_synchronize(im_app: App) -> None:
    site = workspace(im_app, "im-foreign-tenant")
    platform = CardPlatform(Settings.example("dingtalk"))
    configure(im_app, site, platform)
    platform.org_matches = False
    assert_status(
        im_app.client.post(f"{IM}/providers/dingtalk/sync", headers=im_app.auth(site)), 502
    )
    assert (
        im_app.client.get(f"{IM}/employees?provider=dingtalk", headers=im_app.auth(site)).json()[
            "items"
        ]
        == []
    )


@pytest.mark.parametrize("missing", [True, False])
def test_ac03_dingtalk_oauth_rejects_missing_or_mismatched_selected_org(
    im_app: App, missing: bool
) -> None:
    platform = CardPlatform(Settings.example("dingtalk"))
    site, _, _, _ = setup_card(im_app, platform)
    start = im_app.client.get(f"{IM}/oauth/dingtalk/start", params={"workspace_id": site})
    assert_status(start, 200)
    params = parse_qs(urlsplit(start.json()["authorization_url"]).query)
    assert params["scope"] == ["openid corpid"] and params["corpId"] == [platform.config.tenant]
    platform.omit_oauth_org = missing
    before = len(platform.calls)
    assert_status(
        oauth_callback(
            im_app,
            "dingtalk",
            params["state"][0],
            platform.code(platform.active, cross_tenant=not missing),
        ),
        403,
    )
    assert platform.calls[before:] == [("POST", "/v1.0/oauth2/userAccessToken")]


def test_ac03_second_active_card_can_reauthorize_in_same_browser(im_app: App) -> None:
    platform = CardPlatform(Settings.example("wecom"))
    site, _, observer, first = setup_card(im_app, platform)
    first_path = _form_path(first)
    _form_login(im_app, first_path, platform)
    card = observer.card.model_copy(update={"proposal_id": 2, "object_id": "TEST-AR-102"})
    observer.card = card
    im_app.app.state.im.notify(
        Notification("im-second-active", site, card.proposal_id, 1, card.assignee_id, "created")
    )
    _, second = platform.sent
    path = _form_path(second)
    assert_status(im_app.client.get(first_path), 200)
    assert_status(im_app.client.get(path), 401)
    _form_login(im_app, path, platform)
    assert im_app.client.get(path).json()["needs_form_code"] is False


def test_ac03_known_distinct_click_after_committed_receipt_is_audited(im_app: App) -> None:
    platform = CardPlatform(Settings.example("feishu"))
    site, config_id, observer, sent = setup_card(im_app, platform)
    first, _ = _post_click(
        im_app, config_id, platform, sent, "approve", value=sent.feishu_value("approve")
    )
    assert_status(first, 200)
    second, proof = _post_click(
        im_app, config_id, platform, sent, "approve", value=sent.feishu_value("approve")
    )
    assert_status(second, 409)
    assert_status(
        im_app.client.post(
            f"{IM}/callbacks/feishu/{config_id}",
            content=proof.body,
            headers=proof.headers,
            params=proof.query,
        ),
        409,
    )
    history = im_app.client.get(
        AUDIT_LOGS, headers=im_app.auth(site), params={"action": "harness.decision.denied"}
    )
    (denial,) = history.json()
    assert denial["resource_id"] == observer.card.proposal_id
    assert len(observer.commands) == 1 and len(platform.updates) == 1


def test_ac03_wecom_reopens_latest_pending_replacement_from_original_card(im_app: App) -> None:
    config = replace(Settings.example("wecom"), key=b64encode(token_bytes(32)).decode().rstrip("="))
    platform = CardPlatform(config)
    site, config_id, observer, original = setup_card(im_app, platform)
    card = observer.card
    for version in (2, 3, 4):
        observer.card = card.model_copy(
            update={"version": version, "fact_version": f"fact-{version}"}
        )
        im_app.app.state.im.notify(
            Notification(
                f"im-v{version}", site, card.proposal_id, version, card.assignee_id, "created"
            )
        )
    im_app.app.state.im.notify(
        Notification("im-v4-retry", site, card.proposal_id, 4, card.assignee_id, "created")
    )
    parked = im_app.client.get(
        f"{IM}/history?kind=delivery&status=awaiting_code", headers=im_app.auth(site)
    ).json()["items"]
    assert len(parked) == 2
    ((_, v2_body),) = platform.updates
    v2 = SentCard(original.message, v2_body)
    foreign = click(config, platform.pending.external_id, v2.message, _wecom_form_button(v2))
    assert_status(
        im_app.client.post(
            f"{IM}/callbacks/wecom/{config_id}",
            content=foreign.body,
            headers=foreign.headers,
            params=foreign.query,
        ),
        403,
    )
    assert len(platform.updates) == 1
    platform.token_offline = True
    opened, proof = _post_click(im_app, config_id, platform, v2, _wecom_form_button(v2))
    assert_status(opened, 502)
    assert len(platform.updates) == 1
    platform.token_offline = False
    assert_status(
        im_app.client.post(
            f"{IM}/callbacks/wecom/{config_id}",
            content=proof.body,
            headers=proof.headers,
            params=proof.query,
        ),
        200,
    )
    assert len(platform.sent) == 1 and len(platform.updates) == 2 and observer.commands == []
    _, v4_body = platform.updates[-1]
    assert v4_body["response_code"] == proof.response_code
    v4 = SentCard(original.message, v4_body)
    assert v4.wecom_approval_key() != v2.wecom_approval_key()
    skipped_event = min(parked, key=lambda item: item["id"])
    detail = im_app.client.get(f"{IM}/history/{skipped_event['id']}", headers=im_app.auth(site))
    assert detail.json()["status"] == "awaiting_code"
    assert detail.json()["delivery_status"] == "skipped"
    skipped_id = skipped_event["detail"]["card_id"]
    retry = im_app.client.post(f"{IM}/deliveries/{skipped_id}/retry", headers=im_app.auth(site))
    assert_status(retry, 200)
    assert retry.json()["delivery_status"] == "skipped" and len(platform.updates) == 2
    stale, _ = _post_click(im_app, config_id, platform, v2, v2.wecom_approval_key())
    assert_status(stale, 403)
    path = _form_path(v4)
    _form_login(im_app, path, platform)
    opened, proof = _post_click(im_app, config_id, platform, v4, _wecom_form_button(v4))
    assert_status(opened, 200)
    result = im_app.client.post(
        path,
        json={"action": "reject", "reason": "重核实际回款"},
        headers={"Origin": "https://testserver"},
    )
    assert_status(result, 200)
    assert result.json()["refresh_status"] == "refreshed"
    assert platform.updates[-1][1]["response_code"] == proof.response_code
    (decision,) = observer.commands
    assert decision.version == 4 and decision.fact_version == "fact-4"


@pytest.mark.parametrize(("initial_version", "final_action"), [(1, "approve"), (2, "exception")])
def test_ac03_wecom_reopened_proposal_refreshes_explicit_receipt_button(
    im_app: App, initial_version: int, final_action: str
) -> None:
    config = replace(Settings.example("wecom"), key=b64encode(token_bytes(32)).decode().rstrip("="))
    platform = CardPlatform(config)
    site, config_id, observer, original = setup_card(im_app, platform)
    proposal = observer.card

    def notify(version: int) -> None:
        observer.card = proposal.model_copy(
            update={"version": version, "fact_version": f"fact-{version}"}
        )
        im_app.app.state.im.notify(
            Notification(
                f"reopened-{version}",
                site,
                proposal.proposal_id,
                version,
                proposal.assignee_id,
                "created",
            )
        )

    current = original
    if initial_version == 2:
        notify(2)
        current = SentCard(original.message, platform.updates[-1][1])
        unlocked, _ = _post_click(im_app, config_id, platform, current, _wecom_form_button(current))
        assert_status(unlocked, 200)

    form_path = _form_path(current)
    _form_login(im_app, form_path, platform)
    rejected = {"action": "reject", "reason": "重新确认客户实际付款日"}
    origin = {"Origin": "https://testserver"}
    first = im_app.client.post(form_path, json=rejected, headers=origin)
    assert_status(first, 200)
    assert first.json()["refresh_status"] == "refreshed"
    old_receipt = platform.updates[-1][1]["template_card"]
    assert old_receipt["card_type"] == "button_interaction" and old_receipt["main_title"]["title"]
    (button,) = old_receipt["button_list"]
    assert button["text"] == "刷新最新待办" and button.get("type", 0) == 0
    same_message = SentCard(original.message, platform.updates[-1][1])
    before = len(platform.updates)
    observer.card = proposal.model_copy(
        update={"version": initial_version + 1, "status": "rejected", "actions": []}
    )
    assert_status(_post_click(im_app, config_id, platform, same_message, button["key"])[0], 409)
    assert_status(im_app.client.post(form_path, json=rejected, headers=origin), 200)
    assert len(observer.commands) == 1 and len(platform.updates) == before

    newest = initial_version + 2
    notify(newest)
    waiting = im_app.client.get(
        f"{IM}/history?kind=delivery&status=awaiting_code", headers=im_app.auth(site)
    ).json()["items"]
    (record,) = waiting
    assert "刷新最新待办" in record["detail"]["reason"] and len(platform.updates) == before
    observer.readable = False
    assert_status(_post_click(im_app, config_id, platform, same_message, button["key"])[0], 404)
    observer.readable = True
    result, proof = _post_click(im_app, config_id, platform, same_message, button["key"])
    assert_status(result, 200)
    assert len(platform.updates) == before + 1 and len(observer.commands) == len(platform.sent) == 1
    update = platform.updates[-1][1]
    assert (
        update["response_code"] == proof.response_code
        and update["template_card"]["task_id"] == original.message
    )
    replay = im_app.client.post(
        f"{IM}/callbacks/wecom/{config_id}",
        content=proof.body,
        headers=proof.headers,
        params=proof.query,
    )
    assert_status(replay, 403)
    assert_status(
        _post_click(im_app, config_id, platform, current, current.wecom_approval_key())[0], 403
    )
    assert_status(im_app.client.post(form_path, json=rejected, headers=origin), 403)
    assert len(platform.updates) == before + 1 and len(observer.commands) == 1

    reopened = SentCard(original.message, update)
    if final_action == "approve":
        result, _ = _post_click(
            im_app, config_id, platform, reopened, reopened.wecom_approval_key()
        )
    else:
        unlocked, form_proof = _post_click(
            im_app, config_id, platform, reopened, _wecom_form_button(reopened)
        )
        assert_status(unlocked, 200)
        path = _form_path(reopened)
        _form_login(im_app, path, platform)
        expiry = (date.today() + timedelta(days=17)).isoformat()
        result = im_app.client.post(
            path,
            json={"action": "exception", "reason": "按客户新承诺分批核对", "expires_on": expiry},
            headers=origin,
        )
        assert platform.updates[-1][1]["response_code"] == form_proof.response_code
        assert observer.commands[-1].expires_on == date.fromisoformat(expiry)
    assert_status(result, 200)
    assert (
        len(observer.commands) == 2
        and len(platform.updates) == before + 2
        and len(platform.sent) == 1
    )
    assert observer.commands[-1].action == final_action and observer.commands[-1].version == newest


def test_ac03_wecom_first_card_without_code_offers_accessible_detail(im_app: App) -> None:
    platform = CardPlatform(Settings.example("wecom"))
    platform.omit_send_code = True
    _, _, _, card = setup_card(im_app, platform)
    path = _form_path(card)
    _form_login(im_app, path, platform)
    view = im_app.client.get(path).json()
    assert view["needs_form_code"] is True and view["can_request_form_code"] is False
    detail = card.body["template_card"]["card_action"]["url"]
    assert view["detail_path"] == urlsplit(detail).path


@pytest.mark.parametrize("kind", ["dingtalk", "wecom"])
@pytest.mark.parametrize("revoked", [False, True])
def test_ac03_proven_form_conflict_or_revocation_is_audited_once(
    im_app: App, kind: Provider, revoked: bool
) -> None:
    config = Settings.example(kind)
    if kind == "wecom":
        config = replace(config, key=b64encode(token_bytes(32)).decode().rstrip("="))
    platform = CardPlatform(config)
    site, config_id, observer, sent = setup_card(im_app, platform)
    if kind == "wecom":
        path = _form_path(sent)
        action, value = sent.wecom_approval_key(), None
    else:
        href = sent.body["cardData"]["cardParamMap"]["formUrl"]
        path = API + urlsplit(parse_qs(urlsplit(href).query)["url"][0]).path
        action, value = "approve-button", None
    _form_login(im_app, path, platform)
    if revoked:
        entries = im_app.client.get(
            f"{IM}/employees?provider={kind}", headers=im_app.auth(site)
        ).json()["items"]
        employee = next(
            entry for entry in entries if entry["external_id"] == platform.active.external_id
        )
        assert_status(
            im_app.client.post(
                f"{IM}/employees/{employee['id']}/disable", headers=im_app.auth(site)
            ),
            200,
        )
    else:
        first, _ = _post_click(im_app, config_id, platform, sent, action, value=value)
        assert_status(first, 200)
    form = {"action": "reject", "reason": "本单的另一项处置"}
    assert_status(
        im_app.client.post(path, json=form, headers={"Origin": "https://other.invalid"}), 403
    )
    assert _denial_records(im_app, site) == []
    for _ in range(2):
        result = im_app.client.post(path, json=form, headers={"Origin": "https://testserver"})
        assert_status(result, 403 if revoked else 409)
    (record,) = _denial_records(im_app, site)
    assert record["resource_id"] == observer.card.proposal_id
    assert len(observer.commands) == (0 if revoked else 1)


def test_ac03_same_callback_denial_is_deduplicated_across_transaction_boundaries(
    im_app: App,
) -> None:
    platform = CardPlatform(Settings.example("feishu"))
    site, config_id, observer, sent = setup_card(im_app, platform)
    observer.fail_after_binding = True
    rejected, proof = _post_click(
        im_app, config_id, platform, sent, "approve", value=sent.feishu_value("approve")
    )
    assert_status(rejected, 409)
    assert len(_denial_records(im_app, site)) == 1
    observer.fail_after_binding = False
    winner, _ = _post_click(
        im_app, config_id, platform, sent, "approve", value=sent.feishu_value("approve")
    )
    assert_status(winner, 200)
    assert_status(
        im_app.client.post(
            f"{IM}/callbacks/feishu/{config_id}",
            content=proof.body,
            headers=proof.headers,
            params=proof.query,
        ),
        409,
    )
    assert len(_denial_records(im_app, site)) == 1
    assert len(observer.commands) == len(platform.updates) == 1


@pytest.mark.parametrize("kind", ["feishu", "dingtalk", "wecom"])
@pytest.mark.parametrize("operation", ["receipt", "replace"])
def test_ac03_card_token_failure_is_safe_to_retry(
    im_app: App, kind: Provider, operation: str
) -> None:
    config = Settings.example(kind)
    if kind == "wecom":
        config = replace(config, key=b64encode(token_bytes(32)).decode().rstrip("="))
    platform = CardPlatform(config)
    site, config_id, observer, sent = setup_card(im_app, platform)
    card = observer.card
    notice = Notification("im-token-v2", site, card.proposal_id, 2, card.assignee_id, "created")
    platform.token_offline = True
    if operation == "receipt":
        if kind == "feishu":
            action, value = "approve", sent.feishu_value("approve")
        elif kind == "dingtalk":
            action, value = "approve-button", None
        else:
            action, value = sent.wecom_approval_key(), None
        result, proof = _post_click(im_app, config_id, platform, sent, action, value=value)
        assert_status(result, 200)
        rows = im_app.client.get(
            f"{IM}/history?kind=receipt&status=failed", headers=im_app.auth(site)
        ).json()["items"]
        (failed,) = rows
        assert platform.updates == []
        platform.token_offline = False
        receipt_id = failed["detail"]["receipt_id"]
        retry = im_app.client.post(f"{IM}/receipts/{receipt_id}/refresh", headers=im_app.auth(site))
        assert retry.json()["refresh_status"] == "refreshed"
        if kind == "wecom":
            assert platform.updates[-1][1]["response_code"] == proof.response_code
    else:
        observer.card = card.model_copy(update={"version": 2, "fact_version": "fact-2"})
        with pytest.raises(PlatformError):
            im_app.app.state.im.notify(notice)
        assert platform.updates == []
        platform.token_offline = False
    observer.card = card.model_copy(update={"version": 2, "fact_version": "fact-2"})
    im_app.app.state.im.notify(notice)
    assert len(platform.sent) == 1 and len(platform.updates) == (2 if operation == "receipt" else 1)


@pytest.mark.parametrize("kind", ["feishu", "dingtalk", "wecom"])
def test_ac03_uncertain_update_keeps_original_card_protected(im_app: App, kind: Provider) -> None:
    platform = CardPlatform(Settings.example(kind))
    site, _, observer, _ = setup_card(im_app, platform)
    card = observer.card
    observer.card = card.model_copy(update={"version": 2, "fact_version": "fact-2"})
    notice = Notification("im-uncertain-v2", site, card.proposal_id, 2, card.assignee_id, "created")
    platform.update_error = True
    with pytest.raises(PlatformError):
        im_app.app.state.im.notify(notice)
    platform.update_error = False
    im_app.app.state.im.notify(notice)
    assert len(platform.sent) == len(platform.updates) == 1
    history = im_app.client.get(
        f"{IM}/history?kind=delivery&status=review_required", headers=im_app.auth(site)
    ).json()["items"]
    (pending,) = history
    assert pending["detail"]["replaces_id"] is not None


def test_ac03_confirmed_newer_delivery_retires_failed_older_attempt(im_app: App) -> None:
    platform = CardPlatform(Settings.example("feishu"))
    site, _, observer, _ = setup_card(im_app, platform)
    card = observer.card
    observer.card = card.model_copy(update={"version": 2, "fact_version": "fact-2"})
    platform.token_offline = True
    with pytest.raises(PlatformError):
        im_app.app.state.im.notify(
            Notification("im-old-failed", site, card.proposal_id, 2, card.assignee_id, "created")
        )
    platform.token_offline = False
    observer.card = card.model_copy(update={"version": 3, "fact_version": "fact-3"})
    im_app.app.state.im.notify(
        Notification("im-new-visible", site, card.proposal_id, 3, card.assignee_id, "created")
    )
    records = im_app.client.get(
        f"{IM}/history?kind=delivery&status=failed", headers=im_app.auth(site)
    ).json()["items"]
    (older,) = records
    retry = im_app.client.post(
        f"{IM}/deliveries/{older['detail']['card_id']}/retry", headers=im_app.auth(site)
    )
    assert_status(retry, 200)
    assert retry.json()["delivery_status"] == "skipped"
    assert len(platform.updates) == len(platform.sent) == 1
