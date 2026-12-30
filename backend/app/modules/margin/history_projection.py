from collections.abc import Callable
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.margin.models import History
from app.modules.margin.query import warehouse
from app.modules.margin.schemas import READ
from app.modules.margin.sources import authority, orders

HISTORY_DETAILS = {"margin_change": "/margin/history/{id}"}


def history_rows(db: Session, context: PermissionContext, *, order_no: str | None = None):
    base = select(History).where(
        History.workspace_id == context.selected_workspace(), authority(context, READ),
    )
    with warehouse(db, context) as source:
        visible = orders(source, READ, number=order_no) if source is not None else None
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
