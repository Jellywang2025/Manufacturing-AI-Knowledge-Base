from collections.abc import Callable
from typing import Any

from sqlalchemy import String, and_, cast, func, literal, null, or_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.margin.models import History, HistoryAccess, Snapshot
from app.modules.margin.query import company_finance_condition, warehouse
from app.modules.margin.schemas import READ
from app.modules.margin.service import current_stop_actor
from app.modules.margin.sources import authority, orders, scope_access, snapshot_access

HISTORY_DETAILS = {"margin_change": "/margin/history/{id}"}


def history_rows(db: Session, context: PermissionContext, *, order_no: str | None = None):
    base = select(History).where(
        History.workspace_id == context.selected_workspace(), authority(context, READ),
        or_(History.status != "revenue_source", company_finance_condition(context)),
    )
    with warehouse(db, context) as source:
        visible = orders(source, READ, number=order_no) if source is not None else None
    if order_no is not None:
        base = base.where(History.order_no == order_no)
    if visible is None or source is None:
        return base.where(History.order_no.is_(None))
    allowed_snapshot = select(Snapshot.order_no).join(visible, visible.c.number == Snapshot.order_no).where(
        Snapshot.workspace_id == History.workspace_id, Snapshot.order_no == History.order_no,
        Snapshot.period == History.snapshot_period, Snapshot.contract_key == visible.c.contract,
        visible.c.coherent == 1, snapshot_access(source),
    ).correlate(History).exists()
    original = select(visible.c.number).where(
        visible.c.number == History.order_no, visible.c.contract == History.contract_key, visible.c.coherent == 1,
    ).correlate(History).exists()
    proof = select(HistoryAccess.history_id).where(HistoryAccess.history_id == History.id).correlate(History)
    denied = proof.where(~scope_access(context, literal(1), HistoryAccess.owner, HistoryAccess.department)).exists()
    all_scope = scope_access(context, literal(1), cast(null(), String), cast(null(), String))
    current_domains = or_(History.scope_revision == source.scope_revision, all_scope)
    regular_event = and_(
        History.status.in_(("costs", "decided")), original, proof.exists(), ~denied,
        or_(
            and_(History.status == "costs", or_(History.scope_revision.is_(None), current_domains)),
            and_(History.status == "decided", current_stop_actor(context), current_domains),
        ),
    )
    return base.where(or_(
        History.order_no.is_(None), and_(History.status == "snapshot", allowed_snapshot), regular_event,
    ))


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if not context.is_fde_admin and include("business", READ):
        add("business", "margin_change", history_rows(db, context), History.id, History.created_at,
            func.coalesce(History.order_no, "毛利口径"), History.status, actor=History.actor_id, permission=READ)
