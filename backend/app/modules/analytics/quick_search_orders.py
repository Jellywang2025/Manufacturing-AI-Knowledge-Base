from re import escape

from sqlalchemy import and_, case, false, func, literal, or_, select, union_all
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import CTE, Subquery

from app.core.policy import current_web_operation_condition
from app.infra.raw_warehouse import _ESCAPE, RawWorkspace, _decode, _encode
from app.modules.analytics.schemas import READ
from app.modules.analytics.sql_guard import organization_filters
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.contract_list_queries import mapped_source, trim
from app.modules.ontology.mapping_allocations import classifications
from app.modules.ontology.mapping_validation import CONTRACT_PATHS


def order_candidates(warehouse: AnalyticsWarehouse, query: str, *, pg: bool) -> CTE | None:
    branches = []
    for binding in warehouse.bindings("sales_orders"):
        if not warehouse.usable(binding, {"sales_order_no", "contract_no"}):
            continue
        table = warehouse.warehouse.tables[binding.source.table_name]
        department = binding.fields.get("department_id")
        owner = binding.fields.get("owner_user_id")
        scope = organization_filters(
            warehouse.context,
            department if department in table.columns else None,
            owner if owner in table.columns else None,
        )
        if scope == ():
            continue
        number_field = binding.fields["sales_order_no"]
        contract_field = binding.fields["contract_no"]
        scope_fields = (item.field for item in scope or ())
        fields = tuple(dict.fromkeys((number_field, contract_field, *scope_fields)))
        source = mapped_source(warehouse.warehouse, binding, fields)
        if source is None:
            continue
        number = trim(source.c[RawWorkspace.quality_field(number_field)], pg)
        contract = trim(source.c[RawWorkspace.quality_field(contract_field)], pg)
        escaped_number = number.contains(_ESCAPE)
        # 以完整的原始层编码字符为边界，避免把转义尾部匹配成业务文本。
        pattern = f"(?i)^(?:[^{_ESCAPE}]|{_ESCAPE}[01])*{escape(_encode(query))}"
        branch = select(number.label("number"), contract.label("contract")).where(
            number != "",
            or_(and_(~escaped_number, number.icontains(query, autoescape=True)),
                and_(escaped_number, number.regexp_match(pattern))),
        )
        if scope is not None:
            branch = branch.where(or_(false(), *(
                trim(source.c[RawWorkspace.quality_field(item.field)], pg, matching=True)
                .in_(sorted(item.values)) for item in scope
            )))
        branches.append(branch)
    if not branches:
        return None
    return (branches[0] if len(branches) == 1 else union_all(*branches)).cte()


def enabled_contracts(warehouse: AnalyticsWarehouse, orders: CTE, *, pg: bool) -> Subquery | None:
    enabled = CONTRACT_PATHS.intersection(warehouse.draft.enabled_paths)
    if not enabled:
        return None
    default = next(iter(enabled)) if len(enabled) == 1 else None
    types = classifications(CONTRACT_PATHS, warehouse.draft.path_values)
    relevant = select(orders.c.contract).distinct().subquery()
    branches = []
    for order in warehouse.bindings("sales_orders"):
        for binding in warehouse.joins(order, "contract_no", "contracts"):
            number_field = binding.fields["contract_no"]
            type_field = binding.fields.get("contract_type")
            required = {"contract_no", "contract_type"} if type_field else {"contract_no"}
            if not warehouse.usable(binding, required):
                continue
            fields = (number_field, type_field) if type_field else (number_field,)
            source = mapped_source(warehouse.warehouse, binding, tuple(dict.fromkeys(fields)))
            if source is None:
                continue
            key = trim(source.c[RawWorkspace.quality_field(number_field)], pg, matching=True)
            paths = enabled if binding.declared_path is None else enabled & {binding.declared_path}
            active = (
                trim(source.c[RawWorkspace.quality_field(type_field)], pg)
                .in_([_encode(name) for name, path in types.items() if path in paths])
                if type_field else literal((binding.declared_path or default) in enabled)
            )
            branches.append(
                select(key.label("number"), case((active, 1), else_=0).label("active"))
                .join(relevant, relevant.c.contract == key)
            )
    if not branches:
        return None
    matches = (branches[0] if len(branches) == 1 else union_all(*branches)).subquery()
    # 与经营概览一致，先剔除关联歧义。这里只核对授权订单引用的合同号。
    return select(matches.c.number).group_by(matches.c.number).having(
        func.count() == 1, func.max(matches.c.active) == 1,
    ).subquery()


def visible_order_numbers(
    db: Session, warehouse: AnalyticsWarehouse, query: str, limit: int,
) -> list[str]:
    raw = warehouse.warehouse.raw
    if raw is None or (orders := order_candidates(warehouse, query, pg=raw.postgres)) is None:
        return []
    contracts = enabled_contracts(warehouse, orders, pg=raw.postgres)
    if contracts is None:
        return []
    numbers = db.scalars(
        select(orders.c.number)
        .join(contracts, contracts.c.number == orders.c.contract)
        .where(current_web_operation_condition(warehouse.context, READ))
        .distinct().order_by(orders.c.number).limit(limit)
    )
    return [str(_decode(number)) for number in numbers]
