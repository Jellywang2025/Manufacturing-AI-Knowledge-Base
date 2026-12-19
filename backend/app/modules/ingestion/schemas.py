from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    computed_field,
    field_serializer,
)

from app.modules.system.models import as_utc

type Role = Literal["sales", "production", "warehouse", "finance"]
type DbType = Literal["postgresql", "sqlite", "mssql", "mysql", "oracle", "feishu_bitable"]
type CellValue = str | int | float | None
type Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
type ShortText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]


class CdeField(BaseModel):
    field_code: str
    field_name: str


class CdeItem(BaseModel):
    role: Role
    table_code: str
    table_name: str
    required_fields: list[CdeField]
    sample_rows: list[dict[str, CellValue]]
    masking_boundary: str
    plain_guide: str


class UploadSheet(BaseModel):
    sheet_name: str | None
    columns: list[str]


class UploadPreview(BaseModel):
    sheets: list[UploadSheet]


class DatasourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: Label
    source_system: Label
    db_type: DbType
    connection_uri: SecretStr = Field(min_length=1, max_length=2048)
    password: SecretStr | None = Field(default=None, max_length=256)
    connector_config: BitableOptions | None = None


class BitableOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    modified_field: ShortText
    fingerprint_field: ShortText
    source_fingerprint: ShortText


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, min_length=1, max_length=24_000)
    target_table: ShortText
    doc_no_column: ShortText | None = None
    incremental_column: ShortText | None = None


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool
    interval_seconds: int = Field(ge=1, le=31 * 86_400)
    sync: SyncInput


class ScheduleView(ScheduleInput):
    version: int
    next_run_at: datetime | None
    last_run_status: str | None
    last_batch_id: int | None


class DatasourceView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(exclude=True)
    name: str
    source_system: str
    db_type: DbType
    password_masked: str
    connector_config: BitableOptions | None = None

    @computed_field
    def datasource_id(self) -> int:
        return self.id


class BatchView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int = Field(exclude=True)
    datasource_id: int | None
    source_system: str
    target_table: str
    row_count: int
    status: str
    storage_key: str | None
    filename: str | None
    sheet_name: str | None
    retry_of_batch_id: int | None = None
    created_at: datetime

    @computed_field
    def batch_id(self) -> int:
        return self.id

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> datetime:
        return as_utc(value)
