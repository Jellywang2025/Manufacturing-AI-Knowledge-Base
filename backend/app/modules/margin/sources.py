"""从生效映射生成只读的订单与台账 SQL 投影。"""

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
from sqlalchemy.sql.selectable import CTE

from app.core.policy import (
    PermissionContext,
    current_operation_condition,
    current_web_operation_condition,
)
from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace, _encode
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.contract_list_queries import mapped_source, trim
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_schemas import Binding
from otc_domain_pack.mapping_templates import CONTRACT_PATHS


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
    # 两位小数后的零允许保留，非金额文本和过宽金额均视为缺据。
    return case((expr.regexp_match(r"^[+-]?[0-9]{1,12}(\.[0-9]{1,2}0*|\.0+)?$"),
                 cast(cast(expr, Numeric()) * 100, BigInteger)), else_=null())


def combine(branches: list[Any]) -> CTE | None:
    return (branches[0] if len(branches) == 1 else union(*branches)).cte() if branches else None


def projection(
    source: AnalyticsWarehouse, binding: Binding, required: set[str], optional: set[str],
):
    if not source.usable(binding, required):
        return None
    catalog = source.warehouse
    columns = set(catalog.tables[binding.source.table_name].columns)
    fields = {key: binding.fields[key] for key in required | optional
              if binding.fields.get(key) in columns}
    raw = mapped_source(catalog, binding, tuple(sorted(set(fields.values()) - {"raw_doc_no"})))
    if raw is None:
        return None
    values = {key: trim(raw.c[RawWorkspace.quality_field(name)], catalog.postgres, matching=True)
              for key, name in fields.items()}
    return raw, values


def authority(context: PermissionContext, permission: str):
    if context.credential_type == "web":
        return current_web_operation_condition(context, permission)
    # MCP 调用方校验令牌、绑定和发布状态后交付当前 PermissionContext。
    if context.credential_type == "mcp" and context.user_id is None:
        return literal(context.allows(permission))
    return current_operation_condition(context, permission)


def orders(source: AnalyticsWarehouse, permission: str, *, number: str | None = None) -> CTE | None:
    active_paths = CONTRACT_PATHS.intersection(source.draft.enabled_paths)
    if not active_paths:
        return None
    default = next(iter(active_paths)) if len(active_paths) == 1 else None
    types = classifications(CONTRACT_PATHS, source.draft.path_values)
    branches = []
    for binding in source.bindings("sales_orders"):
        mapped = projection(source, binding, {"sales_order_no", "contract_no"},
                            {"order_amount", "department_id", "owner_user_id"})
        if mapped is None:
            continue
        raw, field = mapped
        scope = organization_filters(
            source.context, "department_id" if "department_id" in field else None,
            "owner_user_id" if "owner_user_id" in field else None,
        )
        if scope == ():
            continue
        key = field["sales_order_no"]
        # 先按原单号去重。两条不同原行代表无法安全确认的歧义单。
        matches = select(
            key.label("number"), field["contract_no"].label("contract"),
            field.get("order_amount", null()).label("contract_amount"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            raw.c[RawWorkspace.quality_field("raw_doc_no")].label("raw_no"),
            field.get("owner_user_id", null()).label("owner"),
            field.get("department_id", null()).label("department"),
            (literal(True) if scope is None else or_(false(), *(
                field[item.field].in_(sorted(item.values)) for item in scope
            ))).label("visible"),
            func.count().over(partition_by=key).label("copies"),
        ).where(key != "", field["contract_no"] != "")
        if number is not None:
            matches = matches.where(key == _encode(number))
        matched = matches.cte()
        relevant = select(matched.c.contract).where(
            matched.c.copies == 1, matched.c.visible,
        ).distinct().subquery()
        contracts = []
        for parent in source.joins(binding, "contract_no", "contracts"):
            mapped_contract = projection(source, parent, {"contract_no"}, {"contract_type", "signed_date"})
            if mapped_contract is None:
                continue
            ledger, value = mapped_contract
            paths = active_paths if parent.declared_path is None else active_paths & {parent.declared_path}
            active = (value["contract_type"].in_([_encode(name) for name, path in types.items() if path in paths])
                      if "contract_type" in value else literal((parent.declared_path or default) in active_paths))
            contracts.append(select(
                value["contract_no"].label("number"), case((active, 1), else_=0).label("active"),
                value.get("signed_date", null()).label("signed_on"),
                literal(parent.source.table_name).label("origin"), ledger.c.ingest_batch_id.label("batch"),
                ledger.c[ROW_NUMBER.value].label("position"),
            ).join(relevant, relevant.c.contract == value["contract_no"]))
        parents = combine(contracts)
        if parents is None:
            continue
        unique = select(
            parents.c.number, func.min(parents.c.signed_on).label("signed_on"),
            func.min(parents.c.batch).label("contract_batch"),
            func.min(parents.c.position).label("contract_position"),
        ).group_by(parents.c.number).having(func.count() == 1, func.max(parents.c.active) == 1).subquery()
        branches.append(select(
            matched.c.number, matched.c.contract, matched.c.contract_amount, matched.c.batch,
            matched.c.position, matched.c.raw_no, matched.c.owner, matched.c.department,
            unique.c.signed_on, unique.c.contract_batch,
            unique.c.contract_position, literal(binding.source.table_name).label("origin"),
        ).join(unique, unique.c.number == matched.c.contract).where(matched.c.visible, matched.c.copies == 1))
    visible = combine(branches)
    if visible is None:
        return None
    eligible = select(
        *visible.c, func.count().over(partition_by=visible.c.number).label("matches"),
    ).where(authority(source.context, permission)).subquery()
    return select(*eligible.c).where(eligible.c.matches == 1).cte()


def ledger(source: AnalyticsWarehouse, parent: CTE, *, received: bool) -> CTE | None:
    invoices = []
    for binding in source.bindings("invoices"):
        relations = source.joins(binding, "sales_order_no", "sales_orders")
        if not relations:
            continue
        mapped = projection(source, binding, {"sales_order_no", "contract_no", "invoice_no"},
                            {"invoice_amount", "department_id", "owner_user_id"})
        if mapped is None:
            continue
        raw, value = mapped
        invoices.append(select(
            value["invoice_no"].label("entry"), parent.c.number, parent.c.contract,
            value.get("invoice_amount", null()).label("money"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            literal(binding.source.table_name).label("origin"),
        ).join(parent, and_(
            parent.c.number == value["sales_order_no"], parent.c.contract == value["contract_no"],
            parent.c.origin.in_(sorted({item.source.table_name for item in relations})),
        )).where(value["invoice_no"] != "", ledger_scope(source, value)))
    invoice_rows = combine(invoices)
    if not received or invoice_rows is None:
        return invoice_rows
    entries = select(
        *invoice_rows.c, func.count().over(partition_by=invoice_rows.c.entry).label("matches"),
    ).cte()
    payments = []
    for binding in source.bindings("payments"):
        relations = source.joins(binding, "invoice_no", "invoices")
        if not relations:
            continue
        mapped = projection(source, binding, {"invoice_no", "contract_no", "payment_no"},
                            {"payment_amount", "department_id", "owner_user_id"})
        if mapped is None:
            continue
        raw, value = mapped
        payments.append(select(
            value["payment_no"].label("entry"), entries.c.number, entries.c.contract,
            case((entries.c.matches == 1, value.get("payment_amount", null())), else_=null()).label("money"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            literal(binding.source.table_name).label("origin"),
        ).join(entries, and_(
            entries.c.entry == value["invoice_no"], entries.c.contract == value["contract_no"],
            entries.c.origin.in_(sorted({item.source.table_name for item in relations})),
        )).where(value["payment_no"] != "", ledger_scope(source, value)))
    return combine(payments)


def ledger_scope(source: AnalyticsWarehouse, fields: dict[str, Any]):
    if not {"department_id", "owner_user_id"} & fields.keys():
        # 正式流水默认从与授权销售订单的显式关联继承行域。
        return literal(True)
    scope = organization_filters(
        source.context, "department_id" if "department_id" in fields else None,
        "owner_user_id" if "owner_user_id" in fields else None,
    )
    return literal(True) if scope is None else or_(false(), *(
        fields[item.field].in_(sorted(item.values)) for item in scope
    ))


def totals(source: AnalyticsWarehouse, rows: CTE) -> CTE:
    matched = select(
        *rows.c, amount(source, rows.c.money).label("cents"),
        func.count().over(partition_by=rows.c.entry).label("copies"),
        func.row_number().over(partition_by=rows.c.number, order_by=(
            rows.c.batch.desc(), rows.c.position.desc(), rows.c.entry,
        )).label("evidence_rank"),
    ).cte()
    return select(
        matched.c.number,
        case((func.count() == func.count(case((matched.c.copies == 1, matched.c.cents))),
              func.sum(matched.c.cents)), else_=null()).label("revenue"),
        func.count().label("entries"),
        func.max(matched.c.batch).label("last_batch"),
        func.max(case((matched.c.evidence_rank == 1, matched.c.entry))).label("entry"),
        func.max(case((matched.c.evidence_rank == 1, matched.c.origin))).label("origin"),
    ).group_by(matched.c.number).cte()
