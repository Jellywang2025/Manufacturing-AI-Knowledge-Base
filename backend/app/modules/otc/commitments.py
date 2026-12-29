from datetime import date
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.analytics.overview_service import business_date
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.ontology.locks import lock_workspace
from app.modules.otc.facts import ContractFact, OrderFact, open_facts
from app.modules.otc.models import Commitment, CommitmentEvent, Contact, Reschedule, Segment
from app.modules.otc.queries import commitment_scope, commitment_visibility
from app.modules.otc.schemas import (
    CommitmentChanges,
    CommitmentInput,
    ContactInput,
    RescheduleInput,
    SegmentProgress,
)
from app.modules.system.audit import audit
from app.modules.system.models import User
from otc_domain_pack.commitments import delivery_progress, missed_commitment

DATES = (
    "supplier_confirmed_date", "factory_expected_completion_date",
    "logistics_in_transit_date", "customer_promised_receipt_date",
)


def commitment_view(row: Commitment) -> dict[str, Any]:
    return {
        "id": row.id, "contract_id": row.contract_id, "contract_no": row.contract_no,
        "sales_order_no": row.sales_order_no, "signing_customer_name": row.signing_customer_name,
        "priority": row.priority,
        "status": row.status, "created_at": row.created_at,
        "payer": {"name": row.payer_name, "relationship": row.payer_relationship},
        **{field: getattr(row, field) for field in DATES},
    }


def segment_view(row: Segment) -> dict[str, Any]:
    return {
        "segment_no": row.segment_no, "planned_quantity": row.planned_quantity,
        "shipped_quantity": row.shipped_quantity, "signed_quantity": row.signed_quantity,
        "pending_quantity": delivery_progress(row.planned_quantity, row.shipped_quantity, row.signed_quantity),
        "completed_on": row.completed_on, "evidence_reference": row.evidence_reference,
    }


def revision_view(row: Reschedule) -> dict[str, Any]:
    return {
        "id": row.id, "status": row.status, "reason": "customer_requested",
        "old_customer_promised_receipt_date": row.old_customer_promised_receipt_date,
        "new_customer_promised_receipt_date": row.new_customer_promised_receipt_date,
        "evidence_reference": row.evidence_reference, "actor_id": row.actor_id, "created_at": row.created_at,
    }


def detail(db: Session, row: Commitment, context: PermissionContext, permission: str) -> dict[str, Any]:
    scope = commitment_visibility(db, context, permission, identifier=row.id)
    contacts = db.scalars(
        select(Contact).join(Commitment, Commitment.id == Contact.commitment_id).where(*scope)
        .order_by(Contact.effective_from, Contact.id),
    ).all()
    revisions = db.scalars(
        select(Reschedule).join(Commitment, Commitment.id == Reschedule.commitment_id).where(*scope)
        .order_by(Reschedule.id),
    ).all()
    segments = db.scalars(
        select(Segment).join(Commitment, Commitment.id == Segment.commitment_id).where(*scope).order_by(Segment.id),
    ).all()
    if db.scalar(select(Commitment.id).where(*scope)) is None:
        raise HTTPException(404, "未找到可访问的交付承诺")
    incomplete = any(segment.signed_quantity < segment.planned_quantity for segment in segments)
    completed_on = max((segment.completed_on for segment in segments if segment.completed_on), default=None)
    return {
        **commitment_view(row),
        "is_breached": row.status == "active" and missed_commitment(
            row.customer_promised_receipt_date, business_date(), incomplete, completed_on,
        ),
        "contacts": [{
            "id": contact.id, "name": contact.name,
            "effective_from": contact.effective_from, "effective_to": contact.effective_to,
        } for contact in contacts],
        "segments": [segment_view(segment) for segment in segments],
        "reschedules": [revision_view(revision) for revision in revisions],
        "source": {"batch_id": row.source_batch_id, "raw_doc_no": row.source_record_no},
        "order_source": {"batch_id": row.order_batch_id, "raw_doc_no": row.order_source_record_no},
    }


def lock_delivery_mapping(db: Session, context: PermissionContext) -> None:
    if db.get_bind().dialect.name == "sqlite":
        lock_workspace(db, context.selected_workspace())
    else:
        lock_mapping(db, context.selected_workspace())


def find(
    db: Session, context: PermissionContext, permission: str, identifier: int, *,
    lock: bool = False, verify: bool = True,
) -> Commitment:
    query = select(Commitment).where(Commitment.id == identifier, *commitment_scope(context, permission))
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row is not None:
        if not verify:
            return row
        with open_facts(db, context, orders=True) as facts:
            if facts is not None and facts.delivery(
                row.contract_id, row.sales_order_no,
                original=(row.order_batch_id, row.order_source_position),
            ):
                return row
    raise HTTPException(404, "未找到可访问的交付承诺")


def new_commitment(
    db: Session, workspace_id: int, form: CommitmentInput,
    contract: ContractFact, order: OrderFact, actor: User,
) -> Commitment:
    if contract.record.customer_name is None:
        raise HTTPException(422, "签约客户缺少可唯一核对的依据")
    numbers = {segment.segment_no for segment in form.segments}
    if len(numbers) != len(form.segments):
        raise HTTPException(422, "交付分段编号不能重复")
    total = sum(segment.planned_quantity for segment in form.segments)
    if order.planned_quantity is None or total > order.planned_quantity:
        raise HTTPException(422, "计划分段量超过订单数量，或订单缺少数量依据")
    row = Commitment(
        workspace_id=workspace_id, **contract.origin(), sales_order_no=order.number,
        order_batch_id=order.source_batch_id, order_source_record_no=order.source_record_no,
        order_source_position=order.source_position,
        signing_customer_name=contract.record.customer_name, priority=form.priority,
        payer_name=form.payer.name, payer_relationship=form.payer.relationship,
        **{field: getattr(form, field) for field in DATES},
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as error:
        db.rollback()
        if db.scalar(select(Commitment.id).where(
            Commitment.workspace_id == workspace_id, Commitment.contract_id == form.contract_id,
            Commitment.sales_order_no == form.sales_order_no,
            Commitment.order_batch_id == order.source_batch_id,
            Commitment.order_source_position == order.source_position,
        )) is not None:
            raise HTTPException(409, "该合同与销售订单原单已有交付承诺") from error
        raise
    db.add(Contact(commitment_id=row.id, **form.contact.model_dump()))
    db.add_all(Segment(commitment_id=row.id, **segment.model_dump()) for segment in form.segments)
    record_event(db, row, actor, "created", after=commitment_view(row))
    return row


def record_event(
    db: Session, row: Commitment, actor: User, action: str, *,
    before: dict[str, Any] | None = None, after: dict[str, Any] | None = None,
) -> None:
    def dates_to_text(fields: dict[str, Any] | None) -> dict[str, Any] | None:
        if fields is None:
            return None
        return {key: value.isoformat() if isinstance(value, date) else value for key, value in fields.items()}

    db.add(CommitmentEvent(
        commitment_id=row.id, actor_id=actor.id, action=action, status=row.status,
        before=dates_to_text(before), after=dates_to_text(after),
    ))
    audit(db, actor.id, row.workspace_id, f"otc.commitment.{action}", row.id)


def modify(db: Session, row: Commitment, actor: User, form: CommitmentChanges) -> None:
    before = commitment_view(row)
    for field in form.model_fields_set.intersection((*DATES, "priority")):
        setattr(row, field, getattr(form, field))
    if form.payer is not None:
        row.payer_name = form.payer.name
        row.payer_relationship = form.payer.relationship
    record_event(db, row, actor, "updated", before=before, after=commitment_view(row))


def add_contact(db: Session, row: Commitment, actor: User, form: ContactInput) -> Contact:
    contacts = db.scalars(select(Contact).where(
        Contact.commitment_id == row.id, Contact.effective_from <= (form.effective_to or date.max),
        (Contact.effective_to.is_(None) | (Contact.effective_to >= form.effective_from)),
    )).all()
    if contacts:
        raise HTTPException(409, "经办人生效区间与已有记录重叠，请先登记原经办人截止日")
    contact = Contact(commitment_id=row.id, **form.model_dump())
    db.add(contact)
    db.flush()
    record_event(db, row, actor, "contact_added", after=form.model_dump())
    return contact


def close_contact(
    db: Session, row: Commitment, actor: User, identifier: int, effective_to: date,
) -> None:
    contact = db.scalar(select(Contact).where(Contact.id == identifier, Contact.commitment_id == row.id))
    if contact is None:
        raise HTTPException(404, "未找到该承诺的经办人")
    if contact.effective_to is not None or effective_to < contact.effective_from:
        raise HTTPException(409, "经办人已截止，或截止日早于生效日")
    contact.effective_to = effective_to
    record_event(db, row, actor, "contact_closed", before={"effective_to": None}, after={
        "name": contact.name, "effective_to": effective_to,
    })


def reschedule(db: Session, row: Commitment, actor: User, form: RescheduleInput) -> Reschedule:
    if form.new_customer_promised_receipt_date == row.customer_promised_receipt_date:
        raise HTTPException(422, "新承诺日与原承诺日相同")
    change = Reschedule(
        commitment_id=row.id, actor_id=actor.id,
        old_customer_promised_receipt_date=row.customer_promised_receipt_date,
        new_customer_promised_receipt_date=form.new_customer_promised_receipt_date,
        evidence_reference=form.evidence_reference,
    )
    row.customer_promised_receipt_date = form.new_customer_promised_receipt_date
    db.add(change)
    db.flush()
    audit(db, actor.id, row.workspace_id, "otc.commitment.reschedule", change.id)
    return change


def progress(
    db: Session, row: Commitment, actor: User, number: str, form: SegmentProgress,
) -> Segment:
    segment = db.scalar(select(Segment).where(Segment.commitment_id == row.id, Segment.segment_no == number))
    if segment is None:
        raise HTTPException(404, "未找到交付分段")
    try:
        delivery_progress(segment.planned_quantity, form.shipped_quantity, form.signed_quantity)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    today = business_date()
    if form.signed_on is not None and (form.signed_quantity == 0 or form.signed_on > today):
        raise HTTPException(422, "签收日期须对应已签收且不能在未来")
    before = segment_view(segment)
    segment.shipped_quantity = form.shipped_quantity
    segment.signed_quantity = form.signed_quantity
    segment.completed_on = (
        form.signed_on or segment.completed_on or today
        if form.signed_quantity == segment.planned_quantity else None
    )
    if "evidence_reference" in form.model_fields_set:
        segment.evidence_reference = form.evidence_reference
    record_event(db, row, actor, "progress", before=before, after=segment_view(segment))
    return segment
