import json
from collections import deque
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI

from app.modules.im import proofs
from app.modules.im.provider import (
    CardClick,
    CardView,
    Credentials,
    DepartmentEntry,
    Directory,
    EmployeeEntry,
    IdentityDenied,
    ImProviderPort,
    PlatformError,
    ReceiptView,
    RemoteCard,
    VendorHttp,
    card_auth,
    external_id,
    oauth_url,
)

FEISHU = "https://open.feishu.cn/open-apis"
DING = "https://api.dingtalk.com"
DING_ORG = "https://oapi.dingtalk.com"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin"


def _text(content: str) -> dict[str, str]:
    return {"tag": "plain_text", "content": content}


def _button(title: str, action: str, marker: str, *, submit: bool = False) -> dict[str, Any]:
    value: dict[str, Any] = {
        "tag": "button",
        "text": _text(title),
        "type": "primary" if action == "approve" else "default",
        "behaviors": [{"type": "callback", "value": {"action": action, "cardVersion": marker}}],
    }
    if submit:
        value["action_type"] = "form_submit"
        value["name"] = f"submit_{action}"
    return value


def _feishu_card(
    title: str,
    reference: str,
    actions: tuple[str, ...] = (),
    detail_url: str = "",
    marker: str = "",
    summary: str = "",
    recommendation: str = "",
) -> str:
    elements: list[dict[str, Any]] = [{"tag": "div", "text": _text(reference)}]
    elements.extend(
        {"tag": "div", "text": _text(line)} for line in (summary, recommendation) if line
    )
    if "approve" in actions:
        elements.append(_button("批准生效", "approve", marker))
    if "reject" in actions:
        elements.append(
            {
                "tag": "form",
                "name": "reject",
                "elements": [
                    {
                        "tag": "input",
                        "name": "reason",
                        "required": True,
                        "placeholder": _text("填写驳回理由"),
                    },
                    _button("驳回重算", "reject", marker, submit=True),
                ],
            }
        )
    if "exception" in actions:
        elements.append(
            {
                "tag": "form",
                "name": "exception",
                "elements": [
                    {
                        "tag": "input",
                        "name": "exception_reason",
                        "placeholder": _text("填写特批理由"),
                    },
                    {
                        "tag": "date_picker",
                        "name": "expires_on",
                        "required": True,
                        "placeholder": _text("选择到期日"),
                    },
                    _button("本单特批", "exception", marker, submit=True),
                ],
            }
        )
    if detail_url:
        elements.append(
            {
                "tag": "button",
                "text": _text("查看原单与证据"),
                "behaviors": [
                    {"type": "open_url", "default_url": detail_url},
                ],
            }
        )
    return json.dumps(
        {
            "schema": "2.0",
            "config": {"update_multi": True},
            "body": {"elements": elements},
            "header": {"title": _text(title), "template": "blue"},
        },
        ensure_ascii=False,
    )


class Feishu(VendorHttp):
    def tenant_token(self) -> dict[str, str]:
        token = self.call(
            "POST",
            FEISHU + "/auth/v3/tenant_access_token/internal",
            data={
                "app_id": self.config.app,
                "app_secret": self.config.secret,
            },
        )["tenant_access_token"]
        return {"Authorization": "Bearer " + token}

    def authorize(self, state: str) -> str:
        return oauth_url(
            "https://accounts.feishu.cn/open-apis/authen/v1/authorize",
            client_id=self.config.app,
            response_type="code",
            redirect_uri=self.config.redirect,
            state=state,
        )

    def identity(self, code: str) -> str:
        token = self.call(
            "POST",
            FEISHU + "/authen/v2/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": self.config.app,
                "client_secret": self.config.secret,
                "redirect_uri": self.config.redirect,
                "code": code,
            },
        )["access_token"]
        member = self.call(
            "GET", FEISHU + "/authen/v1/user_info", headers={"Authorization": f"Bearer {token}"}
        )["data"]
        if member.get("tenant_key") != self.config.tenant:
            raise IdentityDenied()
        return external_id(member["open_id"])

    def _pages(self, path: str, headers: dict[str, str], **query: Any):
        seen: set[str] = set()
        while True:
            page = self.call(
                "GET", FEISHU + path, headers=headers, params={"page_size": 50, **query}
            )["data"]
            yield from page.get("items", [])
            if not page.get("has_more"):
                return
            token = page["page_token"]
            if token in seen:
                raise PlatformError()
            seen.add(token)
            query["page_token"] = token

    def directory(self) -> Directory:
        headers = self.tenant_token()
        result = Directory({}, {})
        parents = {"0": "0"}
        for item in self._pages(
            "/contact/v3/departments/0/children",
            headers,
            fetch_child="true",
            department_id_type="open_department_id",
        ):
            identity = external_id(item["open_department_id"])
            parents[identity] = identity
            result.departments[identity] = DepartmentEntry(
                identity, item["name"], item.get("parent_department_id")
            )
        for department in parents:
            for item in self._pages(
                "/contact/v3/users/find_by_department",
                headers,
                department_id=department,
                department_id_type="open_department_id",
                user_id_type="open_id",
            ):
                status = item["status"]
                result.add_employee(
                    EmployeeEntry(
                        external_id(item["open_id"]),
                        item["name"],
                        tuple(item.get("department_ids", [department])),
                        status.get("is_activated") is True
                        and not any(
                            status.get(flag) for flag in ("is_resigned", "is_frozen", "is_exited")
                        ),
                    )
                )
        return result

    def send(self, view: CardView) -> RemoteCard:
        body = self.call(
            "POST",
            FEISHU + "/im/v1/messages",
            headers=card_auth(self.tenant_token),
            params={"receive_id_type": "open_id"},
            data={
                "receive_id": view.external_id,
                "msg_type": "interactive",
                "uuid": view.handle,
                "content": _feishu_card(
                    view.title,
                    view.reference,
                    view.actions,
                    view.detail_url,
                    view.handle,
                    view.summary,
                    view.recommendation,
                ),
            },
        )
        return RemoteCard(external_id(body["data"]["message_id"]))

    def replace(self, remote_id: str, view: CardView, credential: str | None) -> RemoteCard:
        self.call(
            "PATCH",
            FEISHU + "/im/v1/messages/" + quote(remote_id, safe=""),
            headers=card_auth(self.tenant_token),
            data={
                "content": _feishu_card(
                    view.title,
                    view.reference,
                    view.actions,
                    view.detail_url,
                    view.handle,
                    view.summary,
                    view.recommendation,
                ),
            },
        )
        return RemoteCard(remote_id)

    def refresh(self, remote_id: str, view: ReceiptView, credential: str | None) -> None:
        self.call(
            "PATCH",
            FEISHU + "/im/v1/messages/" + quote(remote_id, safe=""),
            headers=card_auth(self.tenant_token),
            data={"content": _feishu_card("处置回执", view.message)},
        )

    def callback(
        self, body: bytes, headers: httpx.Headers, query: httpx.QueryParams
    ) -> CardClick | str:
        return proofs.feishu(self.config, body, headers)


class Dingtalk(VendorHttp):
    def tenant_token(self) -> str:
        return self.call(
            "POST",
            DING + "/v1.0/oauth2/" + quote(self.config.tenant, safe="") + "/token",
            data={
                "client_id": self.config.app,
                "client_secret": self.config.secret,
                "grant_type": "client_credentials",
            },
        )["access_token"]

    def authorize(self, state: str) -> str:
        return oauth_url(
            "https://login.dingtalk.com/oauth2/auth",
            client_id=self.config.app,
            response_type="code",
            scope="openid corpid",
            corpId=self.config.tenant,
            prompt="consent",
            redirect_uri=self.config.redirect,
            state=state,
        )

    def identity(self, code: str) -> str:
        authorization = self.call(
            "POST",
            DING + "/v1.0/oauth2/userAccessToken",
            data={
                "grantType": "authorization_code",
                "clientId": self.config.app,
                "clientSecret": self.config.secret,
                "code": code,
            },
        )
        if authorization.get("corpId") != self.config.tenant:
            raise IdentityDenied()
        token = authorization["accessToken"]
        member = self.call(
            "GET", DING + "/v1.0/contact/users/me", headers={"x-acs-dingtalk-access-token": token}
        )
        account = self.call(
            "POST",
            DING_ORG + "/topapi/user/getbyunionid",
            params={"access_token": self.tenant_token()},
            data={"unionid": member["unionId"]},
        )
        return external_id(account["result"]["userid"])

    def directory(self) -> Directory:
        params = {"access_token": self.tenant_token()}
        result = Directory({}, {})
        queue = deque(["1"])
        visited: set[str] = set()
        while queue:
            department = queue.popleft()
            if department in visited:
                raise PlatformError()
            visited.add(department)
            items = self.call(
                "POST",
                DING_ORG + "/topapi/v2/department/listsub",
                params=params,
                data={"dept_id": int(department)},
            )["result"]
            for item in items:
                identity = external_id(item["dept_id"])
                queue.append(identity)
                result.departments[identity] = DepartmentEntry(identity, item["name"], department)
            cursor, seen = 0, {0}
            while True:
                page = self.call(
                    "POST",
                    DING_ORG + "/topapi/v2/user/list",
                    params=params,
                    data={"dept_id": int(department), "cursor": cursor, "size": 100},
                )["result"]
                for member in page.get("list", []):
                    departments = tuple(
                        external_id(value) for value in member.get("dept_id_list", [department])
                    )
                    result.add_employee(
                        EmployeeEntry(
                            external_id(member["userid"]),
                            member["name"],
                            departments,
                            member.get("active") is True and not member.get("is_deleted", False),
                        )
                    )
                if not page.get("has_more"):
                    break
                cursor = page["next_cursor"]
                if cursor in seen:
                    raise PlatformError()
                seen.add(cursor)
        return result

    def _headers(self) -> dict[str, str]:
        return {"x-acs-dingtalk-access-token": self.tenant_token()}

    @staticmethod
    def _parameters(view: CardView) -> dict[str, str]:
        return {
            "title": view.title,
            "reference": view.reference,
            "summary": view.summary,
            "recommendation": view.recommendation,
            "status": "待处置" if view.actions else "抄送 · 只读",
            "approveVisible": str("approve" in view.actions).lower(),
            "formUrl": oauth_url(
                "https://applink.dingtalk.com/page/link",
                url=view.form_url,
                target="panel",
                mobileHeight="semi",
            )
            if view.form_url
            else "",
            "detailUrl": view.detail_url,
            "cardVersion": view.handle,
        }

    def send(self, view: CardView) -> RemoteCard:
        if not self.config.template:
            raise PlatformError()
        result = self.call(
            "POST",
            DING + "/v1.0/card/instances/createAndDeliver",
            headers=card_auth(self._headers),
            data={
                "cardTemplateId": self.config.template,
                "outTrackId": view.handle,
                "callbackType": "HTTP",
                "callbackRouteKey": f"makb-{self.config.id}",
                "userIdType": 1,
                "openSpaceId": f"dtv1.card//IM_ROBOT.{view.external_id}",
                "imRobotOpenSpaceModel": {"supportForward": False},
                "imRobotOpenDeliverModel": {"robotCode": self.config.app},
                "cardData": {"cardParamMap": self._parameters(view)},
            },
        )
        return RemoteCard(external_id(result["result"]["outTrackId"]))

    def refresh(self, remote_id: str, view: ReceiptView, credential: str | None) -> None:
        self._update(remote_id, {"status": view.message, "approveVisible": "false", "formUrl": ""})

    def replace(self, remote_id: str, view: CardView, credential: str | None) -> RemoteCard:
        self._update(remote_id, self._parameters(view))
        return RemoteCard(remote_id)

    def _update(self, remote_id: str, parameters: dict[str, str]) -> None:
        self.call(
            "PUT",
            DING + "/v1.0/card/instances",
            headers=card_auth(self._headers),
            data={
                "outTrackId": remote_id,
                "userIdType": 1,
                "cardUpdateOptions": {"updateCardDataByKey": True},
                "cardData": {"cardParamMap": parameters},
            },
        )

    def callback(
        self, body: bytes, headers: httpx.Headers, query: httpx.QueryParams
    ) -> CardClick | str:
        return proofs.dingtalk(self.config, body, headers)


class Wecom(VendorHttp):
    def _params(self) -> dict[str, str]:
        token = self.call(
            "GET",
            WECOM + "/gettoken",
            params={
                "corpid": self.config.tenant,
                "corpsecret": self.config.secret,
            },
        )["access_token"]
        return {"access_token": token}

    def authorize(self, state: str) -> str:
        return (
            oauth_url(
                "https://open.weixin.qq.com/connect/oauth2/authorize",
                appid=self.config.tenant,
                agentid=self.config.app,
                response_type="code",
                scope="snsapi_base",
                redirect_uri=self.config.redirect,
                state=state,
            )
            + "#wechat_redirect"
        )

    def identity(self, code: str) -> str:
        member = self.call(
            "GET", WECOM + "/auth/getuserinfo", params={**self._params(), "code": code}
        )
        if not member.get("userid"):
            raise IdentityDenied()
        return external_id(member["userid"])

    def directory(self) -> Directory:
        params = self._params()
        result = Directory({}, {})
        for item in self.call("GET", WECOM + "/department/list", params=params)["department"]:
            identity = external_id(item["id"])
            result.departments[identity] = DepartmentEntry(
                identity, item["name"], external_id(item["parentid"])
            )
        for department in {"1", *result.departments}:
            details = self.call(
                "GET", WECOM + "/user/list", params={**params, "department_id": department}
            )
            for member in details["userlist"]:
                result.add_employee(
                    EmployeeEntry(
                        external_id(member["userid"]),
                        member["name"],
                        tuple(
                            external_id(value) for value in member.get("department", [department])
                        ),
                        member["status"] == 1 and member.get("enable", 1) == 1,
                    )
                )
        return result

    @staticmethod
    def _template(view: CardView, task_id: str) -> dict[str, Any]:
        card: dict[str, Any] = {
            "card_type": "button_interaction" if "approve" in view.actions else "text_notice",
            "main_title": {"title": view.title[:36], "desc": view.reference[:44]},
            "card_action": {"type": 1, "url": view.detail_url},
        }
        if view.summary or view.recommendation:
            card["sub_title_text"] = "\n".join(
                line for line in (view.summary, view.recommendation) if line
            )[:160]
        if "approve" in view.actions:
            card.update(
                task_id=task_id,
                button_list=[{"text": "批准生效", "style": 1, "key": f"approve-{view.handle}"}],
            )
            if view.form_url:
                if view.needs_form_code:
                    card["button_list"].append(
                        {"text": "开启表单", "style": 2, "key": f"open-form-{view.handle}"}
                    )
                card["button_list"].append(
                    {
                        "type": 1,
                        "url": view.form_url,
                        "text": "驳回或本单特批",
                        "style": 2,
                        "key": "form-link",
                    }
                )
        return card

    def send(self, view: CardView) -> RemoteCard:
        result = self.call(
            "POST",
            WECOM + "/message/send",
            params=card_auth(self._params),
            data={
                "touser": view.external_id,
                "agentid": int(self.config.app),
                "msgtype": "template_card",
                "template_card": self._template(view, view.handle),
                "enable_duplicate_check": 1,
                "duplicate_check_interval": 14_400,
            },
        )
        if result.get("invaliduser") or result.get("unlicenseduser"):
            raise PlatformError()
        return RemoteCard(view.handle, result.get("response_code"))

    def refresh(self, remote_id: str, view: ReceiptView, credential: str | None) -> None:
        receipt = {
            "card_type": "button_interaction",
            "main_title": {"title": "处置回执", "desc": view.reference[:44]},
            "sub_title_text": view.message[:160],
            "card_action": {"type": 1, "url": view.detail_url},
            "button_list": [
                {
                    "type": 0,
                    "text": "刷新最新待办",
                    "style": 2,
                    "key": f"refresh-latest-{view.handle}",
                }
            ],
        }
        self._update(view.external_id, credential, {"template_card": receipt})

    def replace(self, remote_id: str, view: CardView, credential: str | None) -> RemoteCard:
        updated = self._update(
            view.external_id, credential, {"template_card": self._template(view, remote_id)}
        )
        return RemoteCard(remote_id, updated.get("response_code"))

    def _update(
        self, member: str, credential: str | None, update: dict[str, Any]
    ) -> dict[str, Any]:
        if not credential:
            raise PlatformError()
        result = self.call(
            "POST",
            WECOM + "/message/update_template_card",
            params=card_auth(self._params),
            data={
                "agentid": int(self.config.app),
                "response_code": credential,
                "userids": [member],
                **update,
            },
        )
        if result.get("invaliduser"):
            raise PlatformError(uncertain=True)
        return result

    def callback(
        self, body: bytes, headers: httpx.Headers, query: httpx.QueryParams
    ) -> CardClick | str:
        return proofs.wecom(self.config, body, query)


def provider(app: FastAPI, config: Credentials) -> ImProviderPort:
    return {"feishu": Feishu, "dingtalk": Dingtalk, "wecom": Wecom}[config.provider](config, app)
