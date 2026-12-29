from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

type Code = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
type Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120, pattern=r"^[^\x00]+$")]


class MetricCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Code
    label: Label
    expression: str = Field(min_length=1, max_length=256)


class MetricSpec(BaseModel):
    """版本化指标声明。聚合规则经白名单编译后才对事实求值。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Code
    version: int = Field(ge=1, le=2_147_483_647)
    label: Label
    object_code: Code
    unit: Label
    candidates: tuple[MetricCandidate, ...] = Field(min_length=1, max_length=20)
    dimensions: tuple[Code, ...] = Field(default=(), max_length=20)
    tax_basis: Literal["not_applicable", "tax_inclusive", "tax_exclusive"] = "not_applicable"
    deduplicate_by: tuple[Code, ...] = Field(default=(), max_length=12)
    evidence_fields: tuple[Code, ...] = Field(default=(), max_length=12)
    missing_value: Literal["unavailable", "reject"] = "unavailable"
