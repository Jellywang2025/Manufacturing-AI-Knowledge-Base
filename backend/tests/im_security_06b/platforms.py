"""三家 IM 的测试侧协议发件人和外部 HTTP 终端。"""

import base64
import hashlib
import hmac
import json
import struct
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from secrets import token_bytes, token_urlsafe
from typing import Literal
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tests.test_system_contract import JsonObject

type Provider = Literal["feishu", "dingtalk", "wecom"]
PROVIDERS: tuple[Provider, ...] = ("feishu", "dingtalk", "wecom")
DINGTALK_TEMPLATE = "6b000000-0000-4000-8000-000000000057.schema"


@dataclass(frozen=True, repr=False)
class Settings:
    provider: Provider
    tenant: str
    app: str
    secret: str = field(default_factory=lambda: token_urlsafe(32))
    token: str = field(default_factory=lambda: token_urlsafe(32))
    key: str = ""

    @classmethod
    def example(cls, provider: Provider, site: str = "a") -> "Settings":
        suffix = "9345872103456b2" + site
        match provider:
            case "feishu":
                return cls(provider, suffix, f"cli_{suffix}", key=token_urlsafe(32))
            case "dingtalk":
                return cls(provider, f"ding{suffix}", f"dingapp{suffix}")
            case "wecom":
                encoding_key = base64.b64encode(token_bytes(32)).decode("ascii").rstrip("=")
                return cls(provider, f"ww{suffix}", "1000002", key=encoding_key)

    def payload(self) -> JsonObject:
        payload = {
            "tenant_id": self.tenant,
            "app_id": self.app,
            "app_secret": self.secret,
            "callback_token": self.token,
            "encoding_key": self.key or None,
            "redirect_uri": f"https://testserver/im/oauth/{self.provider}/callback",
        }
        if self.provider == "dingtalk":
            payload["card_template_id"] = DINGTALK_TEMPLATE
        return payload


@dataclass(frozen=True, repr=False)
class Click:
    body: bytes
    headers: dict[str, str]
    query: dict[str, str] = field(default_factory=dict)
    response_code: str = ""


def _aes_cbc(key: bytes, iv: bytes, data: bytes, block_bits: int) -> bytes:
    padder = padding.PKCS7(block_bits).padder()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(padder.update(data) + padder.finalize()) + encryptor.finalize()


def _xml(root: str, fields: dict[str, str]) -> bytes:
    element = Element(root)
    for key, value in fields.items():
        SubElement(element, key).text = value
    return tostring(element, encoding="utf-8")


def click(
    config: Settings,
    member: str,
    message: str,
    action: str,
    *,
    signed: bool = True,
    tenant: str | None = None,
    value: JsonObject | None = None,
    event: str | None = None,
    form: JsonObject | None = None,
    timestamp: int | None = None,
) -> Click:
    """在应用外独立构造可验的原始请求。错签只破坏传输证明。"""
    millis = time.time_ns() // 1_000_000 if timestamp is None else timestamp * 1000
    moment = millis // 1000
    stamp, nonce = str(moment), token_urlsafe(10)
    tenant = tenant or config.tenant
    match config.provider:
        case "feishu":
            payload = json.dumps(
                {
                    "schema": "2.0",
                    "header": {
                        "event_type": "card.action.trigger",
                        "event_id": event or token_urlsafe(16),
                        "token": config.token,
                        "tenant_key": tenant,
                        "app_id": config.app,
                        "create_time": str(moment * 1000),
                    },
                    "event": {
                        "operator": {"open_id": member, "tenant_key": tenant},
                        "context": {"open_message_id": message, "open_chat_id": "oc_contract"},
                        "action": {
                            "tag": "button",
                            "value": {**(value or {}), "action": action},
                            "form_value": form or {},
                        },
                        "token": token_urlsafe(20),
                    },
                }
            ).encode()
            iv = token_bytes(16)
            key = hashlib.sha256(config.key.encode()).digest()
            envelope = base64.b64encode(iv + _aes_cbc(key, iv, payload, 128)).decode()
            body = json.dumps({"encrypt": envelope}).encode()
            signature = hashlib.sha256((stamp + nonce + config.key).encode() + body).hexdigest()
            return Click(
                body,
                {
                    "Content-Type": "application/json",
                    "X-Lark-Request-Timestamp": stamp,
                    "X-Lark-Request-Nonce": nonce,
                    "X-Lark-Signature": signature if signed else "0" * 64,
                },
            )
        case "dingtalk":
            stamp = str(millis)
            signature = base64.b64encode(
                hmac.digest(config.token.encode(), stamp.encode(), "sha256")
            )
            contents = json.dumps(
                {
                    "corpId": tenant,
                    "userId": member,
                    "outTrackId": message,
                    "cardPrivateData": {"actionIds": [action], "params": value or {}},
                }
            )
            return Click(
                json.dumps({"type": "actionCallback", "content": contents}).encode(),
                {
                    "Content-Type": "application/json",
                    "x-ddpaas-signature-timestamp": stamp,
                    "x-ddpaas-signature": signature.decode()
                    if signed
                    else base64.b64encode(bytes(32)).decode(),
                },
            )
        case "wecom":
            response_code = token_urlsafe(20)
            payload = _xml(
                "xml",
                {
                    "ToUserName": tenant,
                    "FromUserName": member,
                    "CreateTime": stamp,
                    "MsgType": "event",
                    "Event": "template_card_event",
                    "EventKey": action,
                    "TaskId": message,
                    "AgentID": config.app,
                    "ResponseCode": response_code,
                },
            )
            key = base64.b64decode(config.key + "=")
            framed = token_bytes(16) + struct.pack("!I", len(payload)) + payload + tenant.encode()
            encrypted = base64.b64encode(_aes_cbc(key, key[:16], framed, 256)).decode()
            signature = hashlib.sha1(
                "".join(sorted((config.token, stamp, nonce, encrypted))).encode()
            )
            return Click(
                _xml("xml", {"Encrypt": encrypted, "ToUserName": tenant}),
                {
                    "Content-Type": "application/xml",
                },
                {
                    "timestamp": stamp,
                    "nonce": nonce,
                    "msg_signature": signature.hexdigest() if signed else "0" * 40,
                },
                response_code,
            )


@dataclass(frozen=True)
class Member:
    external_id: str
    retired: bool = False


@dataclass(frozen=True)
class SentCard:
    message: str
    body: JsonObject

    def feishu_value(self, action: str) -> JsonObject:
        def values(node: object) -> Iterator[JsonObject]:
            if isinstance(node, dict):
                value = node.get("value")
                if isinstance(value, dict) and value.get("action") == action:
                    yield value
                for child in node.values():
                    yield from values(child)
            elif isinstance(node, list):
                for child in node:
                    yield from values(child)

        content = self.body["content"]
        found = list(values(json.loads(content) if isinstance(content, str) else content))
        assert found, f"飞书原卡未提供 {action} 动作"
        return found[0]

    def wecom_approval_key(self) -> str:
        buttons = self.body["template_card"]["button_list"]
        (key,) = (
            button["key"]
            for button in buttons
            if "批准" in button["text"] or button["key"] == "approve"
        )
        return key


class Platform:
    def __init__(self, config: Settings):
        self.config = config
        prefix = {"feishu": "ou_", "dingtalk": "ding_", "wecom": "ww_"}[config.provider]
        self.active = Member(prefix + "contract_member")
        self.pending = Member(prefix + "contract_pending")
        self.disabled = Member(prefix + "contract_disabled")
        self.retired = Member(prefix + "contract_retired", retired=True)
        self.members = [self.active, self.pending, self.disabled, self.retired]
        self.codes: dict[str, tuple[Member, bool]] = {}
        self.calls: list[tuple[str, str]] = []
        self.sent: list[SentCard] = []
        self.updates: list[tuple[str, JsonObject]] = []
        self.offline = False
        self.update_error = False
        self.transport = httpx.MockTransport(self.respond)

    def code(self, member: Member, cross_tenant: bool = False) -> str:
        code = token_urlsafe(16)
        self.codes[code] = member, cross_tenant
        return code

    def _identity(self, token: str) -> tuple[Member, bool]:
        assert token in self.codes, "外部 OAuth 用户令牌或授权码未由测试平台签发"
        return self.codes[token]

    def _tenant(self, foreign: bool) -> str:
        return "unrelated_contract_tenant" if foreign else self.config.tenant

    def _update(self, request: httpx.Request, body: JsonObject) -> httpx.Response:
        self.updates.append((request.url.path, body))
        if self.update_error:
            return httpx.Response(503, json={"code": 90001, "errcode": 90001})
        return httpx.Response(200, json={"code": 0, "errcode": 0, "success": True})

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https", "IM 外部请求须走 HTTPS"
        path, host = request.url.path, request.url.host
        method = request.method
        self.calls.append((method, path))
        if self.offline:
            raise httpx.ConnectError("合成平台断网", request=request)
        body = json.loads(request.content) if request.content else {}
        match self.config.provider:
            case "feishu":
                assert host == "open.feishu.cn", "飞书 API 请求域名超出白名单"
                response = self._feishu(request, method, path, body)
            case "dingtalk":
                assert host in {"api.dingtalk.com", "oapi.dingtalk.com"}, (
                    "钉钉 API 请求域名超出白名单"
                )
                response = self._dingtalk(request, method, path, body)
            case "wecom":
                assert host == "qyapi.weixin.qq.com", "企微 API 请求域名超出白名单"
                response = self._wecom(request, method, path, body)
        assert response is not None, f"未约定的外部请求 {method} {host}{path}"
        return response

    def _feishu(
        self, request: httpx.Request, method: str, path: str, body: JsonObject
    ) -> httpx.Response | None:
        if (method, path) == ("POST", "/open-apis/auth/v3/tenant_access_token/internal"):
            assert body["app_id"] == self.config.app
            assert body["app_secret"] == self.config.secret
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-contract", "expire": 7200}
            )
        if (method, path) == ("POST", "/open-apis/authen/v2/oauth/token"):
            code = body["code"]
            self._identity(code)
            return httpx.Response(200, json={"code": 0, "access_token": code, "expires_in": 7200})
        if (method, path) == ("GET", "/open-apis/authen/v1/user_info"):
            member, foreign = self._identity(request.headers["authorization"].split()[-1])
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "open_id": member.external_id,
                        "tenant_key": self._tenant(foreign),
                        "name": "合成员工",
                    },
                },
            )
        if method == "GET" and path in {
            "/open-apis/contact/v3/departments",
            "/open-apis/contact/v3/departments/0/children",
        }:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "has_more": False,
                        "items": [
                            {
                                "department_id": "contract-dept",
                                "open_department_id": "od_contract",
                                "name": "合成组织",
                                "parent_department_id": "0",
                            },
                        ],
                    },
                },
            )
        if (method, path) in {
            ("GET", "/open-apis/contact/v3/users/find_by_department"),
            ("GET", "/open-apis/contact/v3/users"),
        }:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "has_more": False,
                        "items": [
                            {
                                "open_id": member.external_id,
                                "name": "合成员工",
                                "department_ids": ["od_contract"],
                                "status": {
                                    "is_activated": not member.retired,
                                    "is_resigned": member.retired,
                                },
                            }
                            for member in self.members
                        ],
                    },
                },
            )
        if (method, path) == ("POST", "/open-apis/im/v1/messages"):
            message = "om_" + token_urlsafe(12)
            self.sent.append(SentCard(message, body))
            return httpx.Response(200, json={"code": 0, "data": {"message_id": message}})
        if method == "PATCH" and path.startswith("/open-apis/im/v1/messages/"):
            return self._update(request, body)
        if (method, path) == ("POST", "/open-apis/interactive/v1/card/update"):
            return self._update(request, body)
        return None

    def _dingtalk(
        self, request: httpx.Request, method: str, path: str, body: JsonObject
    ) -> httpx.Response | None:
        if (
            method == "POST"
            and request.url.host == "api.dingtalk.com"
            and path.startswith("/v1.0/oauth2/")
            and path.endswith("/token")
        ):
            if (
                body.get("client_id") != self.config.app
                or body.get("client_secret") != self.config.secret
            ):
                return httpx.Response(400, json={"code": "invalid.client"})
            if body.get("grant_type") != "client_credentials":
                return httpx.Response(400, json={"code": "unsupported.grant.type"})
            if path != f"/v1.0/oauth2/{self.config.tenant}/token":
                return httpx.Response(400, json={"code": "unauthorized.client"})
            return httpx.Response(
                200,
                json={"access_token": f"ding-contract-{self.config.tenant}", "expires_in": 7200},
            )
        if (method, path) == ("POST", "/v1.0/oauth2/accessToken"):
            assert body["appKey"] == self.config.app
            assert body["appSecret"] == self.config.secret
            return httpx.Response(200, json={"accessToken": "ding-contract", "expireIn": 7200})
        if (method, path) == ("GET", "/gettoken"):
            assert request.url.params["appkey"] == self.config.app
            assert request.url.params["appsecret"] == self.config.secret
            return httpx.Response(
                200, json={"errcode": 0, "access_token": "ding-contract", "expires_in": 7200}
            )
        if (method, path) == ("POST", "/v1.0/oauth2/userAccessToken"):
            code = body["code"]
            _, foreign = self._identity(code)
            corp_id = "ding00000000000000ff" if foreign else self.config.tenant
            return httpx.Response(
                200, json={"accessToken": code, "expireIn": 7200, "corpId": corp_id}
            )
        if (method, path) == ("GET", "/v1.0/contact/users/me"):
            code = request.headers["x-acs-dingtalk-access-token"]
            self._identity(code)
            return httpx.Response(200, json={"unionId": code, "nick": "合成员工"})
        if (method, path) == ("POST", "/topapi/user/getbyunionid"):
            member, foreign = self._identity(body["unionid"])
            return httpx.Response(
                200,
                json={"errcode": 60121}
                if foreign
                else {
                    "errcode": 0,
                    "result": {"userid": member.external_id},
                },
            )
        if (method, path) == ("POST", "/topapi/v2/department/listsub"):
            departments = (
                [{"dept_id": 7, "parent_id": 1, "name": "合成组织"}] if body["dept_id"] == 1 else []
            )
            return httpx.Response(200, json={"errcode": 0, "result": departments})
        if (method, path) == ("POST", "/topapi/v2/user/list"):
            return httpx.Response(
                200,
                json={
                    "errcode": 0,
                    "result": {
                        "has_more": False,
                        "list": [
                            {
                                "userid": member.external_id,
                                "name": "合成员工",
                                "dept_id_list": [7],
                                "active": not member.retired,
                            }
                            for member in self.members
                        ]
                        if body["dept_id"] == 7
                        else [],
                    },
                },
            )
        if method == "POST" and path in {
            "/v1.0/card/instances/createAndDeliver",
            "/v1.0/card/instances",
        }:
            assert body["cardTemplateId"] == DINGTALK_TEMPLATE
            self.sent.append(SentCard(body["outTrackId"], body))
            return httpx.Response(
                200, json={"success": True, "result": {"outTrackId": body["outTrackId"]}}
            )
        if (method, path) == ("POST", "/v1.0/card/instances/deliver"):
            assert any(card.message == body["outTrackId"] for card in self.sent)
            return httpx.Response(200, json={"success": True})
        if (method, path) == ("PUT", "/v1.0/card/instances"):
            return self._update(request, body)
        return None

    def _wecom(
        self, request: httpx.Request, method: str, path: str, body: JsonObject
    ) -> httpx.Response | None:
        if (method, path) == ("GET", "/cgi-bin/gettoken"):
            assert request.url.params["corpid"] == self.config.tenant
            assert request.url.params["corpsecret"] == self.config.secret
            return httpx.Response(
                200, json={"errcode": 0, "access_token": "ww-contract", "expires_in": 7200}
            )
        if (method, path) == ("GET", "/cgi-bin/auth/getuserinfo"):
            member, foreign = self._identity(request.url.params["code"])
            assert request.url.params["access_token"] == "ww-contract"
            return httpx.Response(
                200,
                json={
                    "errcode": 0,
                    **(
                        {"openid": member.external_id}
                        if foreign
                        else {"userid": member.external_id}
                    ),
                },
            )
        if (method, path) == ("GET", "/cgi-bin/department/list"):
            return httpx.Response(
                200,
                json={"errcode": 0, "department": [{"id": 7, "parentid": 1, "name": "合成组织"}]},
            )
        if method == "GET" and path in {"/cgi-bin/user/list", "/cgi-bin/user/simplelist"}:
            return httpx.Response(
                200,
                json={
                    "errcode": 0,
                    "userlist": [
                        {
                            "userid": member.external_id,
                            "name": "合成员工",
                            "department": [7],
                            "status": 4 if member.retired else 1,
                        }
                        for member in self.members
                    ],
                },
            )
        if (method, path) == ("POST", "/cgi-bin/message/send"):
            message = body["template_card"]["task_id"]
            self.sent.append(SentCard(message, body))
            return httpx.Response(200, json={"errcode": 0, "msgid": "wwmsg_" + token_urlsafe(12)})
        if (method, path) == ("POST", "/cgi-bin/message/update_template_card"):
            return self._update(request, body)
        return None
