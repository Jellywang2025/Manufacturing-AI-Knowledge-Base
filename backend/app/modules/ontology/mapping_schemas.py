from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

type PathCode = Literal["direct", "framework", "make_to_order", "merged"]
type BindingKind = Literal["main", "detail", "bridge"]
type Name = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class MappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceRef(MappingInput):
    table_name: Name
    batch_id: int | None = Field(default=None, gt=0)
    sheet_name: str | None = Field(default=None, min_length=1, max_length=31)


class Binding(MappingInput):
    object: Name
    source: SourceRef
    kind: BindingKind
    fields: dict[Name, Name] = Field(max_length=64)
    declared_path: PathCode | None = None


class Join(MappingInput):
    from_table: Name
    from_column: Name
    to_table: Name
    to_column: Name
    path: Literal["framework", "make_to_order", "merged"] | None = None


class Draft(MappingInput):
    enabled_paths: list[PathCode] = Field(max_length=4)
    bindings: list[Binding] = Field(max_length=64)
    joins: list[Join] = Field(max_length=128)
    path_values: dict[PathCode, Name] = Field(default_factory=dict)


class FieldTemplate(BaseModel):
    code: str
    name: str


class ObjectTemplate(FieldTemplate):
    fields: list[FieldTemplate]
    kind: BindingKind = "main"
    supports_detail: bool = False


class Template(BaseModel):
    paths: list[FieldTemplate]
    objects: list[ObjectTemplate]


class BatchSource(BaseModel):
    batch_id: int
    filename: str | None
    sheet_name: str | None
    source_system: str
    datasource_id: int | None


class WarehouseSource(BaseModel):
    table_name: str
    columns: list[str]
    batches: list[BatchSource]
    excel_sources: list[BatchSource]


class Issue(BaseModel):
    message: str


class Coverage(BaseModel):
    mapped: int
    required: int


class Allocation(BaseModel):
    sales_order_no: str
    allocated_quantity: int | str


class WorkAllocation(BaseModel):
    work_order_no: str
    completed_quantity: int | str
    allocations: list[Allocation]
    unallocated_quantity: int | str
    unallocated_label: str = "待分配"


class Validation(BaseModel):
    valid: bool
    coverage: Coverage
    issues: list[Issue]
    allocation_preview: list[WorkAllocation]
    allocation_count: int
    allocation_page: int
    allocation_page_size: int
    yaml: str
