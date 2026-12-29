from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MetricCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    label: str
    expression: str


class MetricSpec(BaseModel):
    """版本化指标声明。表达式以结构定义解释，内核声明阶段不求值。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    version: int = Field(ge=1)
    label: str
    object_code: str
    unit: str
    candidates: tuple[MetricCandidate, ...] = Field(min_length=1)
    dimensions: tuple[str, ...] = ()
    tax_basis: Literal["not_applicable", "tax_inclusive", "tax_exclusive"] = "not_applicable"
    deduplicate_by: tuple[str, ...] = ()
    evidence_fields: tuple[str, ...] = ()
    missing_value: Literal["unavailable", "reject"] = "unavailable"
