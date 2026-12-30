"""先在厂内确定原单及流水归属，再投影当前授权主体可见的金额。"""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import (
    BigInteger,
    Numeric,
    String,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    null,
    or_,
    select,
    true,
    tuple_,
    union,
    union_all,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import CTE, Select

from app.core.policy import (
    PermissionContext,
    active_department_condition,
    active_user_condition,
    current_operation_condition,
    current_web_operation_condition,
)
from app.infra.raw_warehouse import FINGERPRINT, ROW_NUMBER, RawWorkspace, _encode
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.contract_list_queries import mapped_source, signed_day, trim
from app.modules.margin.models import RevenueSource, Snapshot, SnapshotAccess
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.models import DataScope, Department, Role, RoleDepartment, User, UserRole
from app.spec07_ports import JsonObject, Revenue
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_schemas import Binding
from otc_domain_pack.mapping_templates import CONTRACT_PATHS


class MarginWarehouse(AnalyticsWarehouse):
    revenue_fields: dict[tuple[Revenue, str], str]
    red_references: dict[str, str]
    approval_revision: str
    invoice_revision: str
    approvals: dict[tuple[Revenue, str], JsonObject]
    scope_revision: str

    def bindings(self, object_code: str) -> list[Binding]:
        primary = super().bindings(object_code)
        if object_code not in {"invoices", "payments"}:
            return primary
        # 票款的独立落仓明细也进入归属和重复检查。连接仍须符合生效映射。
        return [*primary, *(binding for binding in self.draft.bindings if binding.object == object_code
                            and binding.kind == "detail")]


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
    values: dict[str, Any] = {key: trim(raw.c[RawWorkspace.quality_field(name)], catalog.postgres, matching=True)
              for key, name in fields.items()}
    # 声明过行域字段的表若缺列，仍按显式行域处理，禁止退回继承。
    for key in ({"department_id", "owner_user_id"} & binding.fields.keys()) - values.keys():
        values[key] = cast(null(), String)
    return raw, values


def authority(context: PermissionContext, permission: str):
    if context.credential_type == "web":
        return current_web_operation_condition(context, permission)
    if context.credential_type == "mcp" and context.user_id is None:
        return literal(context.allows(permission))
    return current_operation_condition(context, permission)


def scope_access(context: PermissionContext, scoped: Any, owner: Any, department: Any):
    inherited = scoped == 0
    unrestricted = context.data_scope == DataScope.ALL
    checks = [literal(unrestricted)]
    if context.allowed_dept_ids and not unrestricted:
        checks.append(department.in_(sorted(map(str, context.allowed_dept_ids))))
    if context.include_self and context.user_id is not None and not unrestricted:
        checks.append(owner == str(context.user_id))
    upper = or_(*checks)
    if context.credential_type != "web" and context.user_id is None:
        custom = select(RoleDepartment.role_id).where(
            RoleDepartment.role_id == Role.id, cast(RoleDepartment.dept_id, String) == department,
            active_department_condition(context.selected_workspace(), RoleDepartment.dept_id),
        ).correlate_except(RoleDepartment).exists()
        current = select(Role.id).where(
            Role.workspace_id == context.selected_workspace(), Role.id.in_(context.role_ids),
            Role.is_active, Role.deleted_at.is_(None),
            or_(Role.data_scope == DataScope.ALL, and_(Role.data_scope == DataScope.CUSTOM_DEPT, custom)),
        ).correlate_except(Role).exists()
        return (inherited | and_(upper, current)).is_(true())
    live = live_scope(context, owner, department)
    return (inherited | and_(upper, live)).is_(true())


def acl(fields: dict[str, Any], *, inherited: bool):
    owner = fields.get("owner_user_id", cast(null(), String))
    department = fields.get("department_id", cast(null(), String))
    scoped = literal(0 if inherited and not {"department_id", "owner_user_id"} & fields.keys() else 1)
    return scoped, owner, department


def scope(source: AnalyticsWarehouse, fields: dict[str, Any], *, inherited: bool = False):
    return scope_access(source.context, *acl(fields, inherited=inherited))


def access_columns(fields: dict[str, Any], *, inherited: bool = False):
    return tuple(expr.label(key) for expr, key in zip(acl(fields, inherited=inherited), ("scoped", "owner", "department"), strict=True))


def current_mapping(source: MarginWarehouse):
    latest = select(MappingVersion.id).where(
        MappingVersion.workspace_id == source.mapping.workspace_id,
    ).order_by(MappingVersion.id.desc()).limit(1).scalar_subquery()
    return latest == source.mapping.id


def current_approvals(source: MarginWarehouse):
    records = select(RevenueSource.revision).where(
        RevenueSource.workspace_id == source.mapping.workspace_id, RevenueSource.mapping_id == source.mapping.id,
    )
    allowed = [(basis, origin, value["revision"]) for (basis, origin), value in source.approvals.items()]
    stamp = tuple_(RevenueSource.basis, RevenueSource.table_name, RevenueSource.revision)
    count = select(func.count()).select_from(records.subquery()).scalar_subquery()
    return and_(count == len(allowed), ~records.where(~stamp.in_(allowed)).exists())


def role_scope(workspace: int, user: Any, role: Any, owner: Any, department: Any):
    dept = aliased(Department)
    depart = cast(dept.id, String)
    own_dept = cast(user.dept_id, String)
    child = or_(
        dept.ancestors.like(literal("%,") + own_dept + literal(",%")),
        dept.ancestors.like(literal("%,") + own_dept),
    )
    custom = select(RoleDepartment.dept_id).where(
        RoleDepartment.role_id == role.id, RoleDepartment.dept_id == dept.id,
    ).correlate_except(RoleDepartment).exists()
    in_department = select(dept.id).where(
        depart == department,
        active_department_condition(workspace, dept.id),
        or_(
            and_(role.data_scope.in_((DataScope.DEPT_ONLY, DataScope.DEPT_AND_CHILD)), dept.id == user.dept_id),
            and_(role.data_scope == DataScope.DEPT_AND_CHILD, child),
            and_(role.data_scope == DataScope.CUSTOM_DEPT, custom),
        ),
    ).correlate_except(dept).exists()
    return or_(
        role.data_scope == DataScope.ALL,
        and_(role.data_scope == DataScope.SELF_ONLY, cast(user.id, String) == owner),
        in_department,
    )


def live_scope(context: PermissionContext, owner: Any, department: Any):
    workspace = context.selected_workspace()
    return select(Role.id).join(UserRole, UserRole.role_id == Role.id).join(User).where(
        User.id == context.user_id, User.workspace_id == workspace, active_user_condition(),
        Role.id.in_(context.role_ids), Role.workspace_id == workspace, Role.is_active, Role.deleted_at.is_(None),
        role_scope(workspace, User, Role, owner, department),
    ).correlate_except(Role, UserRole, User).exists()


def snapshot_access(source: MarginWarehouse):
    context = source.context
    proof = select(SnapshotAccess.order_no).where(
        SnapshotAccess.workspace_id == Snapshot.workspace_id,
        SnapshotAccess.order_no == Snapshot.order_no, SnapshotAccess.period == Snapshot.period,
    ).correlate(Snapshot)
    denied = proof.where(~scope_access(context, literal(1), SnapshotAccess.owner, SnapshotAccess.department)).exists()
    return or_(
        scope_access(context, literal(1), cast(null(), String), cast(null(), String)),
        and_(Snapshot.scope_complete, Snapshot.scope_revision == source.scope_revision, proof.exists(), ~denied),
    )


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


def order_inputs(
    source: MarginWarehouse, *, number: str | None = None, candidates: Select[tuple[str]] | None = None, scoped: bool = True,
) -> tuple[CTE | None, CTE | None]:
    paths = CONTRACT_PATHS.intersection(source.draft.enabled_paths)
    if not paths:
        return None, None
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
            *access_columns(field),
            field.get("line_no", null()).label("line_no"),
            case((scope(source, field), 1), else_=0).label("visible") if scoped else literal(1).label("visible"),
            literal(origin).label("origin"), line_witness(raw, origin).label("witness"),
        ).where(key != "")
        if number is not None:
            branch = branch.where(key == _encode(number))
        if candidates is not None:
            branch = branch.where(key.in_(candidates))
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
    return combine(branches), combine(contracts)


def orders(
    source: MarginWarehouse, permission: str, *, number: str | None = None,
    candidates: Select[tuple[str]] | None = None,
) -> CTE | None:
    return order_scope(source, permission, number=number, candidates=candidates)


def order_scope(
    source: MarginWarehouse, permission: str | None, *,
    number: str | None = None, candidates: Select[tuple[str]] | None = None,
) -> CTE | None:
    raw_orders, parents = order_inputs(source, number=number, candidates=candidates, scoped=permission is not None)
    if raw_orders is None or parents is None:
        return None
    physical = select(
        *raw_orders.c, func.row_number().over(partition_by=raw_orders.c.number,
            order_by=(raw_orders.c.origin, raw_orders.c.batch, raw_orders.c.position)).label("first"),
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
    ).where(current_mapping(source), current_approvals(source),
            authority(source.context, permission) if permission is not None else true()).cte()


def identify_entries(physical: CTE) -> CTE:
    entry = func.count().over(partition_by=physical.c.entry)
    row = func.count().over(partition_by=(physical.c.origin, physical.c.batch, physical.c.position))
    return select(*physical.c, case((and_(entry == 1, row == 1), 1), else_=2).label("copies")).cte()


def invoices(source: MarginWarehouse, *, scoped: bool = True) -> CTE | None:
    branches = []
    for binding in source.bindings("invoices"):
        origin = binding.source.table_name
        sales = source.joins(binding, "sales_order_no", "sales_orders")
        fields = approved(source, "invoice", origin)
        if red := source.red_references.get(origin):
            fields["red_ref"] = red
        mapped = projection(
            source, binding, set(),
            {"sales_order_no", "contract_no", "invoice_no", "invoice_amount", "invoice_date",
             "department_id", "owner_user_id"}, fields,
        )
        if mapped is None:
            continue
        raw, value = mapped
        branch = select(
            value.get("invoice_no", cast(null(), String)).label("entry"),
            value.get("sales_order_no", cast(null(), String)).label("number"),
            value.get("contract_no", cast(null(), String)).label("contract"), literal(origin).label("origin"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            amount(source, value.get("net", null())).label("cents"),
            amount(source, value.get("invoice_amount", null())).label("posted"),
            value.get("invoice_date", null()).label("posted_on"),
            value.get("red_ref", null()).label("red_ref"), line_witness(raw, origin).label("witness"),
            *access_columns(value, inherited=True),
            case((scope(source, value, inherited=True), 1), else_=0).label("visible") if scoped else literal(1).label("visible"),
            literal("," + ",".join(sorted({item.source.table_name for item in sales})) + ",").label("links"),
        )
        branches.append(branch)
    if not branches:
        return None
    return identify_entries((branches[0] if len(branches) == 1 else union_all(*branches)).cte())


def invoice_assignments(source: MarginWarehouse, parent: CTE, table: CTE, cutoff: date | None) -> CTE:
    if cutoff is not None:
        day = table.c.day
        table = select(table).where(
            day.is_(None) | (func.concat(day, "") <= cutoff.isoformat()),
        ).cte()
    fields = [column.name for column in table.c if column.name != "number"]
    belongs = and_(parent.c.coherent == 1, parent.c.contract == table.c.contract,
                   linked_table(source, table.c.links, parent.c.origin))
    direct = select(
        *(table.c[key] for key in fields), parent.c.number, parent.c.origin.label("order_origin"),
        case((belongs, 1), else_=0).label("attributed"),
    ).join(parent, parent.c.number == table.c.number)
    # 已知销售单优先。不明销售单的合同声明仅标记潜在缺据。
    possible = select(*table.c, parent.c.number.label("target_number"), parent.c.origin.label("order_origin")).join(
        parent, parent.c.contract == table.c.contract,
    ).where(parent.c.number.is_distinct_from(table.c.number)).cte()
    known = order_scope(source, None, candidates=select(possible.c.number).where(possible.c.number.is_not(None)))
    resolved_elsewhere = select(known.c.number).where(
        known.c.number == possible.c.number, known.c.coherent == 1,
    ).correlate(possible).exists() if known is not None else false()
    unresolved = select(
        *(possible.c[key] for key in fields), possible.c.target_number.label("number"), possible.c.order_origin,
        literal(0).label("attributed"),
    ).where(~resolved_elsewhere)
    return union_all(direct, unresolved).cte()


def ordered_invoices(source: MarginWarehouse, parent: CTE, table: CTE, *, cutoff: date | None = None) -> CTE:
    # 截止日只筛本次归集，核红仍在完整的日期投影里找蓝字原件。
    table = select(table, business_day(source, table.c.posted_on).label("day")).cte()
    original = table.alias("red_original")
    bills = invoice_assignments(source, parent, table, cutoff)
    known_number = func.nullif(bills.c.entry, "").is_not(None)
    # 认定冲红优先采用财务签认的净额方向。通用金额只作交叉核对与缺签认时的风险提示。
    negative = or_(bills.c.cents < 0, bills.c.posted < 0)
    conflict = or_(
        and_(bills.c.cents < 0, bills.c.posted >= 0),
        and_(bills.c.cents >= 0, bills.c.posted < 0),
    )
    unresolved = or_(
        ~known_number, and_(bills.c.cents.is_(None), bills.c.posted.is_(None)),
        func.coalesce(conflict, false()), and_(~func.coalesce(negative, false()), func.nullif(bills.c.red_ref, "").is_not(None)),
    )
    credits = select(
        bills.c.red_ref, bills.c.number, bills.c.contract, bills.c.order_origin,
        func.sum(bills.c.cents).label("total"), func.min(bills.c.day).label("first_day"),
    ).where(
        or_(bills.c.cents < 0, func.nullif(bills.c.red_ref, "").is_not(None)),
    ).group_by(bills.c.red_ref, bills.c.number, bills.c.contract, bills.c.order_origin).having(
        func.count() == func.count(case((and_(
            bills.c.attributed == 1, bills.c.visible == 1, bills.c.copies == 1,
            known_number, ~unresolved, bills.c.cents < 0,
        ), bills.c.day))),
    ).cte()
    blue_day = original.c.day
    linked = select(
        original.c.entry, original.c.number, original.c.contract, original.c.witness,
        original.c.origin, original.c.batch, original.c.position, original.c.cents, blue_day.label("day"),
        original.c.scoped, original.c.owner, original.c.department,
    ).join(credits, and_(
        original.c.entry == credits.c.red_ref, original.c.number == credits.c.number,
        original.c.contract == credits.c.contract, -credits.c.total <= original.c.cents,
        linked_table(source, original.c.links, credits.c.order_origin),
        blue_day <= credits.c.first_day,
    )).where(
        original.c.copies == 1, original.c.visible == 1, original.c.cents > 0,
        func.coalesce(original.c.posted >= 0, true()),
        func.nullif(original.c.red_ref, "").is_(None),
    ).cte()
    return select(
        *bills.c, case((or_(negative, unresolved), 1), else_=0).label("credit"),
        linked.c.witness.label("red_link"), linked.c.entry.label("original_entry"),
        linked.c.origin.label("original_origin"), linked.c.batch.label("original_batch"),
        linked.c.position.label("original_position"), linked.c.cents.label("original_cents"),
        linked.c.day.label("original_day"), linked.c.scoped.label("original_scoped"),
        linked.c.owner.label("original_owner"), linked.c.department.label("original_department"),
        case((and_(~unresolved, linked.c.witness.is_not(None)), 1), else_=0).label("red_linked"),
        case((and_(bills.c.attributed == 1, known_number, bills.c.copies == 1,
                   bills.c.visible == 1, ~unresolved), 1), else_=0).label("usable"),
    ).outerjoin(linked, and_(
        linked.c.entry == bills.c.red_ref, linked.c.number == bills.c.number, linked.c.contract == bills.c.contract,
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
            parent.c.signed_on.label("posted_on"), *access_columns(value),
            line_witness(raw, origin).label("witness"), parent.c.number,
            literal(1).label("usable"),
        ).join(parent, and_(
            parent.c.number == value["sales_order_no"], parent.c.contract == value["contract_no"],
            parent.c.origin == origin, parent.c.coherent == 1, scope(source, value),
        )))
    return combine(branches)


def payments(
    source: MarginWarehouse, parent: CTE, invoice_table: CTE, raw_invoices: CTE, *, scoped: bool = True,
) -> CTE | None:
    branches = []
    for binding in source.bindings("payments"):
        origin = binding.source.table_name
        related = source.joins(binding, "invoice_no", "invoices")
        mapped = projection(source, binding, set(),
                            {"invoice_no", "contract_no", "payment_no", "payment_date", "owner_user_id", "department_id"},
                            approved(source, "received", origin))
        if mapped is None:
            continue
        raw, value = mapped
        branches.append(select(
            value.get("payment_no", cast(null(), String)).label("entry"),
            value.get("invoice_no", cast(null(), String)).label("invoice"),
            value.get("contract_no", cast(null(), String)).label("contract"), literal(origin).label("origin"),
            raw.c.ingest_batch_id.label("batch"), raw.c[ROW_NUMBER.value].label("position"),
            amount(source, value.get("net", null())).label("cents"),
            value.get("payment_date", null()).label("posted_on"), line_witness(raw, origin).label("witness"),
            *access_columns(value, inherited=True),
            case((scope(source, value, inherited=True), 1), else_=0).label("visible") if scoped else literal(1).label("visible"),
            literal("," + ",".join(sorted({item.source.table_name for item in related})) + ",").label("links"),
        ))
    if not branches:
        return None
    ranked = identify_entries((branches[0] if len(branches) == 1 else union_all(*branches)).cte())
    # 先确定候选归属，再确认合同、来源及票号唯一性。账务归属在完整台账内判定。
    related_bills = select(
        raw_invoices.c.entry, raw_invoices.c.contract, raw_invoices.c.number, raw_invoices.c.origin, raw_invoices.c.links,
        raw_invoices.c.copies,
    ).where(func.nullif(raw_invoices.c.entry, "").is_not(None), or_(
        raw_invoices.c.number.in_(select(parent.c.number)),
        raw_invoices.c.contract.in_(select(parent.c.contract)),
    )).cte()
    complete_orders = order_scope(source, None, candidates=select(related_bills.c.number))
    if complete_orders is None:
        return None
    confirmed = and_(
        related_bills.c.copies == 1, complete_orders.c.coherent == 1,
        complete_orders.c.contract == related_bills.c.contract, complete_orders.c.contract == ranked.c.contract,
        linked_table(source, related_bills.c.links, complete_orders.c.origin),
        linked_table(source, ranked.c.links, related_bills.c.origin),
    )
    payment_key = (ranked.c.origin, ranked.c.batch, ranked.c.position)
    by_order = select(*payment_key, complete_orders.c.number, case((confirmed, 1), else_=0).label("confirmed")).join(
        related_bills, related_bills.c.entry == ranked.c.invoice,
    ).join(complete_orders, complete_orders.c.number == related_bills.c.number)
    by_claim = select(*payment_key, invoice_table.c.number, literal(0).label("confirmed")).join(
        invoice_table, and_(invoice_table.c.entry == ranked.c.invoice, invoice_table.c.attributed == 0),
    )
    possible = union_all(by_order, by_claim).cte()
    recipient_keys = (possible.c.origin, possible.c.batch, possible.c.position, possible.c.number)
    recipients = select(*recipient_keys, func.max(possible.c.confirmed).label("confirmed")).group_by(*recipient_keys).cte()
    recipient_key = and_(recipients.c.origin == ranked.c.origin, recipients.c.batch == ranked.c.batch,
                         recipients.c.position == ranked.c.position)
    candidates = select(*ranked.c, parent.c.number, recipients.c.confirmed).select_from(
        ranked.join(recipients, recipient_key).join(parent, parent.c.number == recipients.c.number),
    )
    # 有确证归属就不扩散到同合同的其它单。没有确证归属时保留付款声明合同这一线索。
    covered = select(recipients.c.number).where(recipient_key, or_(
        recipients.c.number == parent.c.number, recipients.c.confirmed == 1,
    )).correlate(ranked, parent).exists()
    unresolved = select(*ranked.c, parent.c.number, literal(0).label("confirmed")).select_from(
        ranked.join(parent, parent.c.contract == ranked.c.contract),
    ).where(~covered)
    assigned = union_all(candidates, unresolved).cte()
    return select(
        assigned.c.entry, assigned.c.origin, assigned.c.batch, assigned.c.position, assigned.c.cents, assigned.c.posted_on,
        assigned.c.owner, assigned.c.department, assigned.c.scoped, assigned.c.number, invoice_table.c.entry.label("invoice"),
        invoice_table.c.origin.label("invoice_origin"), invoice_table.c.batch.label("invoice_batch"),
        invoice_table.c.position.label("invoice_position"), invoice_table.c.scoped.label("invoice_scoped"),
        invoice_table.c.owner.label("invoice_owner"), invoice_table.c.department.label("invoice_department"),
        func.concat(assigned.c.witness, ":", invoice_table.c.witness).label("witness"),
        case((and_(assigned.c.copies == 1, assigned.c.visible == 1,
                    func.nullif(assigned.c.entry, "").is_not(None), invoice_table.c.usable == 1), 1), else_=0)
        .label("usable"),
    ).select_from(assigned).outerjoin(invoice_table, and_(
        assigned.c.confirmed == 1, invoice_table.c.number == assigned.c.number,
        assigned.c.invoice == invoice_table.c.entry, assigned.c.contract == invoice_table.c.contract,
        invoice_table.c.attributed == 1, linked_table(source, assigned.c.links, invoice_table.c.origin),
    )).cte()


def required_access(
    physical: CTE, bills: CTE | None, ledger: CTE | None,
) -> CTE:
    """与实时账本使用同一 ACL 选择器，收集全部参与分母和红字核验的物理行。"""
    parts = [select(physical.c.scoped, physical.c.owner, physical.c.department)]
    if bills is not None:
        parts.extend((
            select(bills.c.scoped, bills.c.owner, bills.c.department).where(bills.c.credit == 1),
            select(bills.c.original_scoped, bills.c.original_owner, bills.c.original_department).where(
                bills.c.credit == 1, bills.c.original_scoped.is_not(None),
            ),
        ))
    if ledger is not None:
        parts.append(select(ledger.c.scoped, ledger.c.owner, ledger.c.department))
        if "invoice_scoped" in ledger.c:
            parts.append(select(ledger.c.invoice_scoped, ledger.c.invoice_owner, ledger.c.invoice_department).where(
                ledger.c.invoice_scoped.is_not(None),
            ))
    return (parts[0] if len(parts) == 1 else union_all(*parts)).cte()


def period_rows(
    source: AnalyticsWarehouse, rows: CTE, period: date | None, *,
    start: date | None = None, end: date | None = None,
) -> CTE:
    if period is None and start is None and end is None:
        return rows
    if "day" not in rows.c:
        rows = select(rows, business_day(source, rows.c.posted_on).label("day")).cte()
    day = rows.c.day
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
        day = rows.c.day if "day" in rows.c else business_day(source, rows.c.posted_on)
        eligible = and_(eligible, day.is_not(None))
    return select(
        rows.c.number,
        case((func.count() == func.count(case((eligible, rows.c.cents))), func.sum(rows.c.cents))).label("revenue"),
        func.count().label("entries"),
        witnesses(source, rows.c.witness, rows.c.origin, rows.c.batch, rows.c.position, rows.c.entry).label("witness"),
    ).group_by(rows.c.number).cte()


def red_totals(source: MarginWarehouse, rows: CTE) -> CTE:
    return select(
        rows.c.number,
        witnesses(source, func.concat(rows.c.witness, ":", rows.c.red_link, ":", source.invoice_revision),
                  rows.c.origin, rows.c.batch, rows.c.position).label("witness"),
        func.min(case((and_(rows.c.usable == 1, rows.c.red_linked == 1), 1), else_=0)).label("linked"),
        func.min(case((and_(rows.c.attributed == 1, rows.c.visible == 1, rows.c.copies == 1), 1),
                      else_=0)).label("visible"),
    ).where(rows.c.credit == 1).group_by(rows.c.number).cte()
