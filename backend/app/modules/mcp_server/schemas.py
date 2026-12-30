from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.modules.ingestion.quality_schemas import GapType
from app.modules.system.schemas import Id

PUBLISH = "mcp:publish"
PERMISSIONS = {PUBLISH: "发布企业 MCP 服务"}

TOOL_LABELS = {
    "query_orders": "订单跟进",
    "query_receivables": "回款催收",
    "query_metrics": "经营指标",
    "search_documents": "企业资料检索",
    "analyze_otc": "场景归因",
    "explore_business": "经营查证",
    "query_margin": "授权订单毛利",
    "draft_stop": "创建待人工确认的 STOP 提案",
}
REFUSED_TOOLS = frozenset({"fde_checklist_update", "supplement_settlement"})
TOOL_AUDIT_ACTIONS = tuple(
    f"mcp.call.{tool}.{result}"
    for tool in sorted(TOOL_LABELS.keys() | REFUSED_TOOLS | {"unknown"})
    for result in ("allowed", "denied", "cancelled", "aborted")
)

type Status = Literal["red", "yellow", "green"]
type Scene = Literal["fulfillment", "receivables"]


class Finding(BaseModel):
    code: str
    message: str


class Warning(Finding):
    limitation: str


class GapBasis(BaseModel):
    id: int
    title: str
    affected_scope: str
    degradation_strategy: str


class ToolStatus(BaseModel):
    name: str
    label: str
    status: Status


class ReceiptRepairFact(BaseModel):
    ref: str
    sales_order_no: str
    shipment_no: str


class AllocationRepairFact(BaseModel):
    ref: str
    work_order_no: str


class RepairGroup(BaseModel):
    code: GapType
    gap_ids: list[int]
    facts: list[ReceiptRepairFact | AllocationRepairFact]


class Readiness(BaseModel):
    status: Status
    published: bool
    enabled: bool
    blockers: list[Finding]
    warnings: list[Warning]
    tools: list[ToolStatus]
    warning_revision: str | None
    gap_basis: list[GapBasis]
    repair_targets: list[RepairGroup] = Field(
        default_factory=list, exclude_if=lambda targets: not targets
    )


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PublicationInput(ToolInput):
    published: Annotated[bool, Field(strict=True)]
    confirm_warnings: Annotated[bool, Field(strict=True)] = False
    warning_revision: Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{64})?$")] | None = (
        None
    )


class SearchInput(ToolInput):
    space_id: Id
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class AnalysisInput(ToolInput):
    scene: Scene
    business_date: date
