from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import AwareDatetime
from sqlalchemy import func, select, true
from sqlalchemy.orm import aliased

from app.core.policy import WebContext
from app.infra.db import Database
from app.modules.margin.history_projection import history_rows
from app.modules.margin.models import History, PolicyDraft
from app.modules.margin.query import (
    Margin,
    company_finance_condition,
    evidence_page,
    get_policy,
    get_result,
    money,
    one,
    published_point,
)
from app.modules.margin.schemas import (
    DECIDE,
    READ,
    CostCommand,
    HistoryView,
    PolicyCommand,
    PolicyView,
    RevenueSourceCommand,
    SnapshotCommand,
)
from app.modules.margin.service import (
    closing_basis,
    configure_revenue,
    require,
    save_cost,
    save_policy,
    seal_month,
    source_options,
)
from app.modules.system.schemas import Id, Label
from app.modules.system.service import audit
from app.spec07_ports import JsonObject, MarginQuery, MarginResult, MarginRow, Revenue, StopPort

router = APIRouter(prefix="/margin", tags=["订单毛利"])
type Limit = Annotated[int, Query(ge=1, le=100)]
type Offset = Annotated[int, Query(ge=0)]
type Search = Annotated[str | None, Query(max_length=120)]
type OrderStatus = Literal["valid", "missing_basis"]
type HistoryStatus = Literal["costs", "policy", "decided", "snapshot", "revenue_source"]


class OrderFilters(MarginQuery):
    include_expedite: bool | None = None
    q: Search = None
    status: OrderStatus | None = None
    start: date | None = Query(default=None, alias="from")
    end: date | None = Query(default=None, alias="to")


@router.get("/orders")
def list_orders(
    filters: Annotated[OrderFilters, Query()], context: WebContext, db: Database,
) -> MarginResult:
    return get_result(db, context, filters, search=filters.q, status=filters.status,
                      start=filters.start, end=filters.end)


@router.get("/orders/{order_no}")
def get_order(order_no: Label, context: WebContext, db: Database) -> MarginRow:
    return one(db, context, order_no)


@router.post("/query")
def query_orders(form: MarginQuery, context: WebContext, db: Database) -> MarginResult:
    return get_result(db, context, form)


@router.get("/orders/{order_no}/evidence")
def order_evidence(
    order_no: Label, context: WebContext, db: Database, fact_version: Label,
    basis: Revenue | None = None, period: date | None = None, include_expedite: bool | None = None,
    policy_version: Id | None = None, limit: Limit = 20, offset: Offset = 0,
    kind: Literal["income", "red"] = "income",
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
) -> JsonObject:
    return evidence_page(db, context, MarginQuery(
        order_no=order_no, basis=basis, period=period, include_expedite=include_expedite,
        policy_version=policy_version, limit=limit, offset=offset,
    ), fact_version, start=start, end=end, kind=kind)


@router.get("/revenue-sources")
def revenue_sources(context: WebContext, db: Database) -> JsonObject:
    return source_options(db, context)


@router.get("/cost-metric")
def metric(
    context: WebContext, db: Database, request: Request, period: date,
    candidate: Literal["verified_cost", "expedite_cost"], order_no: Label | None = None, region: Label | None = None,
) -> JsonObject:
    service: Margin = request.app.state.margin
    return service.cost_metric(db, context, period, candidate, order_no=order_no, region=region)


@router.put("/revenue-sources")
def write_revenue_source(form: RevenueSourceCommand, context: WebContext, db: Database) -> JsonObject:
    try:
        result = configure_revenue(db, context, form)
        db.commit()
    except HTTPException as error:
        log_rejected(db, context, error.status_code)
        raise
    return result


@router.get("/orders/{order_no}/snapshot-basis")
def snapshot_basis(order_no: Label, period: date, context: WebContext, db: Database) -> JsonObject:
    signed, aligned, version = closing_basis(db, context, order_no, period)
    return {"amounts": {key: str(money(value)) if value is not None else None for key, value in signed.items()},
            "red_aligned": aligned, "book_version": version}


@router.post("/orders/{order_no}/snapshots", status_code=201)
def create_snapshot(order_no: Label, form: SnapshotCommand, context: WebContext, db: Database) -> JsonObject:
    try:
        result = seal_month(db, context, order_no, form)
        db.commit()
    except HTTPException as error:
        log_rejected(db, context, error.status_code)
        raise
    return result


@router.get("/policy")
def read_policy(context: WebContext, db: Database) -> PolicyView:
    return get_policy(db, require(context, READ))


@router.get("/policy/transfer-draft")
def read_transfer_draft(context: WebContext, db: Database) -> PolicyView | None:
    workspace = require(context, DECIDE)
    row = db.get(PolicyDraft, workspace)
    if row is None:
        return None
    return PolicyView(
        version=get_policy(db, workspace).version, basis=row.basis,
        include_expedite=row.include_expedite, redline=Decimal(row.redline),
    )


def log_rejected(db: Database, context: WebContext, status: int) -> None:
    db.rollback()
    audit(db, context.user_id, context.workspace_id, "margin.write_denied", after={"status": status})
    db.commit()


@router.put("/policy")
def write_policy(form: PolicyCommand, context: WebContext, db: Database) -> PolicyView:
    try:
        result = save_policy(db, context, form)
        db.commit()
    except HTTPException as error:
        log_rejected(db, context, error.status_code)
        raise
    return result


@router.put("/orders/{order_no}/costs")
def write_cost(order_no: Label, form: CostCommand, context: WebContext, db: Database, request: Request) -> MarginRow:
    stops: StopPort = request.app.state.stops
    try:
        result = save_cost(db, context, stops, order_no, form)
        db.commit()
    except HTTPException as error:
        log_rejected(db, context, error.status_code)
        raise
    return result


@router.get("/history")
def list_history(
    context: WebContext, db: Database, q: Search = None, status: HistoryStatus | None = None,
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
    limit: Limit = 20, offset: Offset = 0,
):
    require(context, READ)
    rows = history_rows(db, context)
    if q:
        rows = rows.where(History.order_no.icontains(q, autoescape=True))
    if status is not None:
        rows = rows.where(History.status == status)
    if start is not None:
        rows = rows.where(History.created_at >= start)
    if end is not None:
        rows = rows.where(History.created_at <= end)
    authorized = rows.cte()
    totals = select(func.count().label("total")).select_from(authorized).subquery()
    page = select(authorized).order_by(
        authorized.c.created_at.desc(), authorized.c.id.desc(),
    ).limit(limit).offset(offset).subquery()
    event = aliased(History, page)
    finance = company_finance_condition(context).label("private_evidence")
    result = db.execute(select(event, totals.c.total, finance).select_from(totals.outerjoin(page, true())).order_by(
        page.c.created_at.desc(), page.c.id.desc(),
    )).all()
    return {"items": [view(row, private=private) for row, _, private in result if row is not None],
            "total": result[0].total, "limit": limit, "offset": offset}


def view(row: History, *, private: bool) -> HistoryView:
    from app.modules.system.models import as_utc

    before, after = row.before, row.after
    if row.status == "costs" and not private:
        before = cast(JsonObject | None, published_point(before, private=False))
        after = cast(JsonObject, published_point(after, private=False))
    return HistoryView.model_validate({
        "id": row.id, "order_no": row.order_no, "status": row.status, "actor_id": row.actor_id,
        "before": before, "after": after, "created_at": as_utc(row.created_at),
    })


@router.get("/history/{event_id}")
def read_history(event_id: Id, context: WebContext, db: Database) -> HistoryView:
    require(context, READ)
    statement = history_rows(db, context).where(History.id == event_id).add_columns(company_finance_condition(context))
    result = db.execute(statement).one_or_none()
    if result is None:
        raise HTTPException(404, "没有找到可见毛利历史")
    row, private = result
    return view(row, private=private)
