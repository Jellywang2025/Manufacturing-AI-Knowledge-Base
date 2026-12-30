from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StringConstraints, model_validator

from app.modules.fde_checklist.templates import Stage, ToolPath
from app.modules.margin.schemas import Rate
from app.modules.rule_assets.schemas import NewAsset
from app.modules.system.models import DataScope
from app.modules.system.schemas import Code as RoleCode
from app.modules.system.schemas import Id, Input
from app.spec07_ports import ConnectorDefinition, JsonObject, Revenue
from ontology_core.metrics import MetricSpec
from ontology_core.objects import ObjectCode, ObjectDefinition

type Section = Literal["industry", "ontology", "metrics", "rules", "guides", "milestones", "roles"]
type Code = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,79}$")]
type RoleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
SECTIONS = ("industry", "ontology", "metrics", "rules", "guides", "milestones", "roles")
PERMISSION = "transfer:manage"


class RoleTemplate(Input):
    code: RoleCode
    name: RoleName
    data_scope: DataScope
    permissions: list[Annotated[str, StringConstraints(min_length=1, max_length=120)]] = Field(max_length=200)
    active: StrictBool = True


class Industry(Input):
    code: Literal["otc", "margin"]
    version: Literal["1", "1.0.0"]


class IndustryConfig(Input):
    packs: list[Industry]
    connectors: list[ConnectorDefinition]


class OntologyTemplate(ObjectDefinition):
    code: ObjectCode
    active: bool = True
    needs_local_review: Literal[True] | None = None


class MetricTemplate(MetricSpec):
    needs_local_review: Literal[True] | None = None


class RuleTemplate(NewAsset):
    code: Code
    needs_local_review: Literal[True] | None = None


class Milestone(Input):
    code: Code
    stage: Stage
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
    guide: Annotated[str, StringConstraints(strip_whitespace=True, max_length=10000)] = ""
    tool: ToolPath | None
    sort_order: int = Field(ge=0, le=2_147_483_647)
    needs_local_review: Literal[True] | None = None


class MarginPolicyTemplate(Input):
    code: Literal["order_margin_policy"] = "order_margin_policy"
    basis: Revenue
    include_expedite: StrictBool
    redline: Rate


class Sections(Input):
    industry: IndustryConfig | None = None
    ontology: list[OntologyTemplate] | None = None
    metrics: list[MetricTemplate | MarginPolicyTemplate] | None = None
    rules: list[RuleTemplate] | None = None
    guides: list[RuleTemplate] | None = None
    milestones: list[Milestone] | None = None
    roles: list[RoleTemplate] | None = None

    @model_validator(mode="after")
    def validate_sections(self) -> Self:
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("至少应提供一个有效配置段")
        if any(row.kind != kind for kind, group in (("rule", self.rules), ("guide", self.guides))
               for row in group or ()):
            raise ValueError("规则与指导书类型不匹配")
        return self


class Package(Input):
    schema_version: Literal[1]
    sections: Sections


class ExportCommand(Input):
    sections: list[Section] = Field(min_length=1, max_length=len(SECTIONS))


class ApplyCommand(Input):
    version: Id


type ReviewSection = Literal["ontology", "metrics", "guides", "milestones"]


class ReviewPlan(Input):
    target_id: Id
    fields: dict[ObjectCode, ObjectCode] = Field(default_factory=dict, max_length=100)
    relations: dict[ObjectCode, ObjectCode] = Field(default_factory=dict, max_length=200)
    candidate: ObjectCode | None = None


class ReviewBind(ReviewPlan):
    revision: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    review_version: Id


class ConnectorBind(Input):
    target_code: Code


class Change(Input):
    section: Section
    code: str
    action: Literal["add", "conflict"]
    needs_local_review: bool = False


class Receipt(Input):
    id: Id
    version: Id
    status: str


class Preview(Receipt):
    changes: list[Change]
    conflicts: list[Change]


class HistoryEntry(Receipt):
    kind: Literal["export", "preview"]
    sections: list[Section]
    actor_id: Id
    created_at: datetime
    updated_at: datetime


class HistoryDetail(HistoryEntry, Preview):
    diff: list[JsonObject]
