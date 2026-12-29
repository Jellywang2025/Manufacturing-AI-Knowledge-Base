from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.harness.models import HistoryEntry, Proposal
from app.modules.harness.service import READ, scope

HISTORY_DETAILS = {"harness_proposal": "/harness/proposals/{parent_id}/history/{id}"}


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if not include("business", READ) or context.is_fde_admin:
        return
    query = scope(db, context, history=True).with_only_columns(HistoryEntry).select_from(Proposal).join(
        HistoryEntry, Proposal.id == HistoryEntry.proposal_id,
    )
    add(
        "business", "harness_proposal", query, HistoryEntry.id, HistoryEntry.at, Proposal.source_label,
        HistoryEntry.status, actor=HistoryEntry.actor_id, parent=HistoryEntry.proposal_id, permission=READ,
        extra_text=(HistoryEntry.action,),
    )
