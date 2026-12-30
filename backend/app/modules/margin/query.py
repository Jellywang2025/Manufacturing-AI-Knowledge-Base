from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from typing import Any

from fastapi import HTTPException
from sqlalchemy import Float, and_, case, cast, func, literal, null, select, true
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import CTE

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import _decode, _encode
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.margin.models import Cost, Policy, Snapshot
from app.modules.margin.schemas import READ, PolicyView
from app.modules.margin.sources import amount, ledger, orders, raw_cents, totals
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.spec07_ports import JsonObject, MarginQuery, MarginResult, MarginRow
from margin_domain_pack import COMPONENTS, MISSING_REASONS, REVENUE_LABELS
from otc_domain_pack.mapping_schemas import Draft


def get_policy(db: Session, workspace: int) -> PolicyView:
    stored = db.get(Policy, workspace, populate_existing=True)
    return PolicyView.model_validate(stored, from_attributes=True) if stored else PolicyView()


@contextmanager
def warehouse(db: Session, context: PermissionContext) -> Iterator[AnalyticsWarehouse | None]:
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        yield None
        return
    draft = Draft.model_validate(mapping.public_draft)
    tables = {binding.source.table_name for binding in draft.bindings
              if binding.object in {"sales_orders", "contracts", "invoices", "payments"}}
    with read_landed_catalog(db, context, source_tables=tables) as catalog:
        catalog.register_sqlite_function("margin_cents", 1, raw_cents)
        yield AnalyticsWarehouse(catalog, context, mapping, draft=draft)


def money(value: int | Decimal) -> Decimal:
    return Decimal(value).scaleb(-2)


def optional_money(value: int | None) -> Decimal | None:
    return None if value is None else money(value)


def rate(margin: Decimal | None, revenue: Decimal | None) -> Decimal | None:
    return margin / revenue if margin is not None and revenue else None


def anchor(source: str, identifier: str, field: str, **extra: Any) -> JsonObject:
    return {"source": source, "record_id": identifier, "field": field, **extra}


def report_rows(
    source: AnalyticsWarehouse, original: CTE, query: MarginQuery, policy: PolicyView,
    *, search: str | None = None, start: date | None = None, end: date | None = None,
) -> CTE:
    basis = query.basis or policy.basis
    include = policy.include_expedite if query.include_expedite is None else query.include_expedite
    workspace = source.context.selected_workspace()
    condition = (
        (Cost.workspace_id == workspace) & (Cost.order_no == original.c.number)
        & (Cost.source_batch == original.c.batch) & (Cost.source_position == original.c.position)
    )
    base = original.outerjoin(Cost, condition)
    current = amount(source, original.c.contract_amount)
    selected = current
    source_count, source_batch = literal(1), original.c.batch
    source_entry, source_origin = original.c.raw_no, original.c.origin
    if basis != "contract":
        records = ledger(source, original, received=basis == "received")
        selected, source_count, source_batch = null(), literal(0), null()
        source_entry, source_origin = null(), null()
        if records is not None:
            revenue = totals(source, records)
            base = base.outerjoin(revenue, revenue.c.number == original.c.number)
            selected, source_count, source_batch = revenue.c.revenue, revenue.c.entries, revenue.c.last_batch
            source_entry, source_origin = revenue.c.entry, revenue.c.origin
    period = query.period.replace(day=1) if query.period else None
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
        return case((archived, historical), else_=live) if period is not None else live

    revenue_amt = choose(selected, getattr(Snapshot, basis))
    cost = choose(Cost.cost, Snapshot.cost)
    aligned = choose(Cost.red_aligned, Snapshot.red_aligned)
    expedite = func.coalesce(choose(Cost.expedite, Snapshot.expedite), 0)
    freight = func.coalesce(choose(Cost.freight, Snapshot.freight), 0)
    discount = func.coalesce(choose(Cost.discount, Snapshot.discount), 0)
    region = choose(Cost.region, Snapshot.region)
    valid = and_(revenue_amt.is_not(None), cost.is_not(None), func.coalesce(aligned, true()))
    margin = case((valid, revenue_amt - cost - (expedite if include else 0) - discount), else_=null())
    facts = select(
        original.c.number, original.c.contract, original.c.origin, original.c.batch,
        original.c.position, original.c.raw_no, original.c.contract_batch, original.c.contract_position,
        original.c.signed_on, region.label("region"), archived.label("archived"),
        revenue_amt.label("revenue"), source_count.label("source_count"), source_batch.label("revenue_batch"),
        source_entry.label("revenue_entry"), source_origin.label("revenue_origin"),
        cost.label("cost"), expedite.label("expedite"), freight.label("freight"), discount.label("discount"),
        func.coalesce(aligned, true()).label("aligned"),
        choose(Cost.evidence, Snapshot.evidence).label("basis_note"),
        func.coalesce(Cost.version, 0).label("revision"),
        Cost.proposal_id, Cost.evaluated_fact, margin.label("profit"),
        (cast(margin, Float) / func.nullif(cast(revenue_amt, Float), 0)).label("rank_rate"),
    ).select_from(base)
    if period is not None:
        facts = facts.where(archived | (func.substr(original.c.signed_on, 1, 7) == period.isoformat()[:7]))
    if search:
        facts = facts.where(
            original.c.number.icontains(_encode(search), autoescape=True)
            | original.c.contract.icontains(_encode(search), autoescape=True)
        )
    if query.region:
        facts = facts.where(region == query.region)
    if start:
        facts = facts.where(func.substr(original.c.signed_on, 1, 10) >= start.isoformat())
    if end:
        facts = facts.where(func.substr(original.c.signed_on, 1, 10) <= end.isoformat())
    return facts.cte()


def row_view(
    item: RowMapping, query: MarginQuery, policy: PolicyView, mapping_id: int,
) -> MarginRow:
    basis = query.basis or policy.basis
    include = policy.include_expedite if query.include_expedite is None else query.include_expedite
    number = str(_decode(item["number"]))
    reasons = [
        MISSING_REASONS[key] for key, absent in (
            ("cost", item["cost"] is None), ("revenue", item["revenue"] is None),
            ("red", item["aligned"] is False or item["aligned"] == 0),
        ) if absent
    ]
    version_fields = (
        mapping_id, policy.version, item["batch"], item["position"], item["contract_batch"],
        item["contract_position"], item["revision"], basis, include, item["revenue"],
        item["revenue_batch"], item["revenue_entry"], item["source_count"], item["cost"], item["expedite"],
        item["freight"], item["discount"], item["aligned"],
        query.period.isoformat() if item["archived"] and query.period else None,
    )
    revision = sha256(dumps(version_fields, default=str).encode()).hexdigest()
    revenue, profit = optional_money(item["revenue"]), optional_money(item["profit"])
    evidence = [
        anchor(item["origin"], str(_decode(item["raw_no"])), "sales_order_no",
               batch=item["batch"], position=item["position"]),
        anchor("contracts", str(_decode(item["contract"])), "contract_no",
               batch=item["contract_batch"], position=item["contract_position"]),
    ]
    if item["basis_note"]:
        origin = "margin_snapshot" if item["archived"] else "margin_cost"
        identifier = f"{number}@{query.period:%Y-%m}" if item["archived"] and query.period else number
        evidence += [anchor(origin, identifier, key, reference=item["basis_note"]) for key in (
            "cost", "expedite", "freight", "discount", "red_aligned",
        )]
    if not item["archived"] and revenue is not None:
        field = {"contract": "order_amount", "invoice": "invoice_amount", "received": "payment_amount"}[basis]
        evidence.append(anchor(item["revenue_origin"], str(_decode(item["revenue_entry"])), field,
                               batch=item["revenue_batch"], records=item["source_count"]))
    return MarginRow(
        order_no=number, status="missing_basis" if reasons else "valid", fact_version=revision,
        policy_version=policy.version, basis=basis, include_expedite=include, revenue=revenue,
        cost=optional_money(item["cost"]), expedite=money(item["expedite"]),
        freight=money(item["freight"]), discount=money(item["discount"]),
        margin=profit, margin_rate=rate(profit, revenue), reasons=reasons, evidence=evidence,
        proposal_id=item["proposal_id"] if item["evaluated_fact"] == revision and not reasons else None,
    )


def aggregate(rows: CTE):
    valid = rows.c.profit.is_not(None)
    return select(
        func.count().label("row_count"), func.count(rows.c.profit).label("valid_count"),
        func.sum(rows.c.profit).label("sum_margin"),
        func.sum(case((~valid, rows.c.revenue), else_=None)).label("sum_pending_revenue"),
        *(func.sum(case((valid, rows.c[name]), else_=None)).label(f"sum_{name}")
          for name in ("revenue", "cost", "expedite", "freight", "discount")),
    ).select_from(rows).cte()


def read_page(
    db: Session, source: AnalyticsWarehouse, original: CTE, query: MarginQuery, policy: PolicyView,
    *, search: str | None, status: str | None, start: date | None, end: date | None,
) -> MarginResult:
    rows = report_rows(source, original, query, policy, search=search, start=start, end=end)
    if status:
        rows = select(rows).where(rows.c.profit.is_not(None) if status == "valid"
                                  else rows.c.profit.is_(None)).cte()
    totals_ = aggregate(rows)
    sort = "profit" if query.metric in {"margin", "margin_change"} else "rank_rate"
    page = select(rows).order_by(
        rows.c[sort].desc().nulls_last(), rows.c.number,
    ).limit(query.limit).offset(query.offset).cte()
    result = db.execute(select(totals_, page).select_from(
        totals_.outerjoin(page, true()),
    ).order_by(page.c[sort].desc().nulls_last(), page.c.number)).mappings().all()
    summary = result[0]
    items = [row_view(item, query, policy, source.mapping.id) for item in result if item["number"] is not None]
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
    if query.metric == "margin_change":
        month = (query.period or date.today()).replace(day=1)
        previous = (month - timedelta(days=1)).replace(day=1)
        past = query.model_copy(update={"period": previous, "metric": "margin", "offset": 0})
        then = read_page(db, source, original, past, policy, search=search, status=status, start=None, end=None)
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
        from app.modules.analytics.overview_service import business_date

        query = query.model_copy(update={"period": business_date().replace(day=1)})
    with warehouse(db, context) as source:
        original = orders(source, permission, number=query.order_no) if source is not None else None
        if source is not None and original is not None:
            if query.order_no and db.scalar(select(original.c.number).limit(1)) is None:
                raise HTTPException(404, "没有找到可见销售订单")
            return read_page(db, source, original, query, policy, search=search, status=status, start=start, end=end)
    if query.order_no:
        raise HTTPException(404, "没有找到可见销售订单")
    return MarginResult(
        items=[], total=0, limit=query.limit, offset=query.offset, valid_count=0, missing_count=0,
        margin=None, margin_rate=None, breakdown=[], evidence=[], policy_version=policy.version,
    )


def one(db: Session, context: PermissionContext, number: str, *, permission: str = READ) -> MarginRow:
    result = get_result(db, context, MarginQuery(order_no=number, limit=1), permission=permission)
    return result.items[0]
