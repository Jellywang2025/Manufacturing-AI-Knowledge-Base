"""业务对象和单对象表单的可移植声明。"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ontology_core.registry import Capability, CapabilityRegistry, DomainPack
from ontology_core.schema import FieldTemplate, ObjectTemplate, Template

type ObjectCode = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
type Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$")]
type FlatValue = str | int | None


class Attribute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: ObjectCode
    name: Title
    kind: Literal["text", "number", "date", "enum"] = "text"
    required: bool = False
    options: tuple[Title, ...] = Field(default=(), max_length=60)

    @model_validator(mode="after")
    def validate_options(self) -> "Attribute":
        if (self.kind == "enum") != bool(self.options) or len(self.options) != len(set(self.options)):
            raise ValueError("枚举属性须设置不重复的选项，其他属性不能设置选项")
        return self


class Relation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: ObjectCode
    name: Title
    target: ObjectCode


class ObjectDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Title
    fields: tuple[Attribute, ...] = Field(max_length=100)
    relations: tuple[Relation, ...] = Field(default=(), max_length=200)
    capabilities: tuple[Capability, ...] = Field(default=(), max_length=5)
    form_fields: tuple[ObjectCode, ...] = Field(default=(), max_length=100)

    @model_validator(mode="after")
    def validate_definition(self) -> "ObjectDefinition":
        fields = {item.code for item in self.fields}
        if len(fields) != len(self.fields) or len({item.code for item in self.relations}) != len(self.relations):
            raise ValueError("属性和关系各自使用唯一编号")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise ValueError("同一对象不得重复挂载能力")
        if not set(self.form_fields) <= fields or len(set(self.form_fields)) != len(self.form_fields):
            raise ValueError("表单仅可使用当前对象的属性，且每项只配置一次")
        if self.form_fields and Capability.Supplementable not in self.capabilities:
            raise ValueError("启用表单需挂载可补录能力")
        return self

    def register(self, registry: CapabilityRegistry, pack: str, version: str, code: str) -> None:
        fields = [FieldTemplate(code=item.code, name=item.name) for item in self.fields]
        registry.register(DomainPack(
            pack, version, Template(paths=[], objects=[ObjectTemplate(code=code, name=self.name, fields=fields)]),
            {code: self.capabilities},
        ))

    def validate_form(self, values: dict[str, FlatValue]) -> dict[str, str | None]:
        if not self.form_fields or not values.keys() <= set(self.form_fields):
            raise ValueError("请仅填写当前表单已配置的属性")
        attributes = {item.code: item for item in self.fields}
        return {code: _field_value(attributes[code], values.get(code)) for code in self.form_fields}


def _field_value(field: Attribute, value: FlatValue) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if field.required:
            raise ValueError(f"请填写{field.name}")
        return None
    if field.kind == "number":
        try:
            number = Decimal(value)
        except InvalidOperation:
            raise ValueError(f"{field.name}须填写数字") from None
        if not number.is_finite() or abs(number.adjusted()) > 24 or len(number.as_tuple().digits) > 24:
            raise ValueError(f"{field.name}须填写有效数字（最多 24 位）")
        return format(number, "f")
    if not isinstance(value, str) or len(value) > 2000 or "\x00" in value:
        raise ValueError(f"{field.name}须填写有效文本")
    if field.kind == "date":
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{field.name}须填写有效日期") from None
        if parsed.isoformat() != value:
            raise ValueError(f"{field.name}须使用年-月-日格式")
    if field.kind == "enum" and value not in field.options:
        raise ValueError(f"请选择{field.name}的有效选项")
    return value
