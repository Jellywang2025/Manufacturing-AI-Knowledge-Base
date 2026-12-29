from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, field_validator, model_validator

from app.decision_ports import Risk
from app.modules.system.schemas import Id, Input, Label

type Kind = Literal["rule", "guide"]
type Metric = Literal["amount_due", "days_overdue", "priority", "days_late", "promise_invalid"]
type Operator = Literal["eq", "ne", "gt", "gte", "lt", "lte"]

METRICS: dict[Risk, frozenset[Metric]] = {
    "receivable": frozenset({"amount_due", "days_overdue"}),
    "commitment": frozenset({"priority", "days_late", "promise_invalid"}),
}
FLAGS = frozenset({"priority", "promise_invalid"})


class Condition(Input):
    metric: Metric
    operator: Operator
    threshold: StrictBool | Annotated[Decimal, Field(max_digits=22, decimal_places=6, allow_inf_nan=False)]

    @model_validator(mode="after")
    def compatible_threshold(self) -> Self:
        if self.metric in FLAGS:
            if not isinstance(self.threshold, bool) or self.operator not in {"eq", "ne"}:
                raise ValueError("是非指标仅支持等于或不等于，阈值须为布尔值")
        elif not isinstance(self.threshold, Decimal):
            raise ValueError("金额和天数指标的阈值须为数字")
        return self


type Conditions = Annotated[list[Condition], Field(min_length=1, max_length=12)]


class RuleContent(Input):
    groups: list[Conditions] = Field(min_length=1, max_length=8)
    action: Literal["trigger", "observe"] = "trigger"
    level: Literal["normal", "high"] = "high"


class GuideStep(Input):
    phase: Literal["query", "diagnose", "advise"]
    title: Label
    instruction: Annotated[str, Field(min_length=1, max_length=2000)]
    skill_template: Annotated[str, Field(min_length=1, max_length=2000)]


class GuideContent(Input):
    steps: list[GuideStep] = Field(min_length=3, max_length=24)

    @model_validator(mode="after")
    def ordered_steps(self) -> Self:
        phases = [step.phase for step in self.steps]
        order = {"query": 0, "diagnose": 1, "advise": 2}
        if set(phases) != order.keys() or phases != sorted(phases, key=order.__getitem__):
            raise ValueError("指导书须按问数、问因、问策顺序填写，三阶段均须有步骤")
        if any(not step.instruction.strip() or not step.skill_template.strip() for step in self.steps):
            raise ValueError("请填写步骤说明及技能模板")
        return self


class AssetFields(Input):
    title: Label
    summary: Annotated[str, Field(min_length=1, max_length=500)]
    content: RuleContent | GuideContent

    @field_validator("title", "summary")
    @classmethod
    def valid_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("名称和摘要须为有效文本")
        return value.strip()


class NewAsset(AssetFields):
    kind: Kind
    object_type: Risk

    @model_validator(mode="after")
    def compatible_content(self) -> Self:
        validate_content(self.kind, self.object_type, self.content)
        return self


class VersionCommand(Input):
    version: Id


class DisableCommand(VersionCommand):
    expected_status: Literal["draft", "pending", "returned", "declined", "active"] | None = None


class EditAsset(AssetFields, VersionCommand):
    pass


def validate_content(kind: Kind, object_type: Risk, content: RuleContent | GuideContent) -> None:
    if isinstance(content, RuleContent) and kind == "rule":
        if any(clause.metric not in METRICS[object_type] for group in content.groups for clause in group):
            raise ValueError("规则引用了目标对象未登记的指标")
    elif not isinstance(content, GuideContent) or kind != "guide":
        raise ValueError("内容与资产类型不匹配")
