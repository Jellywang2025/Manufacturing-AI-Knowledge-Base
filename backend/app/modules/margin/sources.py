"""先在厂内确定原单及流水归属，再投影当前授权主体可见的金额。"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import (
    BigInteger,
    Numeric,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    null,
    or_,
    select,
    union,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import CTE

from app.core.policy import (
    PermissionContext,
    current_operation_condition,
    current_web_operation_condition,
)
from app.infra.raw_warehouse import FINGERPRINT, ROW_NUMBER, RawWorkspace, _encode
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.contract_list_queries import mapped_source, signed_day, trim
from app.spec07_ports import Revenue
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_schemas import Binding
from otc_domain_pack.mapping_templates import CONTRACT_PATHS


class MarginWarehouse(AnalyticsWarehouse):
    revenue_fields: dict[tuple[Revenue, str], str]
    red_references: dict[str, str]
    approval_revision: str


def cents(value: Decimal) -> int:
    return int(value * 100)


def raw_cents(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        money = Decimal(value)
    except InvalidOperation:
        return None
    if not money.is_finite() or money.copy_abs() >= Decimal(1000000000000):
        return None
    return cents(money) if money * 100 == cents(money) else None


def amount(source: AnalyticsWarehouse, expr: Any):
    if not source.warehouse.postgres:
        return func.margin_cents(expr)
    return case((expr.regexp_match(r"^[+-]?[0-9]{1,12}(\.[0-9]{1,2}0*|\.0+)?$"),
                 cast(cast(expr, Numeric()) * 100, BigInteger)), else_=null())


def combine(branches: list[Any]) -> CTE | None:
    return (branches[0] if len(branches) == 1 else union(*branches)).cte() if branches else None


def projection(
    source: AnalyticsWarehouse, binding: Binding, required: set[str], optional: set[str],
    physical: dict[str, str] | None = None,
):
    if not source.usable(binding, required):
        return None
    catalog = source.warehouse
    columns = set(catalog.tables[binding.source.table_name].columns)
    fields = {key: binding.fields[key] for key in required | optional if binding.fields.get(key) in columns}
    fields.update({key: value for key, value in (physical or {}).items() if value in columns})
    raw = mapped_source(catalog, binding, tuple(sorted(set(fields.values()) - {"raw_doc_no"})),
                        include_fingerprint=True)
    if raw is None:
        return None
    values = {key: trim(raw.c[RawWorkspace.quality_field(name)], catalog.postgres, matching=True)
              for key, name in fields.items()}
    return raw, values


def authority(context: PermissionContext, permission: str):
    if context.credential_type == "web":
        return current_web_operation_condition(context, permission)
    if context.credential_type == "mcp" and context.user_id is None:
        return literal(context.allows(permission))
    return current_operation_condition(context, permission)


def scope(source: AnalyticsWarehouse, fields: dict[str, Any], *, inherited: bool = False):
    if inherited and not {"department_id", "owner_user_id"} & fields.keys():
        return literal(True)
    allowed = organization_filters(
        source.context, "department_id" if "department_id" in fields else None,
        "owner_user_id" if "owner_user_id" in fields else None,
    )
    return literal(True) if allowed is None else or_(false(), *(
        fields[item.field].in_(sorted(item.values)) for item in allowed
    ))


def business_day(source: AnalyticsWarehouse, value: Any):
    return signed_day(value, postgres=source.warehouse.postgres, business=True)


def witnesses(source: AnalyticsWarehouse, value: Any, *order: Any):
    if source.warehouse.postgres:
        return func.encode(func.sha256(func.convert_to(
            func.string_agg(value, aggregate_order_by(literal("|"), *order)), "UTF8",
        )), "hex")
    # SQLite 的有序聚合语法与窗口函数不共用，位置和来源均参与排序。
    return func.margin_witness(_OrderedConcat(value, *order))


class _OrderedConcat(FunctionElement):
    inherit_cache = True


@compiles(_OrderedConcat, "sqlite")
def _sqlite_concat(element: _OrderedConcat, compiler: Any, **kw: Any) -> str:
    value, *order = element.clauses
    columns = ", ".join(compiler.process(item, **kw) for item in order)
    return f"group_concat({compiler.process(value, **kw)}, '|' ORDER BY {columns})"


def line_witness(raw: CTE, origin: str):
    return func.concat(origin, ":", raw.c.ingest_batch_id, ":", raw.c[ROW_NUMBER.value],
                       ":", raw.c[FINGERPRINT.value])


def approved(source: MarginWarehouse, basis: Revenue, origin: str) -> dict[str, str]:
    field = source.revenue_fields.get((basis, origin))
    return {"net": field} if field else {}


def linked_table(source: MarginWarehouse, names: Any, origin: Any):
    needle = func.concat(",", origin, ",")
    search = func.strpos if source.warehouse.postgres else func.instr
    return search(names, needle) > 0


def orders(source: MarginWarehouse, permission: str, *, number: str | None = None) -> CTE | None:
    paths = CONTRACT_PATHS.intersection(source.draft.enabled_paths)
    if not paths:
        return None
    default = next(iter(paths)) if len(paths) == 1 else None
    types = classifications(CONTRACT_PATHS, source.draft.path_values)
    branches, contracts = [], []
    for binding in source.bindings("sales_orders"):
        origin = binding.source.table_name
        mapped = projection(source, binding, {"sales_order_no", "contract_no"},
                            {"line_no", "department_id", "owner_user_id"}, approved(source, "contract", origin))
        if mapped is None:
            continue
        raw, field = mapped
        key = field["sales_order_no"]
        branch = select(
            key.label("number"), field["contract_no"].label("contract"),
            amount(source, field["net"]).label("contract_amount") if "net" in field else null().label("contract_amount"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            raw.c[RawWorkspace.quality_field("raw_doc_no")].label("raw_no"),
            field.get("owner_user_id", null()).label("owner"), field.get("department_id", null()).label("department"),
            field.get("line_no", null()).label("line_no"),
            case((scope(source, field), 1), else_=0).label("visible"),
            literal(origin).label("origin"), line_witness(raw, origin).label("witness"),
        ).where(key != "")
        if number is not None:
            branch = branch.where(key == _encode(number))
        branches.append(branch)
        for parent in source.joins(binding, "contract_no", "contracts"):
            mapped_contract = projection(source, parent, {"contract_no"}, {"contract_type", "signed_date"})
            if mapped_contract is None:
                continue
            ledger, value = mapped_contract
            enabled = paths if parent.declared_path is None else paths & {parent.declared_path}
            active = (value["contract_type"].in_([_encode(name) for name, path in types.items() if path in enabled])
                      if "contract_type" in value else literal((parent.declared_path or default) in paths))
            contracts.append(select(
                literal(origin).label("order_origin"), value["contract_no"].label("contract"),
                case((active, 1), else_=0).label("active"),
                value.get("signed_date", null()).label("signed_on"),
                literal(parent.source.table_name).label("contract_origin"),
                ledger.c.ingest_batch_id.label("contract_batch"),
                ledger.c[ROW_NUMBER.value].label("contract_position"),
                line_witness(ledger, parent.source.table_name).label("contract_witness"),
            ))
    candidates, parents = combine(branches), combine(contracts)
    if candidates is None or parents is None:
        return None
    physical = select(
        *candidates.c, func.row_number().over(partition_by=candidates.c.number,
            order_by=(candidates.c.origin, candidates.c.batch, candidates.c.position)).label("first"),
    ).cte()
    count = func.count()
    relationship = and_(
        count == func.count(func.nullif(physical.c.contract, "")),
        func.count(func.distinct(physical.c.contract)) == 1,
        func.count(func.distinct(physical.c.origin)) == 1,
        or_(count == 1, count == func.count(func.distinct(func.nullif(physical.c.line_no, "")))),
    )
    grouped = select(
        physical.c.number,
        func.min(physical.c.contract).label("contract"),
        func.min(physical.c.origin).label("origin"),
        count.label("order_rows"),
        case((count == func.count(physical.c.contract_amount), func.sum(physical.c.contract_amount))).label("contract_amount"),
        case((relationship, 1), else_=0).label("coherent"),
        witnesses(source, physical.c.witness, physical.c.origin, physical.c.batch, physical.c.position).label("order_witness"),
    ).group_by(physical.c.number).having(func.min(physical.c.visible) == 1).cte()
    parent_keys = select(grouped.c.origin, grouped.c.contract).where(grouped.c.coherent == 1).distinct().subquery()
    related = select(parents).join(parent_keys, and_(
        parent_keys.c.origin == parents.c.order_origin, parent_keys.c.contract == parents.c.contract,
    )).cte()
    unique = select(
        related.c.order_origin, related.c.contract,
        func.min(related.c.signed_on).label("signed_on"),
        func.min(related.c.contract_origin).label("contract_origin"),
        func.min(related.c.contract_batch).label("contract_batch"),
        func.min(related.c.contract_position).label("contract_position"),
        func.min(related.c.contract_witness).label("contract_witness"),
    ).group_by(related.c.order_origin, related.c.contract).having(
        func.count() == 1, func.min(related.c.active) == 1,
    ).cte()
    return select(
        grouped.c.number, grouped.c.contract, grouped.c.origin, grouped.c.contract_amount, grouped.c.order_rows,
        grouped.c.order_witness, unique.c.contract_origin, unique.c.contract_position,
        unique.c.contract_batch, unique.c.contract_witness, unique.c.signed_on,
        physical.c.batch, physical.c.position, physical.c.raw_no, physical.c.owner, physical.c.department,
        case((and_(grouped.c.coherent == 1, unique.c.contract.is_not(None)), 1), else_=0).label("coherent"),
    ).join(physical, and_(physical.c.number == grouped.c.number, physical.c.first == 1)).outerjoin(
        unique, and_(unique.c.order_origin == grouped.c.origin, unique.c.contract == grouped.c.contract),
    ).where(authority(source.context, permission)).cte()


def invoices(source: MarginWarehouse) -> CTE | None:
    branches = []
    for binding in source.bindings("invoices"):
        origin = binding.source.table_name
        sales = source.joins(binding, "sales_order_no", "sales_orders")
        if not sales:
            continue
        fields = approved(source, "invoice", origin)
        if red := source.red_references.get(origin):
            fields["red_ref"] = red
        mapped = projection(
            source, binding, {"sales_order_no", "contract_no", "invoice_no"},
            {"invoice_amount", "invoice_date", "department_id", "owner_user_id"}, fields,
        )
        if mapped is None:
            continue
        raw, value = mapped
        branch = select(
            value["invoice_no"].label("entry"), value["sales_order_no"].label("number"),
            value["contract_no"].label("contract"), literal(origin).label("origin"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            amount(source, value.get("net", null())).label("cents"),
            amount(source, value.get("invoice_amount", value.get("net", null()))).label("posted"),
            value.get("invoice_date", null()).label("posted_on"),
            value.get("red_ref", null()).label("red_ref"), line_witness(raw, origin).label("witness"),
            case((scope(source, value, inherited=True), 1), else_=0).label("visible"),
            literal("," + ",".join(sorted({item.source.table_name for item in sales})) + ",").label("links"),
        ).where(value["invoice_no"] != "")
        branches.append(branch)
    original = combine(branches)
    if original is None:
        return None
    return select(*original.c, func.count().over(partition_by=original.c.entry).label("copies")).cte()


def ordered_invoices(source: MarginWarehouse, parent: CTE, table: CTE) -> CTE:
    original = table.alias("red_original")
    credits = select(table.c.red_ref, table.c.number, table.c.contract, func.sum(table.c.posted).label("total")).where(
        table.c.posted < 0, table.c.red_ref.is_not(None),
    ).group_by(table.c.red_ref, table.c.number, table.c.contract).cte()
    linked = select(original.c.entry, original.c.number, original.c.contract, original.c.witness).join(credits, and_(
        original.c.entry == credits.c.red_ref, original.c.number == credits.c.number,
        original.c.contract == credits.c.contract, -credits.c.total <= original.c.posted,
    )).where(
        original.c.copies == 1,
        original.c.visible == 1, original.c.posted > 0,
    ).cte()
    return select(
        *table.c, case((table.c.posted < 0, 1), else_=0).label("credit"),
        linked.c.witness.label("red_link"),
        case((linked.c.witness.is_not(None), 1), else_=0).label("red_linked"),
        case((and_(table.c.copies == 1, table.c.visible == 1), 1), else_=0).label("usable"),
    ).join(parent, and_(
        parent.c.number == table.c.number, parent.c.contract == table.c.contract,
        linked_table(source, table.c.links, parent.c.origin),
    )).outerjoin(linked, and_(
        linked.c.entry == table.c.red_ref, linked.c.number == table.c.number, linked.c.contract == table.c.contract,
    )).cte()


def order_entries(source: MarginWarehouse, parent: CTE) -> CTE | None:
    branches = []
    for binding in source.bindings("sales_orders"):
        origin = binding.source.table_name
        mapped = projection(source, binding, {"sales_order_no", "contract_no"},
                            {"department_id", "owner_user_id"}, approved(source, "contract", origin))
        if mapped is None:
            continue
        raw, value = mapped
        branches.append(select(
            raw.c[RawWorkspace.quality_field("raw_doc_no")].label("entry"),
            literal(origin).label("origin"), raw.c.ingest_batch_id.label("batch"),
            raw.c[ROW_NUMBER.value].label("position"),
            amount(source, value.get("net", null())).label("cents"),
            parent.c.signed_on.label("posted_on"),
            literal(1).label("usable"),
        ).join(parent, and_(
            parent.c.number == value["sales_order_no"], parent.c.contract == value["contract_no"],
            parent.c.origin == origin, parent.c.coherent == 1, scope(source, value),
        )))
    return combine(branches)


def payments(source: MarginWarehouse, invoice_table: CTE) -> CTE | None:
    branches = []
    for binding in source.bindings("payments"):
        origin = binding.source.table_name
        related = source.joins(binding, "invoice_no", "invoices")
        if not related:
            continue
        mapped = projection(source, binding, {"invoice_no", "contract_no", "payment_no"},
                            {"payment_date", "owner_user_id", "department_id"},
                            approved(source, "received", origin))
        if mapped is None:
            continue
        raw, value = mapped
        branches.append(select(
            value["payment_no"].label("entry"), value["invoice_no"].label("invoice"),
            value["contract_no"].label("contract"), literal(origin).label("origin"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            amount(source, value.get("net", null())).label("cents"),
            value.get("payment_date", null()).label("posted_on"), line_witness(raw, origin).label("witness"),
            case((scope(source, value, inherited=True), 1), else_=0).label("visible"),
            literal("," + ",".join(sorted({item.source.table_name for item in related})) + ",").label("links"),
        ).where(value["payment_no"] != ""))
    original = combine(branches)
    if original is None:
        return None
    ranked = select(*original.c, func.count().over(partition_by=original.c.entry).label("copies")).cte()
    return select(
        ranked.c.entry, ranked.c.origin, ranked.c.batch, ranked.c.position,
        ranked.c.cents, ranked.c.posted_on, invoice_table.c.number, invoice_table.c.entry.label("invoice"),
        func.concat(ranked.c.witness, ":", invoice_table.c.witness).label("witness"),
        case((and_(ranked.c.copies == 1, ranked.c.visible == 1, invoice_table.c.usable == 1), 1), else_=0)
        .label("usable"),
    ).join(invoice_table, and_(
        ranked.c.invoice == invoice_table.c.entry, ranked.c.contract == invoice_table.c.contract,
        linked_table(source, ranked.c.links, invoice_table.c.origin),
    )).cte()


def period_rows(
    source: AnalyticsWarehouse, rows: CTE, period: date | None, *,
    start: date | None = None, end: date | None = None,
) -> CTE:
    if period is None and start is None and end is None:
        return rows
    day = business_day(source, rows.c.posted_on)
    normalized = func.concat(day, "")
    conditions = []
    if period is not None:
        conditions.append(func.substr(normalized, 1, 7) == period.isoformat()[:7])
    if start:
        conditions.append(normalized >= start.isoformat())
    if end:
        conditions.append(normalized <= end.isoformat())
    return select(rows).where(day.is_(None) | and_(*conditions)).cte()


def totals(source: AnalyticsWarehouse, rows: CTE, *, require_date: bool) -> CTE:
    eligible = and_(rows.c.usable == 1, rows.c.cents.is_not(None))
    if require_date:
        eligible = and_(eligible, business_day(source, rows.c.posted_on).is_not(None))
    return select(
        rows.c.number,
        case((func.count() == func.count(case((eligible, rows.c.cents))), func.sum(rows.c.cents))).label("revenue"),
        func.count().label("entries"),
        witnesses(source, rows.c.witness, rows.c.origin, rows.c.batch, rows.c.position, rows.c.entry).label("witness"),
    ).group_by(rows.c.number).cte()


def red_totals(source: AnalyticsWarehouse, rows: CTE) -> CTE:
    return select(
        rows.c.number,
        witnesses(source, func.concat(rows.c.witness, ":", rows.c.red_link),
                  rows.c.origin, rows.c.batch, rows.c.position).label("witness"),
        func.min(case((and_(rows.c.usable == 1, rows.c.red_linked == 1), 1), else_=0)).label("linked"),
    ).where(rows.c.credit == 1).group_by(rows.c.number).cte()
