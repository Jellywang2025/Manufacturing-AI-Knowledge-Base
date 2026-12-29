from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from json import loads
from logging import Filter, LogRecord, getLogger
from typing import Any, Protocol, cast
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI

from app.core.crypto import CredentialCipher
from app.decision_ports import Provider
from app.modules.im.models import ImConfig

_VENDOR_HOSTS = {"open.feishu.cn", "api.dingtalk.com", "oapi.dingtalk.com", "qyapi.weixin.qq.com"}


class VendorQueryLogFilter(Filter):
    def filter(self, record: LogRecord) -> bool:
        # 有些厂商只接受查询参数中的令牌。禁止 HTTP 客户端记录这些完整地址。
        args = record.args
        return not (
            isinstance(args, tuple)
            and len(args) >= 2
            and isinstance(args[1], httpx.URL)
            and args[1].host in _VENDOR_HOSTS
            and bool(args[1].query)
        )


_VENDOR_LOG_FILTER = VendorQueryLogFilter()


def protect_vendor_logs() -> None:
    getLogger("httpx").addFilter(_VENDOR_LOG_FILTER)


class PlatformError(Exception):
    def __init__(self, *, uncertain: bool = False):
        self.uncertain = uncertain
        super().__init__("办公平台请求失败")


def card_auth[T](fetch: Callable[[], T]) -> T:
    try:
        return fetch()
    except (PlatformError, KeyError, TypeError, ValueError):
        # 此时只请求了应用令牌，尚未向平台发出卡片变更。
        raise PlatformError() from None


class IdentityDenied(PlatformError):
    pass


@dataclass(frozen=True, repr=False)
class Credentials:
    provider: Provider
    id: int
    workspace_id: int
    revision: int
    tenant: str
    app: str
    redirect: str
    secret: str
    token: str
    key: str
    template: str | None

    @classmethod
    def read(cls, config: ImConfig, cipher: CredentialCipher) -> "Credentials":
        values = loads(cipher.decrypt(config.secrets))
        return cls(
            cast(Provider, config.provider),
            config.id,
            config.workspace_id,
            config.revision,
            config.tenant_id,
            config.app_id,
            config.redirect_uri,
            values["secret"],
            values["token"],
            values["key"],
            config.template_id,
        )


@dataclass(frozen=True)
class DepartmentEntry:
    id: str
    name: str
    parent: str | None


@dataclass(frozen=True)
class EmployeeEntry:
    id: str
    name: str
    departments: tuple[str, ...]
    available: bool


@dataclass(frozen=True)
class Directory:
    departments: dict[str, DepartmentEntry]
    employees: dict[str, EmployeeEntry]

    def add_employee(self, member: EmployeeEntry) -> None:
        previous = self.employees.get(member.id)
        if previous is not None:
            member = EmployeeEntry(
                member.id,
                member.name or previous.name,
                tuple(sorted(set(previous.departments) | set(member.departments))),
                previous.available and member.available,
            )
        self.employees[member.id] = member


@dataclass(frozen=True)
class CardView:
    external_id: str
    handle: str
    title: str
    reference: str
    actions: tuple[str, ...]
    form_url: str
    detail_url: str
    summary: str
    recommendation: str
    needs_form_code: bool = False


@dataclass(frozen=True)
class ReceiptView:
    external_id: str
    handle: str
    reference: str
    detail_url: str
    message: str


@dataclass(frozen=True, repr=False)
class RemoteCard:
    id: str
    credential: str | None = None


@dataclass(frozen=True, repr=False)
class CardClick:
    request_key: str
    remote_id: str
    member: str
    action: str
    at: datetime
    value: dict[str, Any]
    form: dict[str, Any]
    credential: str | None = None


class ImProviderPort(Protocol):
    def authorize(self, state: str) -> str: ...
    def identity(self, code: str) -> str: ...
    def directory(self) -> Directory: ...
    def send(self, view: CardView) -> RemoteCard: ...
    def replace(self, remote_id: str, view: CardView, credential: str | None) -> RemoteCard: ...
    def refresh(self, remote_id: str, view: ReceiptView, credential: str | None) -> None: ...
    def callback(
        self, body: bytes, headers: httpx.Headers, query: httpx.QueryParams
    ) -> CardClick | str: ...


def oauth_url(endpoint: str, **params: str) -> str:
    return endpoint + "?" + urlencode(params)


def external_id(value: object) -> str:
    if type(value) not in (str, int):
        raise PlatformError()
    result = str(value)
    if not result or len(result) > 128 or any(char in result for char in "\r\n\x00"):
        raise PlatformError()
    return result


class VendorHttp:
    def __init__(self, config: Credentials, app: FastAPI):
        self.config = config
        self.app = app

    def call(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            with httpx.Client(
                transport=getattr(self.app.state, "im_transport", None),
                timeout=4.0,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                response = client.request(method, url, json=data, params=params, headers=headers)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as error:
            raise PlatformError(uncertain=error.response.status_code >= 500) from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise PlatformError() from None
        except (httpx.HTTPError, ValueError):
            raise PlatformError(uncertain=True) from None
        if not isinstance(payload, dict):
            raise PlatformError(uncertain=True)
        if any(payload.get(key, 0) not in (0, "0", None) for key in ("code", "errcode")):
            raise PlatformError()
        if payload.get("success") is False:
            raise PlatformError()
        return payload
