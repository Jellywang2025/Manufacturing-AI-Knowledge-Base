from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.harness.models import HistoryEntry, Proposal
from app.modules.harness.service import READ, history_scope
from app.modules.ingestion.quality_values import BUSINESS_TZ

HISTORY_DETAILS = {"harness_proposal": "/harness/proposals/{parent_id}/history/{id}"}


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if not include("business", READ) or context.is_fde_admin:
        return
    query = history_scope(db, context, datetime.now(BUSINESS_TZ).date()).with_only_columns(HistoryEntry).select_from(Proposal).join(
        HistoryEntry, Proposal.id == HistoryEntry.proposal_id,
    )
    add(
        "business", "harness_proposal", query, HistoryEntry.id, HistoryEntry.at, Proposal.source_label,
        HistoryEntry.status, actor=HistoryEntry.actor_id, parent=HistoryEntry.proposal_id, permission=READ,
        extra_text=(HistoryEntry.action,),
    )
