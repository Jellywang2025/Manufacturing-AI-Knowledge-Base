"""规则、提案与消息适配共用的服务边界。事务由最外层调用者提交。"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Protocol, Self

from fastapi import HTTPException
from pydantic import AwareDatetime, JsonValue, StrictBool, StringConstraints, model_validator
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    background_web_context,
    require_fresh_web_authority,
)
from app.modules.system.schemas import Id, Input, Label

type Risk = Literal["receivable", "commitment"]
type Provider = Literal["feishu", "dingtalk", "wecom"]
type Activation = Literal["activate", "decline", "return"]
type BindingCheck = Callable[[Session, PermissionContext], None]
type Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def fresh_actor(
    db: Session, initial: PermissionContext, permission: str, *, enterprise_only: bool = False,
) -> PermissionContext:
    """取得业务行锁后验证原会话并重建数据范围，调用方仍需复查对象与来源。"""
    workspace_id = initial.selected_workspace()
    actor = require_fresh_web_authority(db, initial, permission)
    current = background_web_context(
        db, workspace_id, actor.id, auth_version=initial.web_auth_version,
        role_limit=initial.role_ids,
    )
    if current.is_fde_admin != initial.is_fde_admin or (enterprise_only and current.is_fde_admin):
        raise HTTPException(403, "当前账号不能执行此操作")
    return replace(current, web_session_id=initial.web_session_id)


class ActivationCommand(Input):
    version: Id
    action: Activation
    reason: Reason | None = None


class ActivationCard(Input):
    workspace_id: Id
    asset_id: Id
    version: Id
    kind: Literal["rule", "guide"]
    object_type: str
    title: str
    summary: str
    status: str
    created_at: AwareDatetime


class GuideView(Input):
    asset_id: Id
    version: Id
    object_type: str
    title: str
    steps: list[dict[str, JsonValue]]


@dataclass(frozen=True)
class RiskFacts:
    workspace_id: int
    risk: Risk
    object_id: str
    fact_version: str
    metrics: dict[str, Decimal | bool | str]


@dataclass(frozen=True)
class RuleResult:
    source: Literal["exception", "factory", "industry", "none"]
    trigger: bool
    level: Literal["normal", "high"]
    asset_id: int | None = None
    version: int | None = None


class RuleAssetsPort(Protocol):
    def guides(
        self, db: Session, context: PermissionContext, object_type: str,
    ) -> list[GuideView]: ...

    def pending(
        self, db: Session, context: PermissionContext, *, limit: int, offset: int,
    ) -> tuple[list[ActivationCard], int]: ...

    def decide(
        self, db: Session, context: PermissionContext, asset_id: int, command: ActivationCommand,
    ) -> ActivationCard: ...

    def evaluate(self, db: Session, facts: RiskFacts, *, now: datetime) -> RuleResult: ...

    def grant_exception(
        self, db: Session, context: PermissionContext, facts: RiskFacts, *,
        proposal_id: int, expires_on: date, reason: str | None, propose_rule: bool,
    ) -> int: ...


class DecisionCommand(Input):
    version: Id
    fact_version: Label
    action: Literal["approve", "reject", "exception", "transfer", "snooze"]
    reason: Reason | None = None
    expires_on: date | None = None
    propose_rule: StrictBool = False
    target_user_id: Id | None = None
    remind_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        if self.action == "reject" and self.reason is None:
            raise ValueError("请填写驳回理由")
        if self.propose_rule and self.action != "exception":
            raise ValueError("只有本单特批可申请沉淀规则")
        for action, value in (
            ("exception", self.expires_on), ("transfer", self.target_user_id),
            ("snooze", self.remind_at),
        ):
            if (self.action == action) != (value is not None):
                raise ValueError("处置参数与动作不匹配")
        return self


class ProposalCard(Input):
    workspace_id: Id
    proposal_id: Id
    version: Id
    risk: Risk
    object_id: str
    fact_version: Label
    assignee_id: Id
    status: str
    level: str
    facts: dict[str, JsonValue]
    impact: dict[str, JsonValue]
    options: list[dict[str, JsonValue]]
    actions: list[str]


class DecisionReceipt(Input):
    proposal_id: Id
    version: Id
    status: str
    message: str
    event_id: str


class DecisionsPort(Protocol):
    def get(
        self, db: Session, context: PermissionContext, proposal_id: int,
    ) -> ProposalCard: ...

    def decide(
        self, db: Session, context: PermissionContext, proposal_id: int, command: DecisionCommand,
        *, channel: Literal["web", "assistant", "im"], check_binding: BindingCheck | None = None,
    ) -> DecisionReceipt: ...


@dataclass(frozen=True)
class Notification:
    event_id: str
    workspace_id: int
    proposal_id: int
    version: int
    recipient_id: int
    kind: Literal["created", "reminder", "escalated", "transferred", "decided"]


class NotificationPort(Protocol):
    def notify(self, notice: Notification) -> None: ...
