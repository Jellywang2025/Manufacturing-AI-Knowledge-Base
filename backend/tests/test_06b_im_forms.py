"""AC-03 IM 切片契约。S2 替身仅用于观察统一处置，真状态机由独立验收覆盖。"""

import json
from base64 import b64encode
from dataclasses import replace
from datetime import date, timedelta
from secrets import token_bytes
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
from tests.im_security_06b.platforms import Platform, SentCard, Settings, click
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
    EMPLOYEE_PASSWORD,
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

    def get(self, db: Session, actor: PermissionContext, proposal_id: int) -> ProposalCard:
        assert actor.user_id == self.card.assignee_id and proposal_id == self.card.proposal_id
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
        if self.commands:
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

    def respond(self, request: httpx.Request) -> httpx.Response:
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
        if request.url.path == "/cgi-bin/message/send":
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
