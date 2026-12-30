from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    model_validator,
)

from app.modules.system.models import as_utc
from app.modules.system.schemas import Id

type Priority = Literal["order_first", "receivables_first"]
type OrderLabel = Literal["已确认延期", "临期未发齐", "发收有差异", "缺签收凭据"]
type ReceivableStatus = Literal["已确认逾期", "即将到期", "资料不足·待补依据", "已结清"]
type MissingItem = Literal[
    "payment_term",
    "amount_conflict",
    "trigger_date",
    "receivable_amount",
    "payment_amount",
    "contract_signed_date",
]

READ = "analytics:overview:read"
SETTINGS = "analytics:overview:configure"
SUPPLEMENT = "analytics:settlement:supplement"
PERMISSIONS = {READ: "查看经营预警", SETTINGS: "配置经营预警天数", SUPPLEMENT: "补充结算依据"}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PreferenceInput(Input):
    priority: Priority


class SettingsInput(Input):
    warning_days: int = Field(strict=True, gt=0, le=9_007_199_254_740_991)


class SupplementInput(Input):
    base_version: int | None = Field(default=None, ge=0, strict=True)
    due_date: date | None = None
    trigger_date: date | None = None
    payment_node: Annotated[str, StringConstraints(min_length=1, max_length=240)] | None = None
    confirmed_amount: Decimal | None = Field(default=None, ge=0, max_digits=28, decimal_places=8)
    explanation: str = Field(min_length=1, max_length=500, pattern=r"^[^\r\n]+$")
    attachment_ids: list[Id] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def has_basis(self) -> "SupplementInput":
        if all(
            value is None
            for value in (
                self.due_date,
                self.trigger_date,
                self.payment_node,
                self.confirmed_amount,
            )
        ):
            raise ValueError("至少填写一项结算依据")
        return self


class SupplementSource(BaseModel):
    label: Literal["人工补录说明"] = "人工补录说明"
    user_id: int
    username: str
    created_at: datetime

    @field_serializer("created_at", when_used="json")
    def utc_created_at(self, value: datetime) -> datetime:
        return as_utc(value)


class AttachmentView(BaseModel):
    id: int
    filename: str


class SupplementView(SupplementSource):
    id: int
    version: int
    due_date: date | None
    trigger_date: date | None
    payment_node: str | None
    confirmed_amount: Decimal | None
    explanation: str
    attachment_ids: list[int]
    attachments: list[AttachmentView]


class Shipment(BaseModel):
    shipment_no: str
    shipped_quantity: Decimal | None
    signed_quantity: Decimal | None
    shipped_date: date | None
    signed_date: date | None
    difference_quantity: Decimal | None


class ReferenceLetter(BaseModel):
    reference_no: str
    proposed_date: date | None
    label: Literal["未生效参考函件", "函件生效待核"]


class OrderReviewSource(BaseModel):
    batch_id: int
    raw_doc_no: str
    promised_date: date | None
    order_quantity: Decimal | None


class Order(BaseModel):
    sales_order_no: str
    labels: list[OrderLabel]
    promised_date: date | None
    order_quantity: Decimal | None
    unshipped_quantity: Decimal | None
    shipments: list[Shipment]
    reference_letters: list[ReferenceLetter]
    review_sources: list[OrderReviewSource] = Field(default_factory=list)
    review_shipment_nos: list[str] = Field(default_factory=list)


class AllocationView(BaseModel):
    sales_order_no: str
    allocated_quantity: Decimal


class WorkOrder(BaseModel):
    work_order_no: str
    completed_quantity: Decimal
    unallocated_quantity: Decimal
    unallocated_label: Literal["分配待定"] | None
    allocations: list[AllocationView]
    review_order_nos: list[str] = Field(default_factory=list)


class Receivable(BaseModel):
    id: str
    contract_no: str
    status: ReceivableStatus | None
    due_date: date | None
    trigger_date: date | None
    payment_node: str | None
    missing_items: list[MissingItem]
    paid_amount: Decimal | None
    outstanding_amount: Decimal | None
    prepayment_status: Literal["已结清"] | None
    can_supplement: bool
    source: SupplementSource | None


class MetricDefinition(BaseModel):
    code: str
    definition: str
    ruling_version_id: int


class RiskKpis(BaseModel):
    confirmed_delayed_order_count: int = 0
    confirmed_overdue_amount: Decimal | None = Decimal(0)
    insufficient_evidence_amount: Decimal | None = Decimal(0)
    unallocated_production_quantity: Decimal = Decimal(0)


class Overview(BaseModel):
    priority: Priority
    warning_days: int
    mapping_version_id: int | None = None
    ruling_version_id: int | None = None
    delivered_quantity_method: Literal["shipped_quantity", "signed_quantity"] | None = None
    metric_dictionary: list[MetricDefinition] = Field(default_factory=list)
    orders: list[Order] = Field(default_factory=list)
    work_orders: list[WorkOrder] = Field(default_factory=list)
    receivables: list[Receivable] = Field(default_factory=list)
    monitored_receivables: list[Receivable] = Field(default_factory=list)
    target_receivable: Receivable | None = Field(default=None, exclude_if=lambda value: value is None)
    kpis: RiskKpis = Field(default_factory=RiskKpis)
