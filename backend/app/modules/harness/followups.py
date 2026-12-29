"""批准结果交付给能访问原单的岗位，同一事件只接单一次。"""

from datetime import datetime
from typing import cast
from urllib.parse import urlencode

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    background_web_context,
    current_web_operation_condition,
)
from app.decision_ports import Risk, fresh_actor
from app.modules.harness import facts
from app.modules.harness.events import insert_for, lock_publication, utc
from app.modules.harness.models import Followup, Outbox, Proposal
from app.modules.harness.service import DECIDE
from app.modules.ingestion.quality_values import BUSINESS_TZ
from app.modules.otc.access import COMMITMENT_READ
from app.modules.system.audit import audit
from app.modules.system.models import Role, RolePermission, User, UserRole

OPERATIONS = {"receivable": "analytics:overview:read", "commitment": COMMITMENT_READ}
TITLES = {"receivable": "跟进回款并核对到账凭证", "commitment": "跟进交付并核对分段签收"}


def may_read(db: Session, row: Proposal, context: PermissionContext, now: datetime) -> bool:
    today = now.astimezone(BUSINESS_TZ).date()
    if not context.allows(OPERATIONS[row.risk]):
        return False
    if row.risk == "receivable":
        return bool(facts.contracts(db, context, today, {row.object_id}, permission=OPERATIONS[row.risk]))
    return facts.visible(db, context, cast(Risk, row.risk), row.object_id, today)


def can_reassign(db: Session, row: Proposal, context: PermissionContext, now: datetime) -> bool:
    risk = cast(Risk, row.risk)
    return (
        context.allows(DECIDE) and bool(db.scalar(select(
            current_web_operation_condition(context, DECIDE)
            & current_web_operation_condition(context, facts.SOURCE_PERMISSIONS[risk]),
        )))
        and facts.visible(db, context, risk, row.object_id, now.astimezone(BUSINESS_TZ).date())
    )


def eligible_recipient(db: Session, row: Proposal, identifier: int | None, now: datetime) -> bool:
    if identifier is None:
        return False
    try:
        recipient = background_web_context(db, row.workspace_id, identifier)
    except HTTPException as error:
        if error.status_code not in (401, 403):
            raise
        return False
    return not recipient.is_fde_admin and may_read(db, row, recipient, now)


def assign(db: Session, row: Proposal, approver: JsonValue, now: datetime) -> int | None:
    actors = db.scalars(select(User.id).join(UserRole, UserRole.user_id == User.id)
                        .join(Role, Role.id == UserRole.role_id).join(RolePermission, RolePermission.role_id == Role.id)
                        .where(
        User.workspace_id == row.workspace_id, User.is_active, ~User.is_fde_admin, User.deleted_at.is_(None),
        Role.workspace_id == row.workspace_id, Role.is_active, Role.deleted_at.is_(None),
        RolePermission.permission_code == OPERATIONS[row.risk],
    ).distinct()).all()
    # 优先给其他有权岗位，只有原责任人持有效权限时仍形成独立的跟进事项。
    return next((identifier for identifier in sorted(actors, key=lambda user: (user == approver, user))
                 if eligible_recipient(db, row, identifier, now)), None)


def create(db: Session, row: Proposal, event: Outbox, now: datetime) -> None:
    if db.scalar(select(Followup.id).where(
        Followup.workspace_id == row.workspace_id, Followup.event_id == event.event_id,
    )) is not None:
        return
    lock_publication(db, row.workspace_id)
    recipient = assign(db, row, event.payload.get("recipient_id"), now)
    db.execute(insert_for(db)(Followup).values(
        workspace_id=row.workspace_id, event_id=event.event_id, proposal_id=row.id,
        recipient_id=recipient, created_at=now,
    ).on_conflict_do_nothing(index_elements=["workspace_id", "event_id"]))


def rows(db: Session, context: PermissionContext, now: datetime):
    own = Followup.recipient_id == context.user_id
    visible = or_(own, Followup.completed_at.is_(None)) if context.allows(DECIDE) else own
    candidates = db.execute(select(Followup, Proposal).join(Proposal, Proposal.id == Followup.proposal_id).where(
        Followup.workspace_id == context.selected_workspace(), visible,
    ))
    for followup, proposal in candidates:
        if followup.recipient_id == context.user_id and db.scalar(
            select(current_web_operation_condition(context, OPERATIONS[proposal.risk])),
        ) and may_read(
            db, proposal, context, now,
        ):
            yield followup, proposal, False
        elif followup.completed_at is None and can_reassign(db, proposal, context, now) and not eligible_recipient(
            db, proposal, followup.recipient_id, now,
        ):
            yield followup, proposal, True


def view(followup: Followup, row: Proposal, *, unassigned: bool) -> dict[str, JsonValue]:
    url = "/analysis/overview?" + urlencode({
        "workspace": row.workspace_id, "receivable_id": row.object_id,
    }) if row.risk == "receivable" else row.facts["原单"]
    return {
        "kind": "followup", "id": followup.id, "risk": row.risk,
        "status": "completed" if followup.completed_at is not None else "unassigned" if unassigned else "pending",
        "title": f"{TITLES[row.risk]} · {row.source_label}",
        "url": url, "created_at": utc(followup.created_at).isoformat(),
    }


def locked_followup(db: Session, context: PermissionContext, followup_id: int) -> Followup:
    target = db.scalar(select(Followup).where(
        Followup.id == followup_id, Followup.workspace_id == context.selected_workspace(),
    ).with_for_update().execution_options(populate_existing=True))
    if target is None:
        raise HTTPException(404, "未找到可办理的跟进事项")
    return target


def reassign(db: Session, context: PermissionContext, followup_id: int, clock) -> None:
    target = locked_followup(db, context, followup_id)
    proposal = db.get_one(Proposal, target.proposal_id)
    actor = fresh_actor(db, context, DECIDE, enterprise_only=True)
    lock_publication(db, target.workspace_id)
    now = clock()
    if not can_reassign(db, proposal, actor, now):
        raise HTTPException(404, "未找到可办理的跟进事项")
    if target.completed_at is not None or eligible_recipient(db, proposal, target.recipient_id, now):
        raise HTTPException(409, "该事项已办理或已有可办理岗位")
    recipient = assign(db, proposal, proposal.assignee_id, now)
    if recipient is None:
        raise HTTPException(409, "当前没有获授权的跟进岗位，可在配置岗位后重派")
    previous = target.recipient_id
    target.recipient_id = recipient
    audit(db, actor.user_id, target.workspace_id, "harness.followup.reassign", target.id,
          before={"recipient_id": previous}, after={"recipient_id": recipient})


def complete(db: Session, context: PermissionContext, followup_id: int, clock) -> None:
    target = locked_followup(db, context, followup_id)
    if target.recipient_id != context.user_id:
        raise HTTPException(404, "未找到可办理的跟进事项")
    proposal = db.get_one(Proposal, target.proposal_id)
    actor = fresh_actor(db, context, OPERATIONS[proposal.risk], enterprise_only=True)
    lock_publication(db, target.workspace_id)
    now = clock()
    if not may_read(db, proposal, actor, now):
        raise HTTPException(404, "未找到可办理的跟进事项")
    if target.completed_at is not None:
        raise HTTPException(409, "该事项已办理")
    target.completed_at = now
    audit(db, actor.user_id, target.workspace_id, "harness.followup.complete", target.id)
