from calendar import monthrange
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from json import dumps
from typing import Any
from typing import cast as type_cast

from fastapi import HTTPException
from pydantic import JsonValue
from sqlalchemy import Numeric, and_, case, cast, false, func, literal, null, or_, select, true
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import CTE

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.raw_warehouse import _decode, _encode
from app.modules.analytics.overview_service import business_date
from app.modules.knowledge.contract_list_queries import prepare_sqlite
from app.modules.margin.models import Cost, Policy, RevenueSource, Snapshot
from app.modules.margin.schemas import DECIDE, READ, PolicyView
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
    snapshot_access,
    totals,
    witnesses,
)
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.system.models import DataScope
from app.spec07_ports import JsonObject, MarginQuery, MarginResult, MarginRow, Revenue
from margin_domain_pack import COMPONENTS, MARGIN_COST_METRIC, MISSING_REASONS, REVENUE_LABELS
from ontology_core.metric_evaluation import evaluate_metric
from otc_domain_pack.mapping_schemas import Draft


def company_finance_condition(actor: PermissionContext):
    if actor.credential_type != "web" or actor.data_scope != DataScope.ALL or not actor.allows(DECIDE):
        return false()
    return current_web_operation_condition(actor, DECIDE, all_company=True)


def company_finance(db: Session, actor: PermissionContext) -> bool:
    return bool(db.scalar(select(company_finance_condition(actor))))


def get_policy(db: Session, workspace: int) -> PolicyView:
    stored = db.get(Policy, workspace, populate_existing=True)
    return PolicyView.model_validate(stored, from_attributes=True) if stored else PolicyView()


def warehouse_context(workspace: int) -> PermissionContext:
    """仅定位已信任后台任务的空间，零权限上下文不可返回业务行。"""
    return PermissionContext(
        workspace, None, False, (), None, frozenset(), DataScope.SELF_ONLY,
        frozenset(), frozenset(), False, "web",
    )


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
        # 历史保留原证明。票款行域定义重配后，局部读者须重新取得可核验的发布依据。
        acl_schema = sorted({
            (binding.object, binding.source.table_name, binding.fields.get("owner_user_id", ""),
             binding.fields.get("department_id", ""))
            for name in ("invoices", "payments") for binding in source.bindings(name)
        })
        source.scope_revision = sha256(dumps(acl_schema).encode()).hexdigest()
        registered = db.scalars(select(RevenueSource).where(
            RevenueSource.workspace_id == context.selected_workspace(), RevenueSource.mapping_id == mapping.id,
        )).all()
        source.revenue_fields = {(row.basis, row.table_name): row.amount_field for row in registered}
        source.red_references = {row.table_name: row.red_reference_field for row in registered
                                 if row.basis == "invoice" and row.red_reference_field}
        source.approvals = {
            (row.basis, row.table_name): {
                "mapping_id": row.mapping_id, "basis": row.basis, "table_name": row.table_name,
                "amount_field": row.amount_field, "red_reference_field": row.red_reference_field,
                "revision": row.revision, "signed_by": row.actor_id, "reference": row.reference,
            } for row in registered
        }
        ordered = sorted(source.approvals.items())
        source.approval_revision = sha256(dumps(ordered).encode()).hexdigest()
        source.invoice_revision = sha256(dumps([value for key, value in ordered if key[0] == "invoice"]).encode()).hexdigest()
        yield source


def money(value: int | Decimal) -> Decimal:
    return Decimal(value).scaleb(-2)


def optional_money(value: int | None) -> Decimal | None:
    return None if value is None else money(value)


def rate(margin: Decimal | None, revenue: Decimal | None) -> Decimal | None:
    return margin / revenue if margin is not None and revenue else None


def anchor(source: str, identifier: str, field: str, **extra: Any) -> JsonObject:
    return {"source": source, "record_id": identifier, "field": field, **extra}


def month_end(day: date) -> date:
    return day.replace(day=monthrange(day.year, day.month)[1])


def posting_cutoff(period: date | None = None, end: date | None = None) -> date:
    today = business_date()
    return min(today, month_end(period) if period is not None else today, end or today)


def normalized_period(
    query: MarginQuery, start: date | None = None, end: date | None = None,
) -> MarginQuery:
    today = business_date()
    current = today.replace(day=1)
    month = query.period.replace(day=1) if query.period is not None else None
    if start is not None and end is not None and end < start:
        raise HTTPException(422, "结束日期须在开始日期之后")
    if (month is not None and month > current) or (start is not None and start > today) or (
        end is not None and end > month_end(current)
    ):
        raise HTTPException(422, "正式毛利不支持未来期间")
    if query.metric == "margin_change":
        month = month or current
        if month == date.min:
            raise HTTPException(422, "该自然月没有可比较的上月")
    if month is not None and (month < current or query.metric == "margin_change") and (
        (start is not None and start > month) or (end is not None and end < month_end(month))
    ):
        raise HTTPException(422, "封存月份只支持完整自然月，请移除月内日期筛选或改查整月")
    return query.model_copy(update={"period": month})


def report_rows(
    source: MarginWarehouse, original: CTE, query: MarginQuery, policy: PolicyView,
    *, search: str | None = None, start: date | None = None, end: date | None = None,
) -> CTE:
    basis = query.basis or policy.basis
    include = policy.include_expedite if query.include_expedite is None else query.include_expedite
    workspace = source.context.selected_workspace()
    # 签约日用于期间、收入和毛利等多个条件。在同一授权投影中解析一次。
    original = select(original, business_day(source, original.c.signed_on).label("signed_day")).cte()
    condition = (
        (Cost.workspace_id == workspace) & (Cost.order_no == original.c.number)
        & (Cost.source_batch == original.c.batch) & (Cost.source_position == original.c.position)
        & (Cost.source_witness.is_(None) | (Cost.source_witness == original.c.order_witness))
    )
    base = original.outerjoin(Cost, condition)
    period = query.period.replace(day=1) if query.period else None
    closed = period is not None and period < business_date().replace(day=1)
    day = original.c.signed_day
    cutoff = posting_cutoff(period, end)
    selected = case((day.is_(None) | (func.concat(day, "") <= cutoff.isoformat()), original.c.contract_amount))
    source_count, source_witness = original.c.order_rows, original.c.order_witness
    red_witness: Any = null()
    red_linked: Any = literal(True)
    red_visible: Any = literal(True)
    invoice_table = invoices(source)
    bills = ordered_invoices(source, original, invoice_table, cutoff=cutoff) if invoice_table is not None else None
    if bills is not None:
        red = red_totals(source, bills)
        base = base.outerjoin(red, red.c.number == original.c.number)
        red_witness, red_linked, red_visible = red.c.witness, red.c.linked == 1, red.c.visible == 1
    if basis != "contract":
        records = bills
        if basis == "received" and bills is not None and invoice_table is not None:
            records = payments(source, original, bills, invoice_table)
        selected, source_count, source_witness = null(), literal(0), null()
        if records is not None:
            revenue = totals(source, period_rows(source, records, period, start=start, end=cutoff), require_date=True)
            base = base.outerjoin(revenue, revenue.c.number == original.c.number)
            selected, source_count, source_witness = revenue.c.revenue, revenue.c.entries, revenue.c.witness
    if period is not None:
        base = base.outerjoin(Snapshot, and_(
            Snapshot.workspace_id == workspace, Snapshot.order_no == original.c.number,
            Snapshot.period == period, Snapshot.contract_key == original.c.contract,
            original.c.coherent == 1, snapshot_access(source),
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
        original.c.number, original.c.contract,
        case((archived, literal("margin_snapshot")), else_=original.c.origin).label("origin"),
        (case((archived, Snapshot.source_batch), else_=original.c.batch) if period else original.c.batch).label("batch"),
        (case((archived, Snapshot.source_position), else_=original.c.position) if period else original.c.position).label("position"),
        case((archived, original.c.number), else_=original.c.raw_no).label("raw_no"),
        original.c.contract_batch, original.c.contract_position,
        original.c.contract_origin, choose(original.c.contract_witness, Snapshot.witness).label("contract_witness"),
        choose(original.c.order_witness, Snapshot.witness).label("order_witness"),
        original.c.coherent,
        (Snapshot.witness if period is not None else null()).label("archive_witness"),
        original.c.signed_on, region.label("region"), archived.label("archived"),
        revenue_amt.label("revenue"),
        case((archived, 0), else_=source_count).label("source_count"),
        case((archived, null()), else_=source_witness).label("source_witness"),
        case((archived, null()), else_=red_witness).label("red_witness"), red_linked.label("red_linked"),
        red_visible.label("red_visible"),
        cost.label("cost"), expedite.label("expedite"), freight.label("freight"), discount.label("discount"),
        func.coalesce(aligned, false()).label("aligned"),
        func.nullif(choose(Cost.evidence, Snapshot.witness), "").label("basis_ref"),
        func.nullif(choose(Cost.evidence, case((company_finance_condition(source.context), Snapshot.evidence))),
                    "").label("basis_note"),
        case((archived, 0), else_=func.coalesce(Cost.version, 0)).label("revision"),
        Cost.proposal_id, Cost.evaluated_fact, margin.label("profit"),
        (cast(margin, Numeric(38, 14)) / func.nullif(cast(revenue_amt, Numeric(38, 14)), 0)).label("rank_rate"),
    ).select_from(base)
    ordered_day = day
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
        facts = facts.where(archived | (func.concat(ordered_day, "") >= start.isoformat()))
    if basis == "contract" and end:
        facts = facts.where(archived | (func.concat(ordered_day, "") <= end.isoformat()))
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
    version_fields = (item["archive_witness"], policy.version, basis, include) if item["archived"] else (
        mapping_id, policy.version, approval_revision, item["order_witness"], item["contract_witness"],
        item["contract_position"], item["revision"], basis, include, item["revenue"],
        item["source_witness"], item["red_witness"], item["source_count"], item["cost"], item["expedite"],
        item["freight"], item["discount"], item["aligned"], item["basis_ref"],
        query.period.replace(day=1).isoformat() if query.period else None,
    )
    revision = sha256(dumps(version_fields, default=str).encode()).hexdigest()
    revenue, profit = optional_money(item["revenue"]), optional_money(item["profit"])
    identifier = f"{number}@{query.period:%Y-%m}" if item["archived"] and query.period else number
    evidence = [
        anchor(item["origin"], identifier if item["archived"] else str(_decode(item["raw_no"])), "sales_order_no",
               batch=item["batch"], position=item["position"]),
    ]
    if not item["archived"] and item["contract_origin"]:
        evidence.append(anchor(item["contract_origin"], str(_decode(item["contract"])), "contract_no",
                               batch=item["contract_batch"], position=item["contract_position"]))
    if item["red_witness"]:
        evidence.append(anchor("margin_red_basis", number, "red_aligned", witness=item["red_witness"] if item["red_visible"] else None,
                               originals_matched=bool(item["red_visible"] and item["red_linked"])))
    if item["archived"]:
        evidence.append(anchor("margin_snapshot", identifier, basis, period=query.period.isoformat() if query.period else None,
                               witness=item["archive_witness"], fact_version=revision))
    if item["basis_note"]:
        origin = "margin_snapshot" if item["archived"] else "margin_cost"
        evidence += [anchor(origin, identifier, key, reference=item["basis_note"]) for key in (
            "cost", "expedite", "freight", "discount", "red_aligned",
        )]
    if not item["archived"] and revenue is not None:
        field = {"contract": "order_amount", "invoice": "invoice_amount", "received": "payment_amount"}[basis]
        evidence.append(anchor("margin_order_basis", number, field, witness=item["source_witness"],
                               records=item["source_count"], fact_version=revision))
    return MarginRow(
        order_no=number, status="missing_basis" if profit is None else "valid", fact_version=revision,
        policy_version=policy.version, basis=basis, include_expedite=include, revenue=revenue,
        cost=optional_money(item["cost"]), expedite=money(item["expedite"]),
        freight=money(item["freight"]), discount=money(item["discount"]),
        margin=profit, margin_rate=rate(profit, revenue), reasons=reasons, evidence=evidence,
        proposal_id=item["proposal_id"] if item["evaluated_fact"] == revision and profit is not None else None,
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

        # 已验证比较区间覆盖完整自然月。两期各按自己的自然月截止。
        then = read_page(db, source, original, past, policy, search=search, status=status,
                         start=previous_day(start), end=previous.replace(day=monthrange(previous.year, previous.month)[1])
                         if end and end.year == month.year and end.month == month.month else previous_day(end))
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
    def preview(self, db: Session, context: PermissionContext, query: MarginQuery) -> MarginQuery:
        """展示实际口径前先核对原单行域，无需运行金额汇总。"""
        if context.is_fde_admin or not context.allows(READ):
            raise HTTPException(403, "当前账号缺少毛利操作权限")
        policy = get_policy(db, context.selected_workspace())
        if query.policy_version is not None and query.policy_version != policy.version:
            raise HTTPException(409, "毛利裁决已变化，请刷新后重算")
        if query.order_no:
            with warehouse(db, context) as source:
                visible = orders(source, READ, number=query.order_no) if source is not None else None
                if visible is None or db.scalar(select(visible.c.number).limit(1)) is None:
                    raise HTTPException(404, "没有找到可见销售订单")
        return query.model_copy(update={
            "basis": query.basis or policy.basis, "policy_version": policy.version,
            "include_expedite": policy.include_expedite if query.include_expedite is None else query.include_expedite,
        })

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
        query = normalized_period(MarginQuery(order_no=order_no, period=period, region=region))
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
            facts = report_rows(source, visible, query, policy)
            projected = select(facts.c.number, facts.c.cost, facts.c.expedite,
                               facts.c.basis_ref, facts.c.region, facts.c.aligned, facts.c.coherent).execution_options(yield_per=256)
            with db.execute(projected) as rows:
                points, missing = evaluate_metric(
                    MARGIN_COST_METRIC, selected, ({
                        "period": period, "sales_order_no": row.number, "region": row.region,
                        "basis_note": row.basis_ref,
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
    query = normalized_period(query, start, end)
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


def fiscal_approval(
    source: MarginWarehouse, basis: Revenue, origin: str, *, private: bool,
) -> JsonObject | None:
    signed = source.approvals.get((basis, origin))
    if signed is None:
        return None
    return {key: value for key, value in signed.items() if private or key not in {"signed_by", "reference"}}


def ledger_anchor(
    source: MarginWarehouse, row: RowMapping, basis: Revenue, *, red: bool = False, private: bool = False,
) -> JsonObject:
    approved = fiscal_approval(source, basis, row["origin"], private=private)
    point = anchor(
        row["origin"], str(_decode(row["entry"]) or "票据编号待核"),
        str(approved["amount_field"]) if approved else basis, batch=row["batch"], position=row["position"],
        value=str(money(row["cents"])) if row["cents"] is not None else None,
        business_date=str(row["business_day"]) if row["business_day"] is not None else None, approval=approved,
    )
    if red:
        blue = row["original_origin"]
        point.update({
            "original_matched": row["red_linked"] == 1,
            "original": None if blue is None else anchor(
                blue, str(_decode(row["original_entry"])), "invoice_no",
                batch=row["original_batch"], position=row["original_position"], value=str(money(row["original_cents"])),
                business_date=str(row["original_day"]), approval=fiscal_approval(source, "invoice", blue, private=private),
            ),
        })
    if basis == "received":
        point["invoice"] = anchor(
            row["invoice_origin"], str(_decode(row["invoice"])), "invoice_no",
            batch=row["invoice_batch"], position=row["invoice_position"],
        )
    return point


def evidence_page(
    db: Session, context: PermissionContext, query: MarginQuery, fact_version: str,
    *, start: date | None = None, end: date | None = None, kind: str = "income",
) -> JsonObject:
    one_query = query.model_copy(update={"limit": 1, "offset": 0})
    result = get_result(db, context, one_query, start=start, end=end)
    if not result.items or result.items[0].fact_version != fact_version:
        raise HTTPException(409, "毛利依据已变，请重新查询")
    item = result.items[0]
    private = company_finance(db, context)
    if query.period and any(point["source"] == "margin_snapshot" for point in item.evidence):
        return frozen_evidence(db, context, query, item, kind=kind, private=private)
    with warehouse(db, context) as source:
        root = orders(source, READ, number=query.order_no) if source is not None else None
        if source is not None and root is not None:
            raw = invoices(source)
            period = query.period
            cutoff = posting_cutoff(period, end)
            bills = ordered_invoices(source, root, raw, cutoff=cutoff) if raw is not None else None
            if kind == "red":
                ledger = bills
            elif item.basis == "contract":
                ledger = order_entries(source, root)
            else:
                ledger = bills
                if item.basis == "received" and bills is not None and raw is not None:
                    ledger = payments(source, root, bills, raw)
            if ledger is not None:
                if kind == "income" and item.basis != "contract":
                    period = query.period.replace(day=1) if query.period else None
                    ledger = period_rows(source, ledger, period, start=start, end=cutoff)
                allowed = ledger.c.credit == 1 if kind == "red" else ledger.c.usable == 1
                if kind == "red":
                    allowed = and_(allowed, ledger.c.attributed == 1, ledger.c.visible == 1, ledger.c.copies == 1)
                fields = select(
                    ledger, business_day(source, ledger.c.posted_on).label("business_day"),
                ).where(allowed).subquery()
                total = db.scalar(select(func.count()).select_from(fields)) or 0
                page = select(fields).order_by(fields.c.origin, fields.c.batch, fields.c.position, fields.c.entry)
                rows = db.execute(page.offset(query.offset).limit(query.limit)).mappings().all()
                newest = get_result(db, context, one_query, start=start, end=end)
                if not newest.items or newest.items[0].fact_version != fact_version:
                    raise HTTPException(409, "毛利依据已变，请重新查询")
                private = private and company_finance(db, context)
                entries = [ledger_anchor(source, row, "invoice" if kind == "red" else item.basis,
                                         red=kind == "red", private=private) for row in rows]
                return {"items": type_cast(list[JsonValue], entries), "total": total,
                        "limit": query.limit, "offset": query.offset}
    return {"items": [], "total": 0, "limit": query.limit, "offset": query.offset}


def published_point(value: JsonValue, *, private: bool) -> JsonValue:
    if private:
        return value
    if isinstance(value, list):
        return [published_point(field, private=False) for field in value]
    if not isinstance(value, dict):
        return value
    return {key: published_point(field, private=False) for key, field in value.items()
            if key not in {"signed_by", "reference"}}


def frozen_evidence(
    db: Session, context: PermissionContext, query: MarginQuery, item: MarginRow, *, kind: str, private: bool,
) -> JsonObject:
    assert query.period is not None
    with warehouse(db, context) as source:
        root = orders(source, READ, number=query.order_no) if source is not None else None
        if root is None or source is None:
            raise HTTPException(404, "没有找到可见封存依据")
        row = db.scalar(select(Snapshot).join(root, root.c.number == Snapshot.order_no).where(
            Snapshot.workspace_id == context.selected_workspace(), Snapshot.order_no == query.order_no,
            Snapshot.period == query.period.replace(day=1), Snapshot.contract_key == root.c.contract,
            root.c.coherent == 1, snapshot_access(source),
        ))
    proof = next((point.get("witness") for point in item.evidence if point["source"] == "margin_snapshot"
                  and "witness" in point), None)
    if row is None or row.witness != proof:
        raise HTTPException(409, "封存依据已变化，请重新查询")
    private = private and company_finance(db, context)
    entries = row.evidence_rows.get("red" if kind == "red" else item.basis, [])
    assert isinstance(entries, list)
    selected = type_cast(list[JsonValue], [published_point(value, private=private) for value in entries])
    if kind == "income":
        selected.append(anchor("margin_snapshot", f"{row.order_no}@{row.period:%Y-%m}", "seal",
                               witness=row.witness, sealed_at=row.sealed_at.isoformat(),
                               signer_id=row.signer_id if private else None, reference=row.evidence if private else None))
    return {"items": selected[query.offset:query.offset + query.limit], "total": len(selected),
            "limit": query.limit, "offset": query.offset}
