from collections.abc import Callable
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.margin.models import History, Snapshot
from app.modules.margin.query import warehouse
from app.modules.margin.schemas import DECIDE, READ
from app.modules.margin.sources import authority, orders, snapshot_access
from app.modules.system.models import DataScope

HISTORY_DETAILS = {"margin_change": "/margin/history/{id}"}


def history_rows(db: Session, context: PermissionContext, *, order_no: str | None = None):
    base = select(History).where(
        History.workspace_id == context.selected_workspace(), authority(context, READ),
    )
    with warehouse(db, context) as source:
        visible = orders(source, READ, number=order_no) if source is not None else None
    if context.credential_type == "web" and context.data_scope == DataScope.ALL and context.allows(DECIDE):
        base = base.where(or_(History.status != "revenue_source",
                               and_(authority(context, DECIDE), current_web_operation_condition(context, DECIDE, all_company=True))))
    else:
        base = base.where(History.status != "revenue_source")
    if visible is not None and source is not None:
        allowed_snapshot = select(Snapshot.order_no).join(visible, visible.c.number == Snapshot.order_no).where(
            Snapshot.workspace_id == History.workspace_id, Snapshot.order_no == History.order_no,
            Snapshot.period == History.snapshot_period, Snapshot.contract_key == visible.c.contract,
            visible.c.coherent == 1, snapshot_access(source),
        ).correlate(History).exists()
        base = base.where(or_(History.status != "snapshot", allowed_snapshot))
    if order_no is not None:
        base = base.where(History.order_no == order_no)
    return base.where(History.order_no.is_(None) if visible is None else or_(
        History.order_no.is_(None), History.order_no.in_(select(visible.c.number)),
    ))


def add_history(
    db: Session, context: PermissionContext, include: Callable[..., bool], add: Callable[..., Any],
) -> None:
    if not context.is_fde_admin and include("business", READ):
        add("business", "margin_change", history_rows(db, context), History.id, History.created_at,
            func.coalesce(History.order_no, "毛利口径"), History.status, actor=History.actor_id, permission=READ)
