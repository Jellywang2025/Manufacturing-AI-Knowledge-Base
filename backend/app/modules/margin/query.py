from calendar import monthrange
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from typing import Any

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import Numeric, and_, case, cast, false, func, literal, null, or_, select, true
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import CTE

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import _decode, _encode
from app.modules.analytics.overview_service import business_date
from app.modules.knowledge.contract_list_queries import prepare_sqlite
from app.modules.margin.models import Cost, Policy, RevenueSource, Snapshot
from app.modules.margin.schemas import READ, PolicyView
from app.modules.margin.sources import (
    MarginWarehouse,
    business_day,
    invoices,
    order_entries,
    ordered_invoices,
    orders,
    payments,
    period_rows,
    raw_cents,
    red_totals,
    totals,
    witnesses,
)
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.spec07_ports import JsonObject, MarginQuery, MarginResult, MarginRow
from margin_domain_pack import COMPONENTS, MARGIN_COST_METRIC, MISSING_REASONS, REVENUE_LABELS
from ontology_core.metric_evaluation import evaluate_metric
from otc_domain_pack.mapping_schemas import Draft


def get_policy(db: Session, workspace: int) -> PolicyView:
    stored = db.get(Policy, workspace, populate_existing=True)
    return PolicyView.model_validate(stored, from_attributes=True) if stored else PolicyView()


@contextmanager
def warehouse(db: Session, context: PermissionContext) -> Iterator[MarginWarehouse | None]:
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        yield None
        return
    draft = Draft.model_validate(mapping.public_draft)
    tables = {binding.source.table_name for binding in draft.bindings
              if binding.object in {"sales_orders", "contracts", "invoices", "payments"}}
    with read_landed_catalog(db, context, source_tables=tables) as catalog:
        prepare_sqlite(catalog)
        catalog.register_sqlite_function("margin_cents", 1, raw_cents)
        catalog.register_sqlite_function(
            "margin_witness", 1, lambda value: sha256(value.encode()).hexdigest() if value is not None else None,
        )
        source = MarginWarehouse(catalog, context, mapping, draft=draft)
        registered = db.scalars(select(RevenueSource).where(
            RevenueSource.workspace_id == context.selected_workspace(), RevenueSource.mapping_id == mapping.id,
        )).all()
        source.revenue_fields = {(row.basis, row.table_name): row.amount_field for row in registered}
        source.red_references = {row.table_name: row.red_reference_field for row in registered
                                 if row.basis == "invoice" and row.red_reference_field}
        source.approval_revision = sha256(dumps([
            (row.basis, row.table_name, row.amount_field, row.red_reference_field, row.revision)
            for row in sorted(registered, key=lambda value: (value.basis, value.table_name))
        ]).encode()).hexdigest()
        yield source


def money(value: int | Decimal) -> Decimal:
    return Decimal(value).scaleb(-2)


def optional_money(value: int | None) -> Decimal | None:
    return None if value is None else money(value)


def rate(margin: Decimal | None, revenue: Decimal | None) -> Decimal | None:
    return margin / revenue if margin is not None and revenue else None


def anchor(source: str, identifier: str, field: str, **extra: Any) -> JsonObject:
    return {"source": source, "record_id": identifier, "field": field, **extra}


def report_rows(
    source: MarginWarehouse, original: CTE, query: MarginQuery, policy: PolicyView,
    *, search: str | None = None, start: date | None = None, end: date | None = None,
) -> CTE:
    basis = query.basis or policy.basis
    include = policy.include_expedite if query.include_expedite is None else query.include_expedite
    workspace = source.context.selected_workspace()
    condition = (
        (Cost.workspace_id == workspace) & (Cost.order_no == original.c.number)
        & (Cost.source_batch == original.c.batch) & (Cost.source_position == original.c.position)
        & (Cost.source_witness.is_(None) | (Cost.source_witness == original.c.order_witness))
    )
    base = original.outerjoin(Cost, condition)
    period = query.period.replace(day=1) if query.period else None
    closed = period is not None and period != business_date().replace(day=1)
    selected = original.c.contract_amount
    source_count, source_witness = original.c.order_rows, original.c.order_witness
    red_witness: Any = null()
    red_linked: Any = literal(True)
    invoice_table = invoices(source)
    bills = ordered_invoices(source, original, invoice_table) if invoice_table is not None else None
    if bills is not None:
        red = red_totals(source, bills)
        base = base.outerjoin(red, red.c.number == original.c.number)
        red_witness, red_linked = red.c.witness, red.c.linked == 1
    if basis != "contract":
        records = bills if basis == "invoice" else payments(source, bills) if bills is not None else None
        selected, source_count, source_witness = null(), literal(0), null()
        if records is not None:
            revenue = totals(source, period_rows(source, records, period, start=start, end=end),
                             require_date=period is not None or start is not None or end is not None)
            base = base.outerjoin(revenue, revenue.c.number == original.c.number)
            selected, source_count, source_witness = revenue.c.revenue, revenue.c.entries, revenue.c.witness
    if period is not None:
        base = base.outerjoin(Snapshot, and_(
            Snapshot.workspace_id == workspace, Snapshot.order_no == original.c.number,
            Snapshot.period == period, Snapshot.source_batch == original.c.batch,
            Snapshot.source_position == original.c.position,
        ))
        archived = Snapshot.order_no.is_not(None)
    else:
        archived = literal(False)

    def choose(live: Any, historical: Any):
        return case((archived, historical), else_=null() if closed else live) if period is not None else live

    revenue_amt = choose(selected, getattr(Snapshot, basis))
    cost = choose(Cost.cost, Snapshot.cost)
    live_alignment = and_(
        func.coalesce(Cost.red_aligned, true()),
        or_(red_witness.is_(None), and_(red_linked, Cost.red_witness == red_witness)),
    )
    aligned = choose(live_alignment, Snapshot.red_aligned)
    expedite = func.coalesce(choose(Cost.expedite, Snapshot.expedite), 0)
    freight = func.coalesce(choose(Cost.freight, Snapshot.freight), 0)
    discount = func.coalesce(choose(Cost.discount, Snapshot.discount), 0)
    region = case((archived, Snapshot.region), else_=Cost.region) if period is not None else Cost.region
    valid = and_(original.c.coherent == 1, revenue_amt.is_not(None), cost.is_not(None), func.coalesce(aligned, false()))
    margin = case((valid, revenue_amt - cost - (expedite if include else 0) - discount), else_=null())
    facts = select(
        original.c.number, original.c.contract, original.c.origin, original.c.batch,
        original.c.position, original.c.raw_no, original.c.contract_batch, original.c.contract_position,
        original.c.contract_origin, original.c.contract_witness, original.c.order_witness, original.c.coherent,
        original.c.signed_on, region.label("region"), archived.label("archived"),
        revenue_amt.label("revenue"),
        case((archived, 0), else_=source_count).label("source_count"),
        case((archived, null()), else_=source_witness).label("source_witness"),
        case((archived, null()), else_=red_witness).label("red_witness"), red_linked.label("red_linked"),
        cost.label("cost"), expedite.label("expedite"), freight.label("freight"), discount.label("discount"),
        func.coalesce(aligned, false()).label("aligned"),
        func.nullif(choose(Cost.evidence, Snapshot.evidence), "").label("basis_note"),
        func.coalesce(Cost.version, 0).label("revision"),
        Cost.proposal_id, Cost.evaluated_fact, margin.label("profit"),
        (cast(margin, Numeric(38, 14)) / func.nullif(cast(revenue_amt, Numeric(38, 14)), 0)).label("rank_rate"),
    ).select_from(base)
    ordered_day = business_day(source, original.c.signed_on)
    if period is not None:
        facts = facts.where(archived | (func.substr(func.concat(ordered_day, ""), 1, 7) == period.isoformat()[:7])
                            | ((source_count > 0) if basis != "contract" else false()))
    if search:
        facts = facts.where(
            original.c.number.icontains(_encode(search), autoescape=True)
            | original.c.contract.icontains(_encode(search), autoescape=True)
        )
    if query.region:
        facts = facts.where(region == query.region)
    if basis == "contract" and start:
        facts = facts.where(func.concat(ordered_day, "") >= start.isoformat())
    if basis == "contract" and end:
        facts = facts.where(func.concat(ordered_day, "") <= end.isoformat())
    if basis != "contract" and (start or end):
        facts = facts.where(archived | (source_count > 0))
    return facts.cte()


def row_view(
    item: RowMapping, query: MarginQuery, policy: PolicyView, mapping_id: int, approval_revision: str,
) -> MarginRow:
    basis = query.basis or policy.basis
    include = policy.include_expedite if query.include_expedite is None else query.include_expedite
    number = str(_decode(item["number"]))
    reasons = [
        MISSING_REASONS[key] for key, absent in (
            ("cost", item["cost"] is None), ("revenue", item["revenue"] is None),
            ("red", (item["aligned"] is False or item["aligned"] == 0)
             and (not query.period or item["archived"] or query.period.replace(day=1) == business_date().replace(day=1))),
        ) if absent
    ]
    if not item["coherent"]:
        reasons.append("销售订单、明细或合同归属有歧义")
    if query.period and not item["archived"] and query.period.replace(day=1) != business_date().replace(day=1):
        reasons.append("该月缺少已封存毛利依据")
    version_fields = (
        mapping_id, policy.version, approval_revision, item["order_witness"], item["contract_witness"],
        item["contract_position"], item["revision"], basis, include, item["revenue"],
        item["source_witness"], item["red_witness"], item["source_count"], item["cost"], item["expedite"],
        item["freight"], item["discount"], item["aligned"], item["basis_note"],
        query.period.replace(day=1).isoformat() if query.period else None,
    )
    revision = sha256(dumps(version_fields, default=str).encode()).hexdigest()
    revenue, profit = optional_money(item["revenue"]), optional_money(item["profit"])
    evidence = [
        anchor(item["origin"], str(_decode(item["raw_no"])), "sales_order_no",
               batch=item["batch"], position=item["position"]),
    ]
    if item["contract_origin"]:
        evidence.append(anchor(item["contract_origin"], str(_decode(item["contract"])), "contract_no",
                               batch=item["contract_batch"], position=item["contract_position"]))
    if item["red_witness"]:
        evidence.append(anchor("margin_red_basis", number, "red_aligned", witness=item["red_witness"],
                               originals_matched=bool(item["red_linked"])))
    if item["basis_note"]:
        origin = "margin_snapshot" if item["archived"] else "margin_cost"
        identifier = f"{number}@{query.period:%Y-%m}" if item["archived"] and query.period else number
        evidence += [anchor(origin, identifier, key, reference=item["basis_note"]) for key in (
            "cost", "expedite", "freight", "discount", "red_aligned",
        )]
    if not item["archived"] and revenue is not None:
        field = {"contract": "order_amount", "invoice": "invoice_amount", "received": "payment_amount"}[basis]
        evidence.append(anchor("margin_order_basis", number, field, witness=item["source_witness"],
                               records=item["source_count"], fact_version=revision))
    return MarginRow(
        order_no=number, status="missing_basis" if reasons else "valid", fact_version=revision,
        policy_version=policy.version, basis=basis, include_expedite=include, revenue=revenue,
        cost=optional_money(item["cost"]), expedite=money(item["expedite"]),
        freight=money(item["freight"]), discount=money(item["discount"]),
        margin=profit, margin_rate=rate(profit, revenue), reasons=reasons, evidence=evidence,
        proposal_id=item["proposal_id"] if item["evaluated_fact"] == revision and not reasons else None,
    )


def aggregate(source: MarginWarehouse, rows: CTE):
    valid = rows.c.profit.is_not(None)
    return select(
        func.count().label("row_count"), func.count(rows.c.profit).label("valid_count"),
        func.sum(rows.c.profit).label("sum_margin"),
        func.sum(case((~valid, rows.c.revenue), else_=None)).label("sum_pending_revenue"),
        witnesses(source, func.concat(
            rows.c.number, ":", rows.c.order_witness, ":", rows.c.contract_witness, ":",
            rows.c.source_witness, ":", rows.c.red_witness, ":", rows.c.revision, ":", rows.c.profit,
            ":", rows.c.basis_note,
        ), rows.c.number).label("aggregate_witness"),
        *(func.sum(case((valid, rows.c[name]), else_=None)).label(f"sum_{name}")
          for name in ("revenue", "cost", "expedite", "freight", "discount")),
    ).select_from(rows).cte()


def read_page(
    db: Session, source: MarginWarehouse, original: CTE, query: MarginQuery, policy: PolicyView,
    *, search: str | None, status: str | None, start: date | None, end: date | None,
) -> MarginResult:
    rows = report_rows(source, original, query, policy, search=search, start=start, end=end)
    if status:
        rows = select(rows).where(rows.c.profit.is_not(None) if status == "valid"
                                  else rows.c.profit.is_(None)).cte()
    totals_ = aggregate(source, rows)
    sort = "profit" if query.metric in {"margin", "margin_change"} else "rank_rate"
    page = select(rows).order_by(
        rows.c[sort].desc().nulls_last(), rows.c.number,
    ).limit(query.limit).offset(query.offset).cte()
    result = db.execute(select(totals_, page).select_from(
        totals_.outerjoin(page, true()),
    ).order_by(page.c[sort].desc().nulls_last(), page.c.number)).mappings().all()
    summary = result[0]
    items = [row_view(item, query, policy, source.mapping.id, source.approval_revision)
             for item in result if item["number"] is not None]
    basis = query.basis or policy.basis

    def measure(key: str, value: Decimal | None) -> JsonObject:
        label = REVENUE_LABELS[basis] if key == "revenue" else COMPONENTS[key]
        return {"code": key, "label": label, "value": None if value is None else str(value)}

    breakdown = [measure(key, optional_money(summary[f"sum_{key}"])) for key in (
        "revenue", "cost", "expedite", "freight", "discount", "pending_revenue",
    )]
    total_margin = optional_money(summary["sum_margin"])
    total_rate = rate(total_margin, optional_money(summary["sum_revenue"]))
    evidence = [point for item in items for point in item.evidence]
    if summary["aggregate_witness"]:
        evidence.append(anchor(
            "margin_aggregate", summary["aggregate_witness"], "authorized_query",
            policy_version=policy.version,
            query=query.model_dump(mode="json", exclude={"limit", "offset"}),
            q=search, status=status, start=str(start) if start else None, end=str(end) if end else None,
            orders=summary["row_count"],
        ))
    if query.metric == "margin_change" and query.period != date.min:
        month = (query.period or date.today()).replace(day=1)
        previous = (month - timedelta(days=1)).replace(day=1)
        past = query.model_copy(update={"period": previous, "metric": "margin", "offset": 0})
        def previous_day(value: date | None) -> date | None:
            if value is None or value.year == 1 and value.month == 1:
                return None
            month = value.replace(day=1) - timedelta(days=1)
            return month.replace(day=min(value.day, monthrange(month.year, month.month)[1]))

        then = read_page(db, source, original, past, policy, search=search, status=status,
                         start=previous_day(start), end=previous_day(end))
        breakdown.extend((
            measure("margin_change", total_margin - then.margin
                    if total_margin is not None and then.margin is not None else None),
            measure("margin_rate_change", total_rate - then.margin_rate
                    if total_rate is not None and then.margin_rate is not None else None),
        ))
        old_expedite = next(item["value"] for item in then.breakdown if item["code"] == "expedite")
        breakdown.append(measure("expedite_change", (
            money(summary["sum_expedite"]) - Decimal(old_expedite)
            if summary["sum_expedite"] is not None and isinstance(old_expedite, str) else None
        ) if (policy.include_expedite if query.include_expedite is None else query.include_expedite) else Decimal(0)))
        evidence.extend(then.evidence)
    return MarginResult(
        items=items, total=summary["row_count"], limit=query.limit, offset=query.offset,
        valid_count=summary["valid_count"], missing_count=summary["row_count"] - summary["valid_count"],
        margin=total_margin, margin_rate=total_rate, breakdown=breakdown, evidence=evidence,
        policy_version=policy.version,
    )


class Margin:
    def query(self, db: Session, context: PermissionContext, query: MarginQuery) -> MarginResult:
        return get_result(db, context, query)

    def cost_metric(
        self, db: Session, context: PermissionContext, period: date, candidate: str,
        *, order_no: str | None = None, region: str | None = None,
    ) -> JsonObject:
        if context.is_fde_admin or not context.allows(READ):
            raise HTTPException(403, "当前账号缺少毛利操作权限")
        selected = next((row for row in MARGIN_COST_METRIC.candidates if row.code == candidate), None)
        if selected is None:
            raise HTTPException(422, "毛利行业包未登记该口径")
        period = period.replace(day=1)
        policy = get_policy(db, context.selected_workspace())
        with warehouse(db, context) as source:
            visible = orders(source, READ, number=order_no) if source is not None else None
            if source is None or visible is None:
                if order_no:
                    raise HTTPException(404, "没有找到可见销售订单")
                return {"items": [], "missing": 0, "candidate": candidate}
            if order_no and db.scalar(select(visible.c.number).limit(1)) is None:
                raise HTTPException(404, "没有找到可见销售订单")
            query = MarginQuery(order_no=order_no, period=period, region=region)
            facts = report_rows(source, visible, query, policy)
            projected = select(facts.c.number, facts.c.cost, facts.c.expedite,
                               facts.c.basis_note, facts.c.region, facts.c.aligned, facts.c.coherent).execution_options(yield_per=256)
            with db.execute(projected) as rows:
                points, missing = evaluate_metric(
                    MARGIN_COST_METRIC, selected, ({
                        "period": period, "sales_order_no": row.number, "region": row.region,
                        "basis_note": row.basis_note,
                        "cost": optional_money(row.cost) if row.aligned and row.coherent else None,
                        "expedite": money(row.expedite) if row.cost is not None and row.aligned and row.coherent else None,
                    } for row in rows),
                    start_on=period, end_on=period,
                    parse_date=lambda value: value if isinstance(value, date) else None,
                    parse_number=lambda value: value if isinstance(value, Decimal) else None,
                )
            return {"candidate": candidate, "missing": missing, "items": [
                {"period": entry.date.isoformat(), "value": str(entry.value) if entry.value is not None else None,
                 "evidence_count": entry.evidence_count} for entry in points
            ]}


def get_result(
    db: Session, context: PermissionContext, query: MarginQuery, *,
    permission: str = READ, search: str | None = None, status: str | None = None,
    start: date | None = None, end: date | None = None,
) -> MarginResult:
    if context.is_fde_admin or not context.allows(permission):
        raise HTTPException(403, "当前账号缺少毛利操作权限")
    policy = get_policy(db, context.selected_workspace())
    if query.policy_version is not None and query.policy_version != policy.version:
        raise HTTPException(409, "毛利裁决已变化，请刷新后重算")
    if query.metric == "margin_change" and query.period is None:
        query = query.model_copy(update={"period": business_date().replace(day=1)})
    with warehouse(db, context) as source:
        original = orders(source, permission, number=query.order_no) if source is not None else None
        if source is not None and original is not None:
            result = read_page(db, source, original, query, policy, search=search, status=status, start=start, end=end)
            if query.order_no and not result.total and db.scalar(select(original.c.number).limit(1)) is None:
                raise HTTPException(404, "没有找到可见销售订单")
            return result
    if query.order_no:
        raise HTTPException(404, "没有找到可见销售订单")
    return MarginResult(
        items=[], total=0, limit=query.limit, offset=query.offset, valid_count=0, missing_count=0,
        margin=None, margin_rate=None, breakdown=[], evidence=[], policy_version=policy.version,
    )


def one(db: Session, context: PermissionContext, number: str, *, permission: str = READ) -> MarginRow:
    result = get_result(db, context, MarginQuery(order_no=number, limit=1), permission=permission)
    return result.items[0]


def evidence_page(
    db: Session, context: PermissionContext, query: MarginQuery, fact_version: str,
    *, start: date | None = None, end: date | None = None,
) -> JsonObject:
    one_query = query.model_copy(update={"limit": 1, "offset": 0})
    result = get_result(db, context, one_query, start=start, end=end)
    if not result.items or result.items[0].fact_version != fact_version:
        raise HTTPException(409, "毛利依据已变，请重新查询")
    item = result.items[0]
    static: list[JsonValue] = [point for point in item.evidence if point["source"] == "margin_snapshot"]
    entries: list[JsonObject] = []
    if static:
        return {"items": static[query.offset:query.offset + query.limit], "total": len(static),
                "limit": query.limit, "offset": query.offset}
    with warehouse(db, context) as source:
        root = orders(source, READ, number=query.order_no) if source is not None else None
        if source is not None and root is not None:
            if item.basis == "contract":
                ledger = order_entries(source, root)
            else:
                raw = invoices(source)
                bills = ordered_invoices(source, root, raw) if raw is not None else None
                ledger = bills if item.basis == "invoice" else payments(source, bills) if bills is not None else None
            if ledger is not None:
                if item.basis != "contract":
                    period = query.period.replace(day=1) if query.period else None
                    ledger = period_rows(source, ledger, period, start=start, end=end)
                fields = select(ledger.c.origin, ledger.c.entry, ledger.c.batch, ledger.c.position,
                                ledger.c.cents, ledger.c.posted_on).where(ledger.c.usable == 1).subquery()
                total = db.scalar(select(func.count()).select_from(fields)) or 0
                page = select(fields).order_by(fields.c.origin, fields.c.batch, fields.c.position, fields.c.entry)
                entries = [
                    anchor(row.origin, str(_decode(row.entry)),
                           source.revenue_fields.get((item.basis, row.origin)) or item.basis, batch=row.batch,
                           position=row.position, value=str(money(row.cents)) if row.cents is not None else None,
                           business_date=row.posted_on)
                    for row in db.execute(page.offset(query.offset).limit(query.limit))
                ]
                # READ COMMITTED 下分页解析期间到仓的流水必须使旧凭据失效。
                newest = get_result(db, context, one_query, start=start, end=end)
                if not newest.items or newest.items[0].fact_version != fact_version:
                    raise HTTPException(409, "毛利依据已变，请重新查询")
                return {"items": [*entries], "total": total, "limit": query.limit, "offset": query.offset}
    return {"items": [*entries], "total": 0, "limit": query.limit, "offset": query.offset}
