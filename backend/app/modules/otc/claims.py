from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.ontology.locks import lock_workspace
from app.modules.otc.access import receipt_scope
from app.modules.otc.facts import open_facts
from app.modules.otc.models import Allocation, BankClaim, BankReceipt, ReceiptEvent
from app.modules.otc.queries import receipt_visibility
from app.modules.otc.schemas import ClaimInput, ReceiptInput
from app.modules.system.audit import audit
from app.modules.system.models import DataScope, User
from otc_domain_pack.commitments import allocation_total, amount_text, cents


def receipt_view(row: BankReceipt) -> dict[str, Any]:
    return {
        "id": row.id, "bank_transaction_no": row.bank_transaction_no,
        "received_on": row.received_on, "received_amount": amount_text(row.received_cents),
        "claimed_amount": amount_text(row.claimed_cents),
        "unallocated_amount": amount_text(row.received_cents - row.claimed_cents),
        "status": row.status, "payer_name": row.payer_name,
        "payer_relationship": row.payer_relationship,
        "evidence_reference": row.evidence_reference,
        "original_evidence_reference": row.original_evidence_reference,
    }


def find_receipt(
    db: Session, context: PermissionContext, permission: str, identifier: int, *, lock: bool = False,
) -> BankReceipt:
    if lock and db.get_bind().dialect.name == "sqlite":
        lock_workspace(db, context.selected_workspace())
    scope = (
        receipt_scope(context, permission) if lock
        else receipt_visibility(db, context, permission, receipt_id=identifier)
    )
    query = select(BankReceipt).where(BankReceipt.id == identifier, *scope)
    if lock:
        # 隔离性能验收通过 pg_stat_activity 按数值流水主键归属真实等待。
        query = query.prefix_with(f"/* otc_receipt_lock:{identifier:d} */")
        query = query.with_for_update().execution_options(populate_existing=True)
    found = db.scalar(query)
    if found is None:
        raise HTTPException(404, "未找到可访问的银行流水")
    return found


def import_receipt(
    db: Session, context: PermissionContext, form: ReceiptInput, actor: User,
) -> BankReceipt:
    workspace = context.selected_workspace()
    if (
        context.data_scope != DataScope.ALL
        and not context.include_self
        and actor.dept_id not in context.allowed_dept_ids
    ):
        raise HTTPException(403, "经办部门不在当前数据范围内")
    row = BankReceipt(
        workspace_id=workspace, owner_id=actor.id, department_id=actor.dept_id,
        bank_transaction_no=form.bank_transaction_no, received_on=form.received_on,
        received_cents=cents(form.received_amount), payer_name=form.payer_name,
        payer_relationship=form.payer_relationship, original_evidence_reference=form.evidence_reference,
        evidence_reference=form.evidence_reference,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as error:
        db.rollback()
        if db.scalar(select(BankReceipt.id).where(
            BankReceipt.workspace_id == workspace,
            BankReceipt.bank_transaction_no == form.bank_transaction_no,
        )) is not None:
            raise HTTPException(409, "该银行流水号已登记") from error
        raise
    receipt_event(db, row, actor, "imported", after={"evidence_reference": row.evidence_reference})
    return row


def require_unclaimed(row: BankReceipt) -> None:
    if row.status != "unclaimed":
        raise HTTPException(409, "该流水已认领或已停用")


def create_claim(
    db: Session, receipt: BankReceipt, context: PermissionContext, actor: User, form: ClaimInput,
) -> BankClaim:
    require_unclaimed(receipt)
    parts = [(item.contract_id, cents(item.amount)) for item in form.allocations]
    try:
        total = allocation_total(receipt.received_cents, parts)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error
    with open_facts(db, context) as facts:
        if facts is None:
            raise HTTPException(404, "找不到可操作的合同单据")
        contracts = [(facts.require_contract(identifier), amount) for identifier, amount in parts]
        for fact, amount in contracts:
            if fact.amount is None or Decimal(amount).scaleb(-2) > fact.amount:
                raise HTTPException(409, "单张合同分摊超过应收金额，或缺少金额依据")

    group = BankClaim(receipt_id=receipt.id, actor_id=actor.id, evidence_reference=form.evidence_reference)
    db.add(group)
    db.flush()
    db.add_all(
        Allocation(claim_id=group.id, **fact.origin(), amount_cents=amount)
        for fact, amount in contracts
    )
    receipt.claimed_cents = total
    receipt.status = "claimed"
    audit(db, actor.id, receipt.workspace_id, "otc.bank_claim.created", group.id)
    return group


def receipt_event(
    db: Session, row: BankReceipt, actor: User, action: str, *,
    before: dict[str, str] | None = None, after: dict[str, str] | None = None,
) -> None:
    db.add(ReceiptEvent(
        receipt_id=row.id, actor_id=actor.id, action=action, status=row.status, before=before, after=after,
    ))
    audit(db, actor.id, row.workspace_id, f"otc.bank_receipt.{action}", row.id)


def allocation_view(row: Allocation) -> dict[str, str | int]:
    return {
        "contract_id": row.contract_id, "contract_no": row.contract_no,
        "claim_id": row.claim_id, "amount": amount_text(row.amount_cents),
        "source_batch_id": row.source_batch_id, "source_record_no": row.source_record_no,
    }


def receipt_claims(
    db: Session, context: PermissionContext, permission: str, receipt_id: int,
) -> list[dict[str, Any]]:
    _, claim = _read_receipt_claim(db, context, permission, receipt_id)
    return [] if claim is None else [claim]


def claim_readback(
    db: Session, context: PermissionContext, permission: str, receipt_id: int, claim_id: int,
) -> dict[str, Any]:
    receipt, claim = _read_receipt_claim(db, context, permission, receipt_id, claim_id=claim_id)
    return {"receipt": receipt_view(receipt), "claim": claim}


def _read_receipt_claim(
    db: Session, context: PermissionContext, permission: str, receipt_id: int, *,
    claim_id: int | None = None,
) -> tuple[BankReceipt, dict[str, Any] | None]:
    scope = receipt_visibility(db, context, permission, receipt_id=receipt_id)
    if claim_id is not None:
        scope = (*scope, BankReceipt.status == "claimed", BankClaim.id == claim_id)
    result = db.execute(
        select(BankReceipt, BankClaim)
        .outerjoin(BankClaim, BankClaim.receipt_id == BankReceipt.id)
        .where(*scope)
    ).one_or_none()
    if result is None:
        if claim_id is not None:
            raise HTTPException(404, "未找到可访问的银行流水认领")
        raise HTTPException(404, "未找到可访问的银行流水")
    receipt, group = result
    if group is None:
        return receipt, None
    # 末次查询继续校验当前会话与操作权限，任何关联原单不可见时整组拒绝。
    lines = db.scalars(
        select(Allocation)
        .join(BankClaim, BankClaim.id == Allocation.claim_id)
        .join(BankReceipt, BankReceipt.id == BankClaim.receipt_id)
        .where(BankClaim.id == group.id, *scope)
        .order_by(Allocation.id),
    ).all()
    if not lines or (
        claim_id is not None and sum(line.amount_cents for line in lines) != receipt.claimed_cents
    ):
        raise HTTPException(404, "未找到可访问的银行流水认领")
    return receipt, {
        "id": group.id, "receipt_id": group.receipt_id, "actor_id": group.actor_id,
        "evidence_reference": group.evidence_reference, "created_at": group.created_at,
        "allocations": [allocation_view(line) for line in lines],
    }
