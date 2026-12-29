from dataclasses import dataclass
from time import perf_counter
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import or_, select

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.db import Database
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.otc import claims
from app.modules.otc.access import CLAIM_READ, CLAIM_WRITE, ClaimRead, ClaimWrite, authorize_write
from app.modules.otc.facts import open_facts
from app.modules.otc.models import Allocation, BankClaim, BankReceipt, ReceiptEvent
from app.modules.otc.queries import Filters, page, receipt_visibility
from app.modules.otc.schemas import ClaimInput, ContractId, EvidenceUpdate, Label, ReceiptInput
from app.modules.system.models import User
from app.modules.system.schemas import Id
from app.web_authority import Bearer

router = APIRouter(prefix="/otc", tags=["第三方代付认领"])


@dataclass(frozen=True)
class LockedReceipt:
    row: BankReceipt
    actor: User
    context: PermissionContext
    lock_ms: float


def lock_receipt(
    identifier: Id, db: Database, request: Request, context: ClaimWrite, credentials: Bearer,
) -> LockedReceipt:
    started = perf_counter()
    claims.find_receipt(db, context, CLAIM_WRITE, identifier, lock=True)
    lock_ms = (perf_counter() - started) * 1000
    if db.get_bind().dialect.name != "sqlite":
        lock_mapping(db, context.selected_workspace())
    current = authorize_write(db, request, credentials, context, CLAIM_WRITE)
    row = claims.find_receipt(db, current, CLAIM_WRITE, identifier)
    actor = db.get(User, current.user_id)
    assert actor is not None
    return LockedReceipt(row, actor, current, lock_ms)


WritableReceipt = Annotated[LockedReceipt, Depends(lock_receipt)]


@router.post("/bank-receipts", status_code=201)
def import_receipt(
    db: Database, request: Request, context: ClaimWrite, credentials: Bearer, form: ReceiptInput,
) -> dict[str, int]:
    current = authorize_write(db, request, credentials, context, CLAIM_WRITE)
    actor = db.get(User, current.user_id)
    assert actor is not None
    row = claims.import_receipt(db, current, form, actor)
    db.commit()
    return {"id": row.id}


@router.get("/bank-receipts")
def list_receipts(
    db: Database, context: ClaimRead, filters: Filters, bank_transaction_no: Label | None = None,
    status: Literal["unclaimed", "claimed", "disabled"] | None = None,
) -> list[dict[str, Any]]:
    search = filters.q or ""
    conditions = filters.criteria(BankReceipt.received_on, or_(
        BankReceipt.bank_transaction_no.icontains(search, autoescape=True),
        BankReceipt.payer_name.icontains(search, autoescape=True),
    ))
    if bank_transaction_no is not None:
        conditions.append(BankReceipt.bank_transaction_no == bank_transaction_no)
    if status is not None:
        conditions.append(BankReceipt.status == status)
    rows = page(db, filters, select(BankReceipt).where(
        *receipt_visibility(db, context, CLAIM_READ), *conditions,
    ).order_by(BankReceipt.id.desc()))
    if db.scalar(select(1).where(current_web_operation_condition(context, CLAIM_READ))) is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    return [claims.receipt_view(row) for row in rows]


@router.get("/bank-receipts/{identifier}")
def get_receipt(identifier: Id, db: Database, context: ClaimRead) -> dict[str, Any]:
    return claims.receipt_view(claims.find_receipt(db, context, CLAIM_READ, identifier))


@router.patch("/bank-receipts/{identifier}")
def edit_receipt(form: EvidenceUpdate, target: WritableReceipt, db: Database) -> dict[str, Any]:
    row, actor = target.row, target.actor
    claims.require_unclaimed(row)
    before = {"evidence_reference": row.evidence_reference}
    row.evidence_reference = form.evidence_reference
    claims.receipt_event(db, row, actor, "updated", before=before, after=form.model_dump())
    db.commit()
    return claims.receipt_view(row)


@router.post("/bank-receipts/{identifier}/disable", status_code=204)
def disable_receipt(target: WritableReceipt, db: Database) -> None:
    row, actor = target.row, target.actor
    claims.require_unclaimed(row)
    row.status = "disabled"
    claims.receipt_event(db, row, actor, "disabled", before={"status": "unclaimed"}, after={"status": row.status})
    db.commit()


@router.post("/bank-receipts/{identifier}/claims", status_code=201)
def claim_receipt(
    form: ClaimInput, target: WritableReceipt, db: Database, response: Response,
) -> dict[str, int]:
    timing = f"otc_receipt_lock;dur={target.lock_ms:.3f}"
    try:
        group = claims.create_claim(db, target.row, target.context, target.actor, form)
    except HTTPException as error:
        if error.status_code == 409:
            error.headers = {**(error.headers or {}), "Server-Timing": timing}
        raise
    db.commit()
    response.headers["Server-Timing"] = timing
    return {"id": group.id, "receipt_id": target.row.id}


@router.get("/bank-receipts/{identifier}/claims")
def get_receipt_claims(identifier: Id, db: Database, context: ClaimRead) -> list[dict[str, Any]]:
    return claims.receipt_claims(db, context, CLAIM_READ, identifier)


@router.get("/bank-receipts/{identifier}/claims/{claim_id}")
def get_claim_readback(identifier: Id, claim_id: Id, db: Database, context: ClaimRead) -> dict[str, Any]:
    return claims.claim_readback(db, context, CLAIM_READ, identifier, claim_id)


@router.get("/contracts/{contract_id}/claims")
def get_contract_claims(contract_id: ContractId, db: Database, context: ClaimRead) -> list[dict[str, Any]]:
    with open_facts(db, context) as facts:
        if facts is None:
            raise HTTPException(404, "未找到可访问的合同单据")
        facts.require_contract(contract_id)
    rows = db.execute(select(Allocation, BankReceipt.id)
        .join(BankClaim, BankClaim.id == Allocation.claim_id)
        .join(BankReceipt, BankReceipt.id == BankClaim.receipt_id)
        .where(Allocation.contract_id == contract_id, *receipt_visibility(db, context, CLAIM_READ))
        .order_by(Allocation.id))
    return [{**claims.allocation_view(row), "receipt_id": identifier} for row, identifier in rows]


@router.get("/bank-receipts/{identifier}/events/{event_id}")
def get_event(identifier: Id, event_id: Id, db: Database, context: ClaimRead) -> dict[str, Any]:
    scope = receipt_visibility(db, context, CLAIM_READ, receipt_id=identifier)
    event = db.scalar(
        select(ReceiptEvent).join(BankReceipt, BankReceipt.id == ReceiptEvent.receipt_id)
        .where(ReceiptEvent.id == event_id, *scope)
    )
    if event is None:
        raise HTTPException(404, "未找到流水历史记录")
    return {
        "id": event.id, "action": event.action, "status": event.status, "actor_id": event.actor_id,
        "created_at": event.created_at, "before": event.before, "after": event.after,
    }
