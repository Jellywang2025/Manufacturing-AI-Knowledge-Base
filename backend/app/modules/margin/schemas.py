from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import Field, StrictBool, StringConstraints, field_validator

from app.modules.system.schemas import Id, Input, Label
from app.spec07_ports import JsonObject, Revenue
from margin_domain_pack import DEFAULT_REDLINE

READ = "margin:read"
WRITE = "margin:write"
DECIDE = "margin:decide"

type Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
type SignedMoney = Annotated[Decimal, Field(max_digits=14, decimal_places=2)]
type Rate = Annotated[Decimal, Field(ge=0, le=1, max_digits=7, decimal_places=6)]


def decimal_text(value: object) -> object:
    if not isinstance(value, str):
        raise ValueError("金额和比例须使用十进制文本")  # noqa: TRY004 - Pydantic translates this to 422.
    return value


class PolicyView(Input):
    version: Id = 1
    basis: Revenue = "contract"
    include_expedite: StrictBool = True
    redline: Rate = Decimal(DEFAULT_REDLINE)


class PolicyCommand(Input):
    version: Id
    basis: Revenue
    include_expedite: StrictBool
    redline: Rate

    _decimal_text = field_validator("redline", mode="before")(decimal_text)


class CostCommand(Input):
    fact_version: Label
    cost: Money | None
    expedite: Money
    freight: Money
    discount: Money
    red_aligned: StrictBool
    region: Label | None = None
    evidence: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]

    @field_validator("cost", "expedite", "freight", "discount", mode="before")
    @classmethod
    def money_text(cls, value: object) -> object:
        return None if value is None else decimal_text(value)


class RevenueSourceCommand(Input):
    mapping_id: Id
    basis: Revenue
    table_name: Label
    amount_field: Label
    red_reference_field: Label | None = None
    revision: int = Field(ge=0, le=2_147_483_647)
    reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class SnapshotCommand(Input):
    period: date
    fact_version: Label
    book_version: Label | None = None
    contract: SignedMoney | None
    invoice: SignedMoney | None
    received: SignedMoney | None
    cost: Money | None
    expedite: Money
    freight: Money
    discount: Money
    red_aligned: StrictBool
    region: Label | None = None
    evidence: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]

    @field_validator("contract", "invoice", "received", "cost", "expedite", "freight", "discount", mode="before")
    @classmethod
    def money_text(cls, value: object) -> object:
        return None if value is None else decimal_text(value)


class HistoryView(Input):
    id: Id
    order_no: str | None
    status: str
    actor_id: Id | None
    before: JsonObject | None
    after: JsonObject
    created_at: datetime
