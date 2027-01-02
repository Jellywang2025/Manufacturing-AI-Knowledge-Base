"""受控动作、行业包、透明查证和人工拍板共用的边界。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Protocol

from pydantic import Field, JsonValue, StrictBool, StringConstraints
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.policy import PermissionContext
from app.modules.system.schemas import Id, Input, Label

type StopKind = Literal["external", "margin", "assistant"]
type Revenue = Literal["contract", "invoice", "received"]
type JsonObject = dict[str, JsonValue]
type Recheck = Callable[[Session], PermissionContext]
type Key = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ConnectorDefinition(Input):
    """只允许发布模板字段名与类型，不含地址、实际字段值、授权与运行记录。"""

    kind: Label
    code: Label
    version: Id
    fields: dict[Label, Literal["text", "number", "date", "boolean"]]


@dataclass(frozen=True)
class Echo:
    record_id: str
    fingerprint: str
    modified_at: int
    fields: Mapping[str, JsonValue]


class ActionsPort(Protocol):
    def template_fields(
        self, db: Session, context: PermissionContext,
    ) -> dict[str, dict[str, Literal["text", "number", "date", "boolean"]]]: ...

    def bound(
        self, db: Session, workspace_id: int, datasource_id: int, datasource_version: int,
    ) -> bool: ...

    def definitions(
        self, db: Session, context: PermissionContext,
    ) -> list[ConnectorDefinition]: ...

    def echoes(
        self, db: Session, workspace_id: int, datasource_id: int, datasource_version: int,
        record_ids: set[str],
    ) -> list[Echo]: ...


class MarginQuery(Input):
    metric: Literal["margin", "margin_rate", "margin_change"] = "margin"
    order_no: Label | None = None
    region: Label | None = None
    period: date | None = None
    basis: Revenue | None = None
    include_expedite: StrictBool | None = None
    policy_version: Id | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class MarginRow(Input):
    order_no: Label
    status: Literal["valid", "missing_basis"]
    fact_version: Label
    policy_version: Id
    basis: Revenue
    include_expedite: StrictBool
    revenue: Decimal | None
    cost: Decimal | None
    expedite: Decimal
    freight: Decimal
    discount: Decimal
    margin: Decimal | None
    margin_rate: Decimal | None
    reasons: list[str]
    evidence: list[JsonObject]
    proposal_id: Id | None = None


class MarginResult(Input):
    items: list[MarginRow]
    total: int
    limit: int
    offset: int
    valid_count: int
    missing_count: int
    margin: Decimal | None
    margin_rate: Decimal | None
    breakdown: list[JsonObject]
    evidence: list[JsonObject]
    policy_version: Id


class MarginPort(Protocol):
    def query(
        self, db: Session, context: PermissionContext, query: MarginQuery,
    ) -> MarginResult: ...


@dataclass(frozen=True)
class StopFacts:
    """仅由服务端按原单装载，版本涵盖有效来源、策略和拟议动作。"""

    fact_version: str
    label: str
    facts: JsonObject
    impact: JsonObject
    suggestion: str


class StopSource(Protocol):
    def visible(
        self, context: PermissionContext, object_id: ColumnElement[str], *, db: Session | None = None,
    ) -> ColumnElement[bool]: ...

    def load(
        self, db: Session, context: PermissionContext, object_id: str, *, lock: bool,
    ) -> StopFacts | None: ...

    def decided(
        self, db: Session, context: PermissionContext, object_id: str, proposal_id: int,
        *, approved: bool, fact_version: str,
    ) -> None: ...


@dataclass(frozen=True)
class StopRef:
    proposal_id: int
    version: int
    fact_version: str
    status: str


class StopPort(Protocol):
    def open(
        self, db: Session, workspace_id: int, kind: StopKind, object_id: str, *,
        fact_version: str, recheck: Recheck | None = None,
    ) -> StopRef: ...

    def retire(self, db: Session, workspace_id: int, kind: StopKind, object_id: str) -> None: ...


class ExploreInput(Input):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    space_id: Id | None = None
    business_date: date | None = None
    follow_up: Label | None = None


class DraftInput(Input):
    action: Literal["pause_shipment", "mark_high_risk"]
    order_no: Label
    fact_version: Label
    idempotency_key: Key


class ExplorationPort(Protocol):
    async def prepare(
        self, context: PermissionContext, form: ExploreInput | MarginQuery | DraftInput,
        *, recheck: Recheck, deadline: float | None = None,
    ) -> Callable[[Session], JsonObject]:
        """外部 I/O 在准备阶段完成。返回函数在授权重检后交付，事务由调用方提交。"""
        ...
