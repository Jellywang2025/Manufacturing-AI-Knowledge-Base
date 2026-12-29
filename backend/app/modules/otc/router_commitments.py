from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy import or_, select

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.db import Database
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.otc import commitments
from app.modules.otc.access import (
    COMMITMENT_READ,
    COMMITMENT_WRITE,
    CommitmentRead,
    CommitmentWrite,
    authorize_write,
)
from app.modules.otc.facts import open_facts
from app.modules.otc.models import Commitment, CommitmentEvent, Reschedule
from app.modules.otc.queries import Filters, commitment_visibility, page
from app.modules.otc.schemas import (
    CommitmentChanges,
    CommitmentInput,
    ContactInput,
    ContractId,
    RescheduleInput,
    SegmentNo,
    SegmentProgress,
)
from app.modules.system.models import User
from app.modules.system.schemas import Id
from app.web_authority import Bearer

router = APIRouter(prefix="/otc", tags=["对外交付承诺"])


def active_commitment(
    identifier: Id, db: Database, request: Request, context: CommitmentWrite, credentials: Bearer,
) -> tuple[Commitment, User, PermissionContext]:
    commitments.lock_delivery_mapping(db, context)
    commitments.find(db, context, COMMITMENT_WRITE, identifier, lock=True, verify=False)
    current = authorize_write(db, request, credentials, context, COMMITMENT_WRITE)
    row = commitments.find(db, current, COMMITMENT_WRITE, identifier)
    if row.status != "active":
        raise HTTPException(409, "该交付承诺已停用")
    actor = db.get(User, current.user_id)
    assert actor is not None
    return row, actor, current


WritableCommitment = Annotated[tuple[Commitment, User, PermissionContext], Depends(active_commitment)]


@router.get("/commitments")
def list_commitments(
    db: Database, context: CommitmentRead, filters: Filters,
    contract_id: ContractId | None = None, status: Literal["active", "disabled"] | None = None,
) -> list[dict[str, Any]]:
    search = filters.q or ""
    conditions = filters.criteria(Commitment.customer_promised_receipt_date, or_(
        Commitment.sales_order_no.icontains(search, autoescape=True),
        Commitment.contract_no.icontains(search, autoescape=True),
        Commitment.signing_customer_name.icontains(search, autoescape=True),
    ))
    if contract_id is not None:
        conditions.append(Commitment.contract_id == contract_id)
    if status is not None:
        conditions.append(Commitment.status == status)
    lock_mapping(db, context.selected_workspace())
    scope = commitment_visibility(db, context, COMMITMENT_READ)
    rows = page(db, filters, select(Commitment).where(
        *scope, *conditions,
    ).order_by(Commitment.id.desc()))
    has_revision = select(Reschedule.id).where(Reschedule.commitment_id == Commitment.id).exists()
    result = db.execute(select(Commitment, has_revision).where(
        Commitment.id.in_([row.id for row in rows]), *scope,
    ).order_by(Commitment.id.desc())).all()
    if db.scalar(select(1).where(current_web_operation_condition(context, COMMITMENT_READ))) is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    return [{**commitments.commitment_view(row), "negotiated": changed} for row, changed in result]


@router.post("/commitments", status_code=201)
def create_commitment(
    db: Database, request: Request, context: CommitmentWrite, credentials: Bearer, form: CommitmentInput,
) -> dict[str, int]:
    commitments.lock_delivery_mapping(db, context)
    current = authorize_write(db, request, credentials, context, COMMITMENT_WRITE)
    actor = db.get(User, current.user_id)
    assert actor is not None
    with open_facts(db, current, orders=True) as facts:
        if facts is None:
            raise HTTPException(404, "未找到生效的合同与销售订单台账")
        contract, order = facts.require_delivery(form.contract_id, form.sales_order_no)
    row = commitments.new_commitment(db, current.selected_workspace(), form, contract, order, actor)
    db.commit()
    return {"id": row.id}


@router.get("/commitments/{identifier}")
def get_commitment(identifier: Id, db: Database, context: CommitmentRead) -> dict[str, Any]:
    lock_mapping(db, context.selected_workspace())
    row = commitments.find(db, context, COMMITMENT_READ, identifier)
    return commitments.detail(db, row, context, COMMITMENT_READ)


@router.patch("/commitments/{identifier}")
def edit_commitment(form: CommitmentChanges, target: WritableCommitment, db: Database) -> dict[str, Any]:
    row, actor, context = target
    commitments.modify(db, row, actor, form)
    result = commitments.detail(db, row, context, COMMITMENT_WRITE)
    db.commit()
    return result


@router.post("/commitments/{identifier}/disable", status_code=204)
def disable_commitment(target: WritableCommitment, db: Database) -> None:
    row, actor, _ = target
    row.status = "disabled"
    commitments.record_event(db, row, actor, "disabled", before={"status": "active"}, after={"status": row.status})
    db.commit()


@router.post("/commitments/{identifier}/contacts", status_code=201)
def add_contact(form: ContactInput, target: WritableCommitment, db: Database) -> dict[str, int]:
    row, actor, _ = target
    contact = commitments.add_contact(db, row, actor, form)
    db.commit()
    return {"id": contact.id}


@router.patch("/commitments/{identifier}/contacts/{contact_id}", status_code=204)
def close_contact(
    contact_id: Id, effective_to: Annotated[date, Body(embed=True)], target: WritableCommitment,
    db: Database,
) -> None:
    row, actor, _ = target
    commitments.close_contact(db, row, actor, contact_id, effective_to)
    db.commit()


@router.post("/commitments/{identifier}/reschedules", status_code=201)
def reschedule(form: RescheduleInput, target: WritableCommitment, db: Database) -> dict[str, int]:
    row, actor, _ = target
    change = commitments.reschedule(db, row, actor, form)
    db.commit()
    return {"id": change.id}


@router.put("/commitments/{identifier}/segments/{segment_no}")
def update_progress(
    segment_no: SegmentNo, form: SegmentProgress, target: WritableCommitment, db: Database,
) -> dict[str, Any]:
    row, actor, _ = target
    segment = commitments.progress(db, row, actor, segment_no, form)
    db.commit()
    return commitments.segment_view(segment)


@router.get("/commitments/{identifier}/events/{event_id}")
def get_event(identifier: Id, event_id: Id, db: Database, context: CommitmentRead) -> dict[str, Any]:
    lock_mapping(db, context.selected_workspace())
    scope = commitment_visibility(db, context, COMMITMENT_READ, identifier=identifier)
    event = db.scalar(
        select(CommitmentEvent).join(Commitment, Commitment.id == CommitmentEvent.commitment_id)
        .where(CommitmentEvent.id == event_id, *scope)
    )
    if event is None:
        raise HTTPException(404, "未找到交付承诺历史记录")
    return {
        "id": event.id, "action": event.action, "status": event.status, "actor_id": event.actor_id,
        "created_at": event.created_at, "before": event.before, "after": event.after,
    }
