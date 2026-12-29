"""批准结果交付给能访问原单的岗位，同一事件只接单一次。"""

from datetime import datetime
from typing import cast

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import select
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


def create(db: Session, row: Proposal, event: Outbox, now: datetime) -> None:
    if db.scalar(select(Followup.id).where(
        Followup.workspace_id == row.workspace_id, Followup.event_id == event.event_id,
    )) is not None:
        return
    lock_publication(db, row.workspace_id)
    actors = db.scalars(select(User.id).join(UserRole, UserRole.user_id == User.id)
                        .join(Role, Role.id == UserRole.role_id).join(RolePermission, RolePermission.role_id == Role.id)
                        .where(
        User.workspace_id == row.workspace_id, User.is_active, ~User.is_fde_admin, User.deleted_at.is_(None),
        Role.workspace_id == row.workspace_id, Role.is_active, Role.deleted_at.is_(None),
        RolePermission.permission_code == OPERATIONS[row.risk],
    ).distinct()).all()
    # 优先给其他有权岗位，只有原责任人持有效权限时仍形成独立的跟进事项。
    approver = event.payload.get("recipient_id")
    for identifier in sorted(actors, key=lambda user: (user == approver, user)):
        try:
            recipient = background_web_context(db, row.workspace_id, identifier)
        except HTTPException as error:
            if error.status_code not in (401, 403):
                raise
            continue
        if not may_read(db, row, recipient, now):
            continue
        db.execute(insert_for(db)(Followup).values(
            workspace_id=row.workspace_id, event_id=event.event_id, proposal_id=row.id,
            recipient_id=identifier, created_at=now,
        ).on_conflict_do_nothing(index_elements=["workspace_id", "event_id"]))
        return


def rows(db: Session, context: PermissionContext, now: datetime):
    candidates = db.execute(select(Followup, Proposal).join(Proposal, Proposal.id == Followup.proposal_id).where(
        Followup.workspace_id == context.selected_workspace(), Followup.recipient_id == context.user_id,
    ))
    for followup, proposal in candidates:
        if db.scalar(select(current_web_operation_condition(context, OPERATIONS[proposal.risk]))) and may_read(
            db, proposal, context, now,
        ):
            yield followup, proposal


def view(followup: Followup, row: Proposal) -> dict[str, JsonValue]:
    url = f"/analysis/overview?workspace={row.workspace_id}" if row.risk == "receivable" else row.facts["原单"]
    return {
        "kind": "followup", "id": followup.id, "risk": row.risk,
        "status": "completed" if followup.completed_at is not None else "pending",
        "title": f"{TITLES[row.risk]} · {row.source_label}",
        "url": url, "created_at": utc(followup.created_at).isoformat(),
    }


def complete(db: Session, context: PermissionContext, followup_id: int, clock) -> None:
    target = db.scalar(select(Followup).where(
        Followup.id == followup_id, Followup.workspace_id == context.selected_workspace(),
        Followup.recipient_id == context.user_id,
    ).with_for_update().execution_options(populate_existing=True))
    if target is None:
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
