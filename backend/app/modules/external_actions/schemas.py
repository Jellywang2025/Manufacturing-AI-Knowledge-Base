"""公开输入与可配置外部动作的业务字段白名单。"""

from dataclasses import dataclass
from decimal import Decimal
from ipaddress import ip_address
from typing import Annotated, Literal, Self, TypedDict

from httpx import URL, InvalidURL
from pydantic import (
    AwareDatetime,
    Field,
    SecretStr,
    StrictBool,
    StringConstraints,
    ValidationError,
    model_validator,
)

from app.modules.system.schemas import Code, Id, Input, Label
from app.spec07_ports import JsonObject


class CredentialScope(TypedDict):
    account_id: str
    idempotency_domain: str


type Mode = Literal["replay", "shadow", "controlled"]
type Action = Literal[
    "bitable_write",
    "kingdee_draft",
    "feishu_approval",
    "wecom_todo",
    "wecom_card",
    "dingtalk_todo",
    "dingtalk_card",
    "kingdee_notice",
    "openapi_notify",
    "webhook_notify",
]
type RunStatus = Literal[
    "replayed", "shadow", "stop", "queued", "running", "compensation", "completed", "rejected"
]
type FieldType = Literal["text", "number", "date", "boolean"]

Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")]
KingField = Annotated[str, StringConstraints(pattern=r"^F[A-Za-z0-9_]{1,59}$")]
TargetUrl = Annotated[str, StringConstraints(min_length=8, max_length=400)]
Secret = Annotated[SecretStr, Field(min_length=1, max_length=512)]
AmountText = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,21})(\.[0-9]{1,6})?$")]
BUSINESS_FIELDS: dict[str, FieldType] = {
    "order_no": "text",
    "amount": "number",
    "contract_no": "text",
}


@dataclass(frozen=True)
class Template:
    label: str
    tier: int
    actions: tuple[str, ...]
    fields: dict[str, FieldType]
    preset: dict[str, str] | None = None


TEMPLATES: dict[str, Template] = {
    "feishu_bitable": Template("飞书多维表格", 1, ("bitable_write",), BUSINESS_FIELDS),
    "kingdee": Template("金蝶云·星空", 1, ("kingdee_draft",), BUSINESS_FIELDS),
    "kingdee_notice": Template("金蝶云·星空通知", 1, ("kingdee_notice",), BUSINESS_FIELDS),
    "wecom": Template("企业微信", 1, ("wecom_todo", "wecom_card"), BUSINESS_FIELDS),
    "feishu_approval": Template("飞书审批", 1, ("feishu_approval",), BUSINESS_FIELDS),
    "dingtalk": Template("钉钉", 1, ("dingtalk_todo", "dingtalk_card"), BUSINESS_FIELDS),
    "openapi": Template("OpenAPI 协作通知", 1, ("openapi_notify",), BUSINESS_FIELDS),
    "webhook": Template("Webhook 协作通知", 1, ("webhook_notify",), BUSINESS_FIELDS),
    "yonyou": Template(
        "用友 U8 / U8 Cloud / BIP",
        2,
        ("销售单据草稿",),
        BUSINESS_FIELDS,
        {"order_no": "cSOCode", "amount": "iMoney"},
    ),
    "digwin": Template(
        "鼎捷 E10 / 易飞 / 易助 / MES",
        2,
        ("订单交付跟进",),
        BUSINESS_FIELDS,
        {"order_no": "订单单号", "amount": "订单金额"},
    ),
    "grasp": Template(
        "管家婆",
        2,
        ("销售单据草稿",),
        BUSINESS_FIELDS,
        {"order_no": "单据编号", "amount": "合计金额"},
    ),
    "weaver": Template(
        "泛微 e-cology / eteam",
        2,
        ("协作审批",),
        BUSINESS_FIELDS,
        {"order_no": "salesOrder", "amount": "approveAmount"},
    ),
    "seeyon": Template(
        "致远 A8 / A6",
        2,
        ("协作审批",),
        BUSINESS_FIELDS,
        {"order_no": "来源单号", "amount": "审批金额"},
    ),
    "blacklake": Template(
        "黑湖小工单 / MES",
        2,
        ("工单跟进",),
        BUSINESS_FIELDS,
        {"order_no": "来源订单", "amount": "订单金额"},
    ),
}


class MappingSettings(Input):
    field_map: dict[Label, Label] = Field(min_length=2, max_length=3)

    @model_validator(mode="after")
    def business_fields(self) -> Self:
        if not {"order_no", "amount"} <= self.field_map.keys() <= BUSINESS_FIELDS.keys():
            raise ValueError("只可映射订单号、金额和合同号，订单号及金额必填")
        if len(set(self.field_map.values())) != len(self.field_map) or any(
            any(ord(letter) < 32 for letter in value) for value in self.field_map.values()
        ):
            raise ValueError("目标字段必须互异且有效")
        return self


class VerifiedVendorSettings(MappingSettings):
    evidence_url: TargetUrl | None = None


class BitableSettings(VerifiedVendorSettings):
    app_id: Identifier
    base_id: Identifier
    table_id: Identifier
    datasource_id: Id
    fingerprint_field: Label
    external_key_field: Label

    @model_validator(mode="after")
    def distinct_fields(self) -> Self:
        if self.fingerprint_field == self.external_key_field or {
            self.fingerprint_field,
            self.external_key_field,
        }.intersection(self.field_map.values()):
            raise ValueError("来源水印、外部单号和业务目标字段必须互异")
        return self


class KingdeeSettings(MappingSettings):
    base_url: TargetUrl
    account_id: Identifier
    form_id: Identifier
    external_key_field: KingField
    field_map: dict[Label, KingField] = Field(min_length=2, max_length=3)

    @model_validator(mode="after")
    def reserve_draft_fields(self) -> Self:
        protected = {"FBillNo", "FDocumentStatus", "FPosted", "FID", "FStatus", "FApproveDate"}
        identifiers = [self.external_key_field, *self.field_map.values()]
        if len({field.casefold() for field in identifiers}) != len(identifiers) or {
            field.casefold() for field in identifiers
        }.intersection(field.casefold() for field in protected):
            raise ValueError("目标字段不能映射到单据状态、过账标志或保留字段")
        return self


class NoticeSettings(MappingSettings):
    base_url: TargetUrl
    target_id: Identifier


class OfficeSettings(VerifiedVendorSettings):
    app_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")]
    target_id: Identifier
    # 企微企业、飞书定义或钉钉组织标识。
    account_id: Identifier


def gateway_url(value: str, *, allow_loopback: bool) -> str:
    try:
        url = URL(value)
    except InvalidURL:
        raise ValueError("目标网关地址格式无效") from None
    if not url.host or url.userinfo or url.query or url.fragment or url.path not in ("", "/"):
        raise ValueError("目标网关须使用独立的 HTTPS 原点")
    hostname = url.host.rstrip(".").lower()
    try:
        address = ip_address(hostname)
    except ValueError:
        address = None
    if allow_loopback and address is not None and address.is_loopback and url.scheme == "http":
        return str(url).rstrip("/")
    if (
        url.scheme != "https"
        or hostname in {"localhost", "metadata.google.internal"}
        or (
            address is not None
            and (address.is_loopback or address.is_link_local or address.is_unspecified)
        )
    ):
        raise ValueError("目标网关须使用独立的 HTTPS 原点")
    return str(url).rstrip("/")


class ConnectorCreate(Input):
    code: Code
    kind: Code
    name: Label
    settings: JsonObject
    credentials: dict[Code, Secret] = Field(max_length=3)


class Versioned(Input):
    version: Id


class ConnectorEdit(Versioned):
    name: Label
    settings: JsonObject
    credentials: dict[Code, Secret] | None = Field(default=None, max_length=3)


def settings_for(kind: str, values: JsonObject) -> MappingSettings:
    if kind == "feishu_bitable":
        return BitableSettings.model_validate(values)
    if kind == "kingdee":
        return KingdeeSettings.model_validate(values)
    if kind in {"openapi", "webhook", "kingdee_notice"}:
        return NoticeSettings.model_validate(values)
    if kind in {"wecom", "dingtalk", "feishu_approval"}:
        return OfficeSettings.model_validate(values)
    return MappingSettings.model_validate(values)


def configuration(kind: str, settings: JsonObject, credentials: dict[str, str]) -> MappingSettings:
    template = TEMPLATES.get(kind)
    if template is None:
        raise ValueError("连接器模板不可用")
    expected = (
        set()
        if template.tier == 2
        else {"app_id", "app_secret", "username"}
        if kind == "kingdee"
        else {"token"}
        if kind in {"openapi", "webhook", "kingdee_notice"}
        else {"app_secret"}
    )
    try:
        form = settings_for(kind, settings)
    except ValidationError:
        raise ValueError("目标设置或字段映射不符合模板") from None
    if isinstance(form, VerifiedVendorSettings) and form.evidence_url:
        expected.add("evidence_token")
    if set(credentials) != expected:
        raise ValueError("凭据项与目标模板不匹配")
    return form


def operation_name(action: str) -> str:
    if action in {"wecom_todo", "wecom_card"}:
        return "wecom_taskcard"
    if action in {"openapi_notify", "webhook_notify", "kingdee_notice"}:
        return "gateway_notify"
    return action


def operation_aliases(action: str) -> tuple[str, ...]:
    canonical = operation_name(action)
    if canonical == "wecom_taskcard":
        return canonical, "wecom_todo", "wecom_card"
    if canonical == "gateway_notify":
        return canonical, "openapi_notify", "webhook_notify", "kingdee_notice"
    return (canonical,)


class ControlInput(Versioned):
    mode: Mode
    halted: StrictBool


class StepInput(Input):
    connector_id: Id
    connector_version: Id
    action: Action


class RunInput(Input):
    order_no: Label
    idempotency_key: Label
    steps: list[StepInput] = Field(min_length=1, max_length=8)
    as_of: AwareDatetime | None = None
    control_version: Id | None = None

    @model_validator(mode="after")
    def distinct_steps(self) -> Self:
        keys = {(step.connector_id, step.action) for step in self.steps}
        if len(keys) != len(self.steps):
            raise ValueError("同一连接器的同一动作只能出现一次")
        return self


class GrantInput(StepInput):
    object_type: Literal["sales_order"]
    max_amount: AmountText
    expires_at: AwareDatetime

    def amount(self) -> Decimal:
        return Decimal(self.max_amount)


class ReconcileInput(Versioned):
    action: Literal["check", "retry"]


class RecoverInput(Versioned):
    steps: list[StepInput] = Field(min_length=1, max_length=8)
