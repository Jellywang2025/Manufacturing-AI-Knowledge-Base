from typing import Literal

from pydantic import BaseModel, Field

from ontology_core.schema import BindingKind, MappingInput, Name, SourceRef

type PathCode = Literal["direct", "framework", "make_to_order", "merged"]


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
