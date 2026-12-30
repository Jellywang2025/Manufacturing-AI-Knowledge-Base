"""Tier 1 协作适配器的请求形状和外发前核权契约。"""

from asyncio import run
from json import loads

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.modules.external_actions.schemas import CredentialScope, operation_name
from app.modules.external_actions.transport import Outbound, Target, invoke

VENDOR_KEY = "62c8ba3c-c45b-41ab-848a-0fb82ecfca19"
OFFICE = {
    "wecom": ("3", "office-account", "wecom-user"),
    "dingtalk": ("ding-app", "ding-template", "ding-user"),
    "feishu_approval": ("cli_test", "ou_test", "approval-code"),
}
FIELD_MAP = {"order_no": "order", "amount": "amount"}
ACCOUNT_SCOPE = CredentialScope(account_id="fixture-account", idempotency_domain="fixture-notices")


@pytest.mark.parametrize(
    ("kind", "action", "business_path"),
    [
        ("wecom", "wecom_todo", "/cgi-bin/message/send"),
        ("wecom", "wecom_card", "/cgi-bin/message/send"),
        ("dingtalk", "dingtalk_todo", "/v1.0/todo/users/ding-union/tasks"),
        ("dingtalk", "dingtalk_card", "/v1.0/card/instances/createAndDeliver"),
        ("feishu_approval", "feishu_approval", "/open-apis/approval/v4/instances"),
        ("openapi", "openapi_notify", "/makb/notifications/sales"),
        ("webhook", "webhook_notify", "/makb/notifications/sales"),
        ("kingdee_notice", "kingdee_notice", "/makb/notifications/sales"),
    ],
)
def test_ac01_adapter_uses_only_verified_collaboration_operations(
    kind: str,
    action: str,
    business_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAKB_EXTERNAL_EVIDENCE_ORIGINS", "https://fixture.invalid")
    checked = 0
    sent = 0
    receipt_checks = 0
    may_write = True
    receipt_valid = True
    absent: bool | None = None
    with_scope = True

    def fence() -> None:
        nonlocal checked
        checked += 1

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal sent, receipt_checks
        path = request.url.path
        body = loads(request.content) if request.content else {}
        if path == "/makb/capabilities":
            assert request.url.host == "fixture.invalid"
            assert request.headers["Authorization"] == "Bearer synthetic-token"
            assert request.url.params["kind"] == kind
            assert request.url.params["operation"] in {
                operation_name(action),
                "dingtalk_card",
                "dingtalk_todo",
            }
            return httpx.Response(
                200,
                json={
                    "identity": dict(request.url.params),
                    "can_write": may_write,
                    "can_read_receipt": True,
                    "unique_external_key": True,
                    "collaboration_only": True,
                    "field_map": FIELD_MAP,
                    **({"credential_scope": ACCOUNT_SCOPE} if kind not in OFFICE and with_scope else {}),
                },
            )
        if path.endswith("/" + VENDOR_KEY) and request.method == "GET":
            receipt_checks += 1
            assert request.url.host == "fixture.invalid"
            return httpx.Response(
                200,
                json={
                    "identity": dict(request.url.params),
                    "external_no": VENDOR_KEY if receipt_valid else "wrong",
                    "status": "accepted" if absent is None else "absent",
                    "absence_final": absent,
                    **(
                        {"receipt_no": "fixture-receipt", "fields": {"order": "SO-01", "amount": 300}}
                        if absent is None else {}
                    ),
                },
            )
        if path.endswith("/tenant_access_token/internal"):
            assert body == {"app_id": "cli_test", "app_secret": "synthetic-secret"}
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "fixture-token"})
        if path == "/open-apis/approval/v4/approvals/approval-code":
            assert request.headers["Authorization"] == "Bearer fixture-token"
            return httpx.Response(200, json={"code": 0, "data": {"approval_code": "approval-code"}})
        if path == "/cgi-bin/gettoken":
            assert request.url.params["corpid"] == "office-account"
            return httpx.Response(200, json={"errcode": 0, "access_token": "fixture-token"})
        if path == "/cgi-bin/user/get":
            assert request.url.params["userid"] == "wecom-user"
            return httpx.Response(200, json={"errcode": 0, "userid": "wecom-user"})
        if path == "/v1.0/oauth2/accessToken":
            assert body["appKey"] == "ding-app"
            return httpx.Response(200, json={"accessToken": "fixture-token"})
        if path == "/topapi/v2/user/get":
            assert request.url.host == "oapi.dingtalk.com"
            assert body["userid"] == "ding-user"
            return httpx.Response(
                200, json={"errcode": 0, "result": {"userid": "ding-user", "unionid": "ding-union"}}
            )
        assert path == business_path and request.method == "POST"
        assert checked == 1
        sent += 1
        if kind == "wecom":
            assert request.url.params["access_token"] == "fixture-token"
            assert body["touser"] == "wecom-user" and body["agentid"] == 3
            assert body["taskcard"]["task_id"] == VENDOR_KEY
            return httpx.Response(200, json={"errcode": 0, "msgid": "fixture-receipt"})
        if kind == "dingtalk":
            assert request.headers["x-acs-dingtalk-access-token"] == "fixture-token"
            if action == "dingtalk_card":
                assert (
                    body["outTrackId"] == VENDOR_KEY and body["cardTemplateId"] == "ding-template"
                )
                return httpx.Response(200, json={"result": {"outTrackId": VENDOR_KEY}})
            assert body["sourceId"] == VENDOR_KEY and body["executorIds"] == ["ding-union"]
            return httpx.Response(200, json={"id": "fixture-receipt"})
        if kind == "feishu_approval":
            assert body["open_id"] == "ou_test" and body["uuid"] == VENDOR_KEY
            assert [item["value"] for item in loads(body["form"])] == ["SO-01", 300]
            return httpx.Response(
                200, json={"code": 0, "data": {"instance_code": "fixture-receipt"}}
            )
        assert request.headers["Idempotency-Key"] == VENDOR_KEY
        assert body["fields"] == {"order": "SO-01", "amount": 300}
        return httpx.Response(
            200,
            json={
                "external_no": VENDOR_KEY,
                "status": "accepted",
                "receipt_no": "fixture-receipt",
            },
        )

    if kind in OFFICE:
        app_id, account_id, target_id = OFFICE[kind]
        target = Target(
            kind,
            {
                "app_id": app_id,
                "account_id": account_id,
                "target_id": target_id,
                "evidence_url": "https://fixture.invalid",
                "field_map": dict(FIELD_MAP),
            },
            {"app_secret": "synthetic-secret", "evidence_token": "synthetic-token"},
        )
    else:
        target = Target(
            kind,
            {
                "base_url": "https://fixture.invalid",
                "target_id": "sales",
                "field_map": dict(FIELD_MAP),
            },
            {"token": "synthetic-token"},
            credential_scope=ACCOUNT_SCOPE,
        )
    app = FastAPI()
    app.state.external_transport = httpx.MockTransport(handle)
    outgoing = Outbound(action, VENDOR_KEY, {"order_no": "SO-01", "amount": 300})
    may_write = False
    assert run(invoke(app, target, "verify")).status != "succeeded"
    assert run(invoke(app, target, "send", outgoing, before_send=fence)).status != "succeeded"
    assert sent == checked == 0
    may_write = True
    if kind not in OFFICE:
        with_scope = False
        assert run(invoke(app, target, "verify")).status != "succeeded"
        assert run(invoke(app, target, "send", outgoing, before_send=fence)).status != "succeeded"
        assert checked == sent == 0
        with_scope = True
    assert run(invoke(app, target, "verify")).status == "succeeded"
    assert sent == 0
    receipt = run(invoke(app, target, "send", outgoing, before_send=fence))
    assert receipt.status == "succeeded" and sent == 1
    readback = run(invoke(app, target, "check", outgoing))
    assert readback.status == "succeeded" and readback.receipt == "fixture-receipt"
    receipt_valid = False
    assert run(invoke(app, target, "check", outgoing)).status != "succeeded"
    assert receipt_checks == 2 and sent == 1
    receipt_valid = True
    absent = False
    assert run(invoke(app, target, "check", outgoing)).status == "unknown"
    absent = True
    assert run(invoke(app, target, "check", outgoing)).status == "absent"
    receipt_valid = False
    assert run(invoke(app, target, "check", outgoing)).status == "unknown"
    assert sent == 1

    def withdrawn() -> None:
        raise HTTPException(403, "合成撤权")

    with pytest.raises(HTTPException, match="合成撤权"):
        run(invoke(app, target, "send", outgoing, before_send=withdrawn))
    assert sent == 1
