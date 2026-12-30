"""固定目标上的有限出站操作。这里只读取/写入第三方协议。"""

from asyncio import timeout, to_thread
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from json import dumps, loads
from os import getenv
from typing import Any

import httpx
from fastapi import FastAPI

from app.modules.external_actions.schemas import (
    TEMPLATES,
    BitableSettings,
    CredentialScope,
    KingdeeSettings,
    MappingSettings,
    NoticeSettings,
    OfficeSettings,
    VerifiedVendorSettings,
    gateway_url,
    operation_name,
    settings_for,
)
from app.spec07_ports import JsonObject

BUDGET = 9.0
FEISHU = "https://open.feishu.cn"
WECOM = "https://qyapi.weixin.qq.com"
DING = "https://api.dingtalk.com"
DING_ORG = "https://oapi.dingtalk.com"
DRAFT = "/Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.Draft.common.kdsvc"
QUERY = "/Kingdee.BOS.WebApi.ServicesStub.DynamicFormService.ExecuteBillQuery.common.kdsvc"


@dataclass(frozen=True)
class Target:
    kind: str
    settings: JsonObject
    credentials: dict[str, str] = field(repr=False)
    fingerprint: str | None = None
    credential_scope: CredentialScope | None = None


ABSENCE_TARGETS = frozenset({
    "wecom", "dingtalk", "feishu_approval", "openapi", "webhook", "kingdee_notice",
})


NOTICE_TARGETS = frozenset({"openapi", "webhook", "kingdee_notice"})


def can_check_bound_target(original: Target, chosen: Target) -> bool:
    """仅筛选同一查证端点。带新凭据实际查询前仍须由远端证明域一致。"""
    return (
        original.kind in ABSENCE_TARGETS
        and original.kind == chosen.kind
        and original.fingerprint == chosen.fingerprint
        and original.settings == chosen.settings
        and original.credential_scope == chosen.credential_scope
        and (
            original.credentials == chosen.credentials
            or (original.kind in NOTICE_TARGETS and original.credential_scope is not None)
        )
    )


@dataclass(frozen=True)
class Result:
    status: str
    receipt: str | None = None
    error: str | None = None
    modified_at: int | None = None
    fields: JsonObject | None = None
    credential_scope: CredentialScope | None = None


@dataclass(frozen=True)
class Outbound:
    action: str
    key: str
    values: JsonObject


class Unconfirmed(Exception):
    """目标未能给出足以确认业务结果的证据。"""


class Unavailable(Exception):
    """当前请求在建立连接前失败。"""


def json_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Unconfirmed()
    return value


def identifier(value: Any) -> str:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        key = str(value)
        if 0 < len(key) <= 160 and not any(ord(character) < 32 for character in key):
            return key
    raise Unconfirmed()


def api_result(payload: Any, code: str = "code") -> dict[str, Any]:
    value = json_object(payload)
    if type(value.get(code)) is not int or value[code] != 0:
        raise Unconfirmed()
    return value


def equal_value(observed: Any, expected: Any, *, numeric: bool) -> bool:
    if not numeric:
        return type(observed) is type(expected) and observed == expected
    if not isinstance(observed, (int, float, str)) or isinstance(observed, bool):
        return False
    try:
        return Decimal(str(observed)) == Decimal(str(expected))
    except InvalidOperation:
        return False


def matches(fields: dict[str, Any], form: MappingSettings, values: JsonObject) -> bool:
    return all(
        equal_value(fields.get(target), values[source], numeric=source == "amount")
        for source, target in form.field_map.items()
    )


def mapped(form: MappingSettings, values: JsonObject) -> JsonObject:
    return {target: values[key] for key, target in form.field_map.items()}


class Gateway:
    def __init__(self, client: httpx.AsyncClient, target: Target, *, injected: bool):
        self.client = client
        self.target = target
        self.form = settings_for(target.kind, target.settings)
        self.secret = target.credentials
        if isinstance(self.form, (KingdeeSettings, NoticeSettings)):
            self.base = gateway_url(self.form.base_url, allow_loopback=injected)
        else:
            self.base = ""
        self.evidence_base = (
            gateway_url(self.form.evidence_url, allow_loopback=injected)
            if isinstance(self.form, VerifiedVendorSettings) and self.form.evidence_url
            else self.base
            if isinstance(self.form, NoticeSettings)
            else ""
        )

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        try:
            async with self.client.stream(method, url, **kwargs) as response:
                response.raise_for_status()
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > 2_000_000:
                        raise Unconfirmed()
                return loads(chunks)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise Unavailable() from None
        except (httpx.HTTPError, ValueError):
            raise Unconfirmed() from None

    async def feishu_token(self, app_id: str) -> dict[str, str]:
        payload = api_result(
            await self.request(
                "POST",
                FEISHU + "/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": app_id, "app_secret": self.secret["app_secret"]},
            )
        )
        return {"Authorization": "Bearer " + identifier(payload.get("tenant_access_token"))}

    def bitable_url(self, form: BitableSettings) -> str:
        return f"{FEISHU}/open-apis/bitable/v1/apps/{form.base_id}/tables/{form.table_id}/records"

    async def bitable_search(
        self,
        form: BitableSettings,
        headers: dict[str, str],
        key: str | None = None,
    ) -> dict[str, Any]:
        query = (
            {}
            if key is None
            else {
                "filter": {
                    "conjunction": "and",
                    "conditions": [
                        {
                            "field_name": form.external_key_field,
                            "operator": "is",
                            "value": [key],
                        }
                    ],
                }
            }
        )
        return json_object(
            api_result(
                await self.request(
                    "POST",
                    self.bitable_url(form) + "/search",
                    headers=headers,
                    json=query,
                    params={"page_size": 2},
                )
            ).get("data")
        )

    def bitable_receipt(
        self,
        form: BitableSettings,
        row: Any,
        action: Outbound,
        *,
        original_write: bool = False,
    ) -> Result:
        record = json_object(row)
        fields = json_object(record.get("fields"))
        stamp = record.get("last_modified_time")
        origin = self.target.fingerprint
        if (
            not origin
            or fields.get(form.fingerprint_field) != origin
            or fields.get(form.external_key_field) != action.key
            or not matches(fields, form, action.values)
        ):
            raise Unconfirmed()
        receipt = identifier(record.get("record_id"))
        if not original_write:
            return Result("succeeded", receipt)
        # 仅平台原始创建回执可用作回声证据。当前行只能证明执行结果。
        if type(stamp) is not int or not 0 < stamp < 2**63:
            raise Unconfirmed()
        return Result(
            "succeeded",
            receipt,
            modified_at=stamp,
            fields={key: value for key, value in fields.items() if key != form.fingerprint_field},
        )

    def kingdee_auth(self, form: KingdeeSettings) -> dict[str, Any]:
        return {
            "auth": (self.secret["app_id"], self.secret["app_secret"]),
            "headers": {
                "X-MAKB-Account": form.account_id,
                "X-MAKB-Operator": self.secret["username"],
            },
        }

    async def kingdee_verify(self, form: KingdeeSettings) -> None:
        result = json_object(
            await self.request("GET", self.base + "/makb/capabilities", **self.kingdee_auth(form))
        )
        if (result.get("account_id"), result.get("form_id"), result.get("external_key_field")) != (
            form.account_id,
            form.form_id,
            form.external_key_field,
        ) or any(
            result.get(key) is not True
            for key in ("draft_only", "unique_external_key", "can_verify_unposted")
        ):
            raise Unconfirmed()

    async def kingdee_check(
        self, form: KingdeeSettings, action: Outbound, number: str | None = None
    ) -> Result:
        keys = [
            form.external_key_field,
            "FBillNo",
            *form.field_map.values(),
            "FDocumentStatus",
            "FPosted",
        ]
        response = await self.request(
            "POST",
            self.base + QUERY,
            **self.kingdee_auth(form),
            json={
                "data": {
                    "FormId": form.form_id,
                    "FieldKeys": ",".join(keys),
                    "FilterString": f"{form.external_key_field} = '{action.key}'",
                    "Limit": 2,
                }
            },
        )
        if response == [] and number is None:
            return Result("empty", error="目标尚未查到该外部单号")
        if not isinstance(response, list) or len(response) != 1:
            raise Unconfirmed()
        fields = response[0]
        if not isinstance(fields, list) or len(fields) != len(keys):
            raise Unconfirmed()
        row = dict(zip(keys, fields, strict=True))
        receipt = identifier(row.get("FBillNo"))
        if (
            row.get(form.external_key_field) != action.key
            or row.get("FDocumentStatus") != "Z"
            or row.get("FPosted") is not False
            or not matches(row, form, action.values)
            or (number is not None and receipt != number)
        ):
            raise Unconfirmed()
        return Result("succeeded", receipt)

    async def office_token(self, form: OfficeSettings) -> dict[str, str]:
        if self.target.kind == "feishu_approval":
            return await self.feishu_token(form.app_id)
        if self.target.kind == "wecom":
            result = api_result(
                await self.request(
                    "GET",
                    WECOM + "/cgi-bin/gettoken",
                    params={"corpid": form.account_id, "corpsecret": self.secret["app_secret"]},
                ),
                "errcode",
            )
            return {"token": identifier(result.get("access_token"))}
        result = json_object(
            await self.request(
                "POST",
                DING + "/v1.0/oauth2/accessToken",
                json={"appKey": form.app_id, "appSecret": self.secret["app_secret"]},
            )
        )
        return {"x-acs-dingtalk-access-token": identifier(result.get("accessToken"))}

    async def office_verify(self, form: OfficeSettings, headers: dict[str, str]) -> str:
        if self.target.kind == "feishu_approval":
            path = f"{FEISHU}/open-apis/approval/v4/approvals/{form.target_id}"
            api_result(await self.request("GET", path, headers=headers))
            return form.target_id
        elif self.target.kind == "wecom":
            member = api_result(
                await self.request(
                    "GET",
                    WECOM + "/cgi-bin/user/get",
                    params={
                        "access_token": headers["token"],
                        "userid": form.target_id,
                    },
                ),
                "errcode",
            )
            if member.get("userid") != form.target_id:
                raise Unconfirmed()
            return form.target_id
        else:
            result = api_result(
                await self.request(
                    "POST",
                    f"{DING_ORG}/topapi/v2/user/get",
                    params={"access_token": headers["x-acs-dingtalk-access-token"]},
                    json={"userid": form.target_id},
                ),
                "errcode",
            )
            member = json_object(result.get("result"))
            if member.get("userid") != form.target_id:
                raise Unconfirmed()
            return identifier(member.get("unionid"))

    async def office_send(
        self,
        form: OfficeSettings,
        action: Outbound,
        headers: dict[str, str],
        recipient: str,
    ) -> Result:
        title = f"销售订单 {action.values['order_no']} 待跟进"
        details = dumps(mapped(form, action.values), ensure_ascii=False)
        if action.action == "feishu_approval":
            fields = [
                {
                    "id": destination,
                    "type": "number" if source == "amount" else "input",
                    "value": action.values[source],
                }
                for source, destination in form.field_map.items()
            ]
            payload = api_result(
                await self.request(
                    "POST",
                    FEISHU + "/open-apis/approval/v4/instances",
                    headers=headers,
                    json={
                        "approval_code": form.target_id,
                        "open_id": form.account_id,
                        "uuid": action.key,
                        "form": dumps(fields, ensure_ascii=False),
                    },
                )
            )
            return Result(
                "succeeded", identifier(json_object(payload.get("data")).get("instance_code"))
            )
        if action.action in {"wecom_todo", "wecom_card"}:
            if not form.app_id.isdecimal() or int(form.app_id) <= 0:
                raise Unconfirmed()
            card = {
                "title": title,
                "description": details,
                "task_id": action.key,
                "btn": [{"key": "received", "name": "收到"}],
            }
            payload = api_result(
                await self.request(
                    "POST",
                    WECOM + "/cgi-bin/message/send",
                    params={"access_token": headers["token"]},
                    json={
                        "touser": form.target_id,
                        "agentid": int(form.app_id),
                        "msgtype": "taskcard",
                        "taskcard": card,
                        "enable_duplicate_check": 1,
                        "duplicate_check_interval": 14400,
                    },
                ),
                "errcode",
            )
            if any(payload.get(key) for key in ("invaliduser", "unlicenseduser")):
                raise Unconfirmed()
            return Result("succeeded", identifier(payload.get("msgid")))
        if action.action == "dingtalk_card":
            payload = json_object(
                await self.request(
                    "POST",
                    DING + "/v1.0/card/instances/createAndDeliver",
                    headers=headers,
                    json={
                        "cardTemplateId": form.account_id,
                        "outTrackId": action.key,
                        "userIdType": 1,
                        "openSpaceId": f"dtv1.card//IM_ROBOT.{form.target_id}",
                        "imRobotOpenSpaceModel": {"supportForward": False},
                        "imRobotOpenDeliverModel": {"robotCode": form.app_id},
                        "cardData": {"cardParamMap": {"title": title, "description": details}},
                    },
                )
            )
            result = json_object(payload.get("result"))
            if result.get("outTrackId") != action.key:
                raise Unconfirmed()
            return Result("succeeded", action.key)
        payload = json_object(
            await self.request(
                "POST",
                f"{DING}/v1.0/todo/users/{recipient}/tasks",
                headers=headers,
                json={
                    "sourceId": action.key,
                    "subject": title,
                    "description": details,
                    "executorIds": [recipient],
                },
            )
        )
        return Result("succeeded", identifier(payload.get("id")))

    def notice_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.secret["token"]}

    def notice_url(self, form: NoticeSettings) -> str:
        # 通用 OpenAPI 和 Webhook 通过固定协作网关，配置不能拼装任意方法或财务操作。
        return f"{self.base}/makb/notifications/{form.target_id}"

    def proof_identity(
        self, form: VerifiedVendorSettings | NoticeSettings, action: str
    ) -> JsonObject:
        details: JsonObject = {"kind": self.target.kind, "operation": operation_name(action)}
        if isinstance(form, BitableSettings):
            details.update(app_id=form.app_id, base_id=form.base_id, table_id=form.table_id)
        elif isinstance(form, OfficeSettings):
            details.update(app_id=form.app_id, account_id=form.account_id, target_id=form.target_id)
        elif isinstance(form, NoticeSettings):
            details.update(target_id=form.target_id)
        return details

    def proof_headers(self) -> dict[str, str]:
        token = (
            self.secret.get("evidence_token")
            if isinstance(self.form, VerifiedVendorSettings)
            else self.secret.get("token")
        )
        if not self.evidence_base or not token:
            raise Unconfirmed()
        if isinstance(self.form, (VerifiedVendorSettings, NoticeSettings)):
            trusted = {
                origin.strip() for origin in getenv("MAKB_EXTERNAL_EVIDENCE_ORIGINS", "").split(",")
            }
            if self.evidence_base not in trusted:
                raise Unconfirmed()
        return {"Authorization": "Bearer " + identifier(token)}

    async def proof(
        self,
        form: VerifiedVendorSettings | NoticeSettings,
        action: str,
        *,
        writing: bool,
    ) -> CredentialScope | None:
        identity = self.proof_identity(form, action)
        capability = json_object(
            await self.request(
                "GET",
                self.evidence_base + "/makb/capabilities",
                params=identity,
                headers=self.proof_headers(),
            )
        )
        needed = ["can_read_receipt"]
        if writing:
            needed += ["can_write", "unique_external_key", "collaboration_only"]
        if capability.get("identity") != identity or any(
            capability.get(key) is not True for key in needed
        ):
            raise Unconfirmed()
        if writing and capability.get("field_map") != form.field_map:
            raise Unconfirmed()
        if (
            writing
            and isinstance(form, BitableSettings)
            and (
                capability.get("external_key_field") != form.external_key_field
                or capability.get("fingerprint_field") != form.fingerprint_field
                or capability.get("immutable_write_snapshot") is not True
            )
        ):
            raise Unconfirmed()
        if not isinstance(form, NoticeSettings):
            return None
        values = json_object(capability.get("credential_scope"))
        account, domain = values.get("account_id"), values.get("idempotency_domain")
        if not isinstance(account, str) or not isinstance(domain, str):
            raise Unconfirmed()
        if not account.strip() or not domain.strip() or account != account.strip() or domain != domain.strip():
            raise Unconfirmed()
        scope = CredentialScope(account_id=identifier(account), idempotency_domain=identifier(domain))
        if self.target.credential_scope is not None and scope != self.target.credential_scope:
            raise Unconfirmed()
        return scope

    async def verified_receipt(
        self,
        form: OfficeSettings | NoticeSettings,
        action: Outbound,
        before_check: Callable[[], Awaitable[None]],
    ) -> Result:
        if isinstance(form, NoticeSettings) and self.target.credential_scope is None:
            raise Unconfirmed()
        await self.proof(form, action.action, writing=False)
        identity = self.proof_identity(form, action.action)
        endpoint = (
            self.notice_url(form)
            if isinstance(form, NoticeSettings)
            else self.evidence_base + "/makb/receipts"
        )
        await before_check()
        data = json_object(
            await self.request(
                "GET",
                endpoint + "/" + action.key,
                params=identity,
                headers=self.proof_headers(),
            )
        )
        if data.get("identity") != identity or data.get("external_no") != action.key:
            raise Unconfirmed()
        if (
            data.get("status") == "absent"
            and data.get("absence_final") is True
            and data.get("receipt_no") is None
        ):
            return Result("absent", error="目标已确认此键未产生业务效果")
        if data.get("status") == "accepted" and matches(
            json_object(data.get("fields")), form, action.values
        ):
            return Result("succeeded", identifier(data.get("receipt_no")))
        raise Unconfirmed()

    async def verify(self) -> CredentialScope | None:
        scope = None
        if isinstance(self.form, (VerifiedVendorSettings, NoticeSettings)):
            actions = TEMPLATES[self.target.kind].actions
            checked: set[str] = set()
            for action in actions:
                name = operation_name(action)
                if name not in checked:
                    scope = await self.proof(self.form, action, writing=True)
                    checked.add(name)
        if isinstance(self.form, BitableSettings):
            data = await self.bitable_search(self.form, await self.feishu_token(self.form.app_id))
            if not isinstance(data.get("items"), list) or not self.target.fingerprint:
                raise Unconfirmed()
        elif isinstance(self.form, KingdeeSettings):
            await self.kingdee_verify(self.form)
        elif isinstance(self.form, OfficeSettings):
            if self.target.kind == "wecom" and (
                not self.form.app_id.isdecimal() or int(self.form.app_id) <= 0
            ):
                raise Unconfirmed()
            await self.office_verify(self.form, await self.office_token(self.form))
        elif not isinstance(self.form, NoticeSettings):
            raise Unconfirmed()
        return scope

    async def send(self, action: Outbound, before_send: Callable[[Target], Awaitable[None]]) -> Result:
        form = self.form
        if action.action not in TEMPLATES[self.target.kind].actions:
            raise Unconfirmed()
        destination = self.target
        if isinstance(form, (VerifiedVendorSettings, NoticeSettings)):
            scope = await self.proof(form, action.action, writing=True)
            if isinstance(form, NoticeSettings):
                destination = replace(self.target, credential_scope=scope)
        if isinstance(form, BitableSettings) and action.action == "bitable_write":
            headers = await self.feishu_token(form.app_id)
            fields = mapped(form, action.values) | {
                form.external_key_field: action.key,
                form.fingerprint_field: self.target.fingerprint,
            }
            await before_send(destination)
            payload = api_result(
                await self.request(
                    "POST",
                    self.bitable_url(form),
                    params={"client_token": action.key},
                    headers=headers,
                    json={"fields": fields},
                )
            )
            return self.bitable_receipt(
                form,
                json_object(payload.get("data")).get("record"),
                action,
                original_write=True,
            )
        if isinstance(form, KingdeeSettings) and action.action == "kingdee_draft":
            await self.kingdee_verify(form)
            await before_send(destination)
            payload = json_object(
                await self.request(
                    "POST",
                    self.base + DRAFT,
                    **self.kingdee_auth(form),
                    json={
                        "formid": form.form_id,
                        "data": {
                            "Model": mapped(form, action.values)
                            | {form.external_key_field: action.key},
                        },
                    },
                )
            )
            result = json_object(payload.get("Result"))
            if json_object(result.get("ResponseStatus")).get("IsSuccess") is not True:
                raise Unconfirmed()
            try:
                return await self.kingdee_check(form, action, identifier(result.get("Number")))
            except Unavailable:
                raise Unconfirmed() from None
        if isinstance(form, OfficeSettings):
            headers = await self.office_token(form)
            recipient = await self.office_verify(form, headers)
            await before_send(destination)
            return await self.office_send(form, action, headers, recipient)
        if isinstance(form, NoticeSettings):
            await before_send(destination)
            data = json_object(
                await self.request(
                    "POST",
                    self.notice_url(form),
                    headers=self.notice_headers() | {"Idempotency-Key": action.key},
                    json={
                        "external_no": action.key,
                        "action": operation_name(action.action),
                        "fields": mapped(form, action.values),
                    },
                )
            )
            if data.get("external_no") == action.key and data.get("status") == "accepted":
                return Result("succeeded", identifier(data.get("receipt_no")))
        raise Unconfirmed()

    async def check(self, action: Outbound, before_check: Callable[[], Awaitable[None]]) -> Result:
        form = self.form
        if action.action not in TEMPLATES[self.target.kind].actions:
            raise Unconfirmed()
        if isinstance(form, KingdeeSettings) and action.action == "kingdee_draft":
            await self.kingdee_verify(form)
            await before_check()
            return await self.kingdee_check(form, action)
        if isinstance(form, BitableSettings) and action.action == "bitable_write":
            headers = await self.feishu_token(form.app_id)
            await before_check()
            data = await self.bitable_search(form, headers, action.key)
            rows = data.get("items")
            if isinstance(rows, list) and data.get("has_more") is False:
                if not rows:
                    return Result("empty", error="目标尚未查到该外部单号")
                if len(rows) == 1:
                    return self.bitable_receipt(form, rows[0], action)
        if isinstance(form, (OfficeSettings, NoticeSettings)):
            return await self.verified_receipt(form, action, before_check)
        raise Unconfirmed()


async def invoke(
    app: FastAPI,
    target: Target,
    operation: str,
    action: Outbound | None = None,
    *,
    before_send: Callable[[], None] | None = None,
    before_dispatch: Callable[[Target], None] | None = None,
    before_check: Callable[[], None] | None = None,
) -> Result:
    transport: httpx.AsyncBaseTransport | None = getattr(app.state, "external_transport", None)
    try:
        async with (
            timeout(BUDGET),
            httpx.AsyncClient(
                transport=transport,
                timeout=httpx.Timeout(BUDGET, connect=3.0),
                trust_env=False,
                follow_redirects=False,
            ) as client,
        ):
            gateway = Gateway(client, target, injected=transport is not None)
            if operation == "verify":
                return Result("succeeded", credential_scope=await gateway.verify())
            if action is None:
                raise ValueError("调用缺少业务动作")
            if operation == "send":
                if before_send is None and before_dispatch is None:
                    raise ValueError("发送必须登记本地派发许可")

                async def approved(destination: Target) -> None:
                    if before_dispatch is not None:
                        await to_thread(before_dispatch, destination)
                    elif before_send is not None:
                        await to_thread(before_send)

                return await gateway.send(action, approved)

            async def checked() -> None:
                if before_check is not None:
                    await to_thread(before_check)

            return await gateway.check(action, checked)
    except Unavailable:
        if operation == "send":
            return Result("failed", error="目标连接未建立，可按单补办")
        return Result("unknown", error="无法连接目标核对回执")
    except TimeoutError:
        return Result("unknown", error="外部调用已超时取消，待按单核对")
    except (Unconfirmed, ValueError, TypeError, KeyError):
        return Result("unknown", error="目标回执未能证明唯一有效结果")
