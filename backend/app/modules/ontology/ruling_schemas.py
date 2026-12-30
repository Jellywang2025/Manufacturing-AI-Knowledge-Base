from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_serializer

from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from otc_domain_pack.delivery import DELIVERY_CODE, DeliveryCode, Method

type SnapshotMode = Literal["published", "recalculated"]

class RulingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PositionInput(RulingInput):
    department_id: Id
    method: Method


class CardInput(RulingInput):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    metric_code: DeliveryCode
    owner_user_id: Id
    mapping_version_id: Id
    batch_id: Id
    positions: list[PositionInput] = Field(min_length=2, max_length=2)


class VersionInput(RulingInput):
    method: Method
    effective_on: date
    first_confirmation_only: StrictBool = False


class SnapshotInput(RulingInput):
    business_date: date
    mode: SnapshotMode = "published"
    method: Method | None = None


class Owner(BaseModel):
    user_id: int
    username: str


class DepartmentOption(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class BatchOption(BaseModel):
    batch_id: int
    mapping_version_id: int
    source_system: str
    filename: str | None
    sheet_name: str | None
    created_at: datetime

    @field_serializer("created_at", when_used="json")
    def utc_created_at(self, value: datetime) -> datetime:
        return as_utc(value)


class CreationOptions(BaseModel):
    owners: list[Owner]
    departments: list[DepartmentOption]
    sources: list[BatchOption]


class Provenance(BatchOption):
    raw_doc_nos: list[str]


class Comparison(BaseModel):
    department_name: str
    method: Method
    definition: str
    value: Decimal
    unit: Literal["件"] = "件"


class CardSummary(BaseModel):
    id: int
    name: str
    metric_code: DeliveryCode = DELIVERY_CODE
    owner: Owner


class CardDetails(CardSummary):
    provenance: Provenance
    comparison: list[Comparison]


class Confirmation(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    effective_on: date
    confirmed_by: int
    confirmed_by_name: str
    confirmed_at: datetime

    @field_serializer("confirmed_at", when_used="json")
    def utc_confirmed_at(self, value: datetime) -> datetime:
        return as_utc(value)


class VersionView(Confirmation):
    id: int
    version: int
    method: Method
    definition: str


class MethodLog(Confirmation):
    field: Literal["method"] = "method"
    old_value: str | None
    new_value: str


class SnapshotView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    business_date: date
    version_id: int
    mode: SnapshotMode
    method: Method
    definition: str
    value: Decimal
    unit: Literal["件"] = "件"
