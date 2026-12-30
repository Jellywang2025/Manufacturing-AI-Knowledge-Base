from datetime import date, datetime

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import case, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.decision_ports import Reason, RiskFacts, fresh_actor
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.rule_assets.access import ACTIVATE, DECIDE, exception_scope, require_decider
from app.modules.rule_assets.evaluation import evaluate_with_content
from app.modules.rule_assets.lifecycle import actor_id, stage_asset
from app.modules.rule_assets.models import OrderException
from app.modules.rule_assets.rules import DEFAULTS
from app.modules.rule_assets.schemas import NewAsset, RuleContent
from app.modules.system.audit import audit
from app.modules.system.models import as_utc, utc_now
from app.modules.system.schemas import Input


class ExceptionReason(Input):
    reason: Reason | None


def business_day(now: datetime) -> date:
    return as_utc(now).astimezone(BUSINESS_TZ).date()


def mark_exception_change(db: Session, row: OrderException) -> None:
    db.info.setdefault("harness_rule_changes", set()).add((row.workspace_id, row.risk, row.object_id))


def exception_status(day: date):
    return case(
        (OrderException.revoked_at.is_not(None), literal("revoked")),
        (OrderException.expires_on < day, literal("expired")),
        else_=literal("active"),
    )


def read_exception(
    db: Session, context: PermissionContext, identifier: int, *, lock: bool = False,
) -> OrderException:
    query = select(OrderException).where(OrderException.id == identifier, *exception_scope(context))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row is None:
        raise HTTPException(404, "未找到可访问的本单特批")
    return row


def revoke_exception(db: Session, context: PermissionContext, identifier: int) -> OrderException:
    require_decider(context)
    row = read_exception(db, context, identifier, lock=True)
    current = fresh_actor(db, context, ACTIVATE, enterprise_only=True)
    require_decider(current)
    row = read_exception(db, current, identifier)
    now = utc_now()
    if row.revoked_at is not None or row.expires_on < business_day(now):
        raise HTTPException(409, "该特批已失效，请刷新后查看")
    row.revoked_at, row.revoked_by = now, actor_id(current)
    mark_exception_change(db, row)
    audit(db, actor_id(current), row.workspace_id, "rule.exception.revoke", row.id)
    return row


def grant_exception(
    db: Session, context: PermissionContext, facts: RiskFacts, *, proposal_id: int, expires_on: date,
    reason: str | None, propose_rule: bool,
) -> int:
    # 调用方在提案锁及原单锁内已经重读事实。此处只使用该可信快照，继续复核授权和规则。
    workspace = context.selected_workspace()
    if facts.workspace_id != workspace:
        raise HTTPException(404, "未找到可访问的提案原单")
    if context.is_fde_admin or not context.allows(DECIDE):
        raise HTTPException(403, "此操作需要企业提案决策权限")
    lookup = select(OrderException).where(
        OrderException.workspace_id == workspace, OrderException.proposal_id == proposal_id,
    ).with_for_update().execution_options(populate_existing=True)
    existing = db.scalar(lookup)
    current = fresh_actor(db, context, DECIDE, enterprise_only=True)
    actor = actor_id(current)
    try:
        reason = ExceptionReason(reason=reason).reason
    except ValidationError as error:
        raise HTTPException(422, "特批理由格式不正确") from error
    if reason and "\x00" in reason:
        raise HTTPException(422, "特批理由格式不正确")

    def replay(previous: OrderException) -> int:
        if (
            (previous.actor_id, previous.risk, previous.object_id, previous.fact_version) !=
            (actor, facts.risk, facts.object_id, facts.fact_version)
            or previous.expires_on != expires_on or previous.reason != reason
            or bool(previous.proposed_asset_id) != propose_rule
        ):
            raise HTTPException(409, "该提案已登记特批")
        return previous.id

    if existing is not None:
        return replay(existing)
    now = utc_now()
    if expires_on < business_day(now):
        raise HTTPException(422, "特批到期日不能早于今日")
    rule, content = evaluate_with_content(db, facts, now=now)
    if not rule.trigger or content is None:
        raise HTTPException(409, "当前规则已变化，请重算后处理")

    row = OrderException(
        workspace_id=workspace, proposal_id=proposal_id, risk=facts.risk, object_id=facts.object_id,
        fact_version=facts.fact_version, expires_on=expires_on, reason=reason, actor_id=actor,
        created_at=now,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        previous = db.scalar(lookup)
        if previous is None:
            raise
        return replay(previous)
    if propose_rule:
        row.proposed_asset_id = propose(db, workspace, actor, facts, content, now)
    audit(db, actor, workspace, "rule.exception.grant", row.id)
    mark_exception_change(db, row)
    return row.id


def propose(
    db: Session, workspace: int, actor: int, facts: RiskFacts, content: RuleContent, now: datetime,
) -> int:
    label = DEFAULTS[facts.risk].title
    form = NewAsset(
        kind="rule", object_type=facts.risk, title=f"{label} · 特批后申请复核",
        summary="来自本单特批的通用规则申请，沿用触发时的条件和动作。需调整通用约束时，请退回 FDE 微调。",
        content=content,
    )
    return stage_asset(db, workspace, actor, form, now, status="pending").id
