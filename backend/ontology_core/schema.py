from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

type BindingKind = Literal["main", "detail", "bridge"]
type Name = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class MappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceRef(MappingInput):
    table_name: Name
    batch_id: int | None = Field(default=None, gt=0)
    sheet_name: str | None = Field(default=None, min_length=1, max_length=31)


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
