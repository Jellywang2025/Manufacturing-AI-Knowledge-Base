from collections.abc import Callable
from typing import Any

from sqlalchemy import literal, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.otc.access import CLAIM_READ, COMMITMENT_READ
from app.modules.otc.models import (
    BankClaim,
    BankReceipt,
    Commitment,
    CommitmentEvent,
    ReceiptEvent,
    Reschedule,
)
from app.modules.otc.queries import commitment_visibility, receipt_visibility

OTC_HISTORY_DETAILS = {
    "otc_commitment_reschedule": "/otc/commitments/{parent_id}",
    "otc_commitment_event": "/otc/commitments/{parent_id}/events/{id}",
    "otc_bank_claim": "/otc/bank-receipts/{parent_id}/claims",
    "otc_receipt_event": "/otc/bank-receipts/{parent_id}/events/{id}",
}


def add_otc_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if include("business", COMMITMENT_READ):
        scope = commitment_visibility(db, context, COMMITMENT_READ)
        for kind, model in (
            ("otc_commitment_reschedule", Reschedule), ("otc_commitment_event", CommitmentEvent),
        ):
            query = select(model).join(Commitment, Commitment.id == model.commitment_id).where(*scope)
            add(
                "business", kind, query, model.id, model.created_at, Commitment.sales_order_no, model.status,
                actor=model.actor_id, parent=model.commitment_id, permission=COMMITMENT_READ,
                extra_text=(Commitment.contract_no,),
            )
    if include("business", CLAIM_READ):
        scope = receipt_visibility(db, context, CLAIM_READ)
        for kind, model, status in (
            ("otc_bank_claim", BankClaim, literal("claimed")),
            ("otc_receipt_event", ReceiptEvent, ReceiptEvent.status),
        ):
            query = select(model).join(BankReceipt, BankReceipt.id == model.receipt_id).where(*scope)
            add(
                "business", kind, query, model.id, model.created_at, BankReceipt.bank_transaction_no, status,
                actor=model.actor_id, parent=model.receipt_id, permission=CLAIM_READ,
                extra_text=(BankReceipt.payer_name,),
            )
