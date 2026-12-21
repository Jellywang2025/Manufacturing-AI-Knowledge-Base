from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from app.modules.system.models import as_utc

type DimensionCode = Literal[
    "completeness", "consistency", "timeliness", "accuracy", "uniqueness", "alignment"
]
type FileFormat = Literal["csv", "xlsx"]
type GapType = Literal["missing_receipt_date", "missing_production_allocation", "custom"]
type GapStatus = Literal["OPEN", "IN_PROGRESS", "RESOLVED"]
type TextWithoutNull = Annotated[str, StringConstraints(pattern=r"^[^\x00]*$")]
type Title = Annotated[
    TextWithoutNull, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
type Detail = Annotated[
    TextWithoutNull, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]
type Owner = Annotated[
    TextWithoutNull, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]


class DimensionResult(BaseModel):
    code: DimensionCode
    name: str
    pass_rate: float
    total_count: int
    issue_count: int


class IssueDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    dimension: DimensionCode
    table_name: str
    raw_doc_no: str
    field_name: str
    issue_type: str
    plain_summary: str


class IssueView(IssueDetail):
    id: int


class QualitySummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    workspace_id: int
    overall_score: float
    alignment_rate: float
    dimensions: list[DimensionResult]
    created_at: datetime

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> datetime:
        return as_utc(value)


class QualityView(QualitySummary):
    issues: list[IssueView]


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selected_option: str = Field(min_length=1, max_length=160)
    business_note: TextWithoutNull | None = Field(default=None, max_length=2000)


class ReconciliationView(BaseModel):
    id: int
    run_id: int
    table_name: str
    raw_doc_no: str
    issue_type: str
    question: str
    options: list[str]
    status: str
    selected_option: str | None
    business_note: str | None


class GapInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title
    gap_type: GapType
    affected_scope: Detail
    degradation_strategy: Detail
    owner_name: Owner
    target_table: str | None = Field(default=None, max_length=128)
    target_field: str | None = Field(default=None, max_length=128)


class GapPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title | None = None
    affected_scope: Detail | None = None
    degradation_strategy: Detail | None = None
    owner_name: Owner | None = None
    status: GapStatus | None = None
    target_table: str | None = Field(default=None, max_length=128)
    target_field: str | None = Field(default=None, max_length=128)


class GapView(GapInput):
    id: int
    workspace_id: int
    status: GapStatus
    supplement_row_count: int
    supplement_table: str | None


class GapAtCheck(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    gap_type: GapType
    title: str
    owner_name: str
    target_table: str | None
    target_field: str | None


class CustomAtCheck(BaseModel):
    table_name: str
    field_name: str
    batches: dict[str, list[int]]
