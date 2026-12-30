from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StringConstraints, model_validator

from app.modules.system.schemas import Input

Reference = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=500, pattern=r"^[^\x00]+$",
)]
Label = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$",
)]
SegmentNo = Annotated[str, StringConstraints(
    strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^/\x00]+$",
)]
ContractId = Annotated[str, StringConstraints(min_length=1, max_length=705)]
Money = Annotated[Decimal, Field(gt=0, max_digits=15, decimal_places=2, allow_inf_nan=False)]
Quantity = Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
Relationship = Literal["signing_customer", "affiliated_company", "other_third_party"]


class ContactInput(Input):
    name: Label
    effective_from: date
    effective_to: date | None = None

    @model_validator(mode="after")
    def validate_period(self) -> Self:
        if self.effective_to is not None and self.effective_to < self.effective_from:
            raise ValueError("联系人截止日不能早于生效日")
        return self


class PayerInput(Input):
    name: Label
    relationship: Relationship


class SegmentInput(Input):
    segment_no: SegmentNo
    planned_quantity: Annotated[Quantity, Field(gt=0)]


class SegmentProgress(Input):
    shipped_quantity: Quantity
    signed_quantity: Quantity
    signed_on: date | None = None
    evidence_reference: Reference | None = None


class InternalDates(Input):
    supplier_confirmed_date: date | None = None
    factory_expected_completion_date: date | None = None
    logistics_in_transit_date: date | None = None


class CommitmentChanges(InternalDates):
    payer: PayerInput | None = None
    priority: StrictBool | None = None

    @model_validator(mode="after")
    def validate_payer(self) -> Self:
        if "payer" in self.model_fields_set and self.payer is None:
            raise ValueError("付款主体不能为空")
        return self


class CommitmentInput(InternalDates):
    contract_id: ContractId
    sales_order_no: Label
    customer_promised_receipt_date: date
    priority: StrictBool | None = None
    payer: PayerInput
    contact: ContactInput
    segments: Annotated[list[SegmentInput], Field(min_length=1, max_length=100)]


class RescheduleInput(Input):
    reason: Literal["customer_requested"]
    new_customer_promised_receipt_date: date
    evidence_reference: Reference


class ReceiptInput(Input):
    bank_transaction_no: Label
    received_on: date
    received_amount: Money
    payer_name: Label
    payer_relationship: Relationship
    evidence_reference: Reference


class EvidenceUpdate(Input):
    evidence_reference: Reference


class AllocationInput(Input):
    contract_id: ContractId
    amount: Money


class ClaimInput(EvidenceUpdate):
    allocations: Annotated[list[AllocationInput], Field(min_length=1, max_length=100)]
