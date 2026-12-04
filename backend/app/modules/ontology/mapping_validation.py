from collections import defaultdict
from dataclasses import dataclass
from typing import NamedTuple

import yaml

from app.modules.ingestion.quality_values import text_value
from app.modules.ontology.mapping_allocations import (
    PREVIEW_LIMIT,
    SalesOrders,
    classifications,
    preview_allocations,
    production_rows,
    source_values,
)
from app.modules.ontology.mapping_schemas import (
    Binding,
    Coverage,
    Draft,
    Issue,
    Join,
    PathCode,
    Validation,
    WorkAllocation,
)
from app.modules.ontology.mapping_sources import Warehouse
from app.modules.ontology.mapping_templates import BASE_FIELDS, OBJECTS

CONTRACT_PATHS: set[PathCode] = {"direct", "framework"}
PRODUCTION_PATHS: set[PathCode] = {"make_to_order", "merged"}
PATH_DISCRIMINATORS: dict[str, tuple[str, str, set[PathCode]]] = {
    "contracts": ("contract_type", "合同类型", CONTRACT_PATHS),
    "work_orders": ("production_mode", "生产方式", PRODUCTION_PATHS),
}


class Relation(NamedTuple):
    child: str
    foreign_key: str
    parent: str
    primary_key: str
    label: str


ORDER_CONTRACT = Relation("sales_orders", "contract_no", "contracts", "contract_no", "订单与合同")
ORDER_DETAIL_FIELDS = {"product_code", "order_quantity"}
ORDER_OPPORTUNITY = Relation(
    "sales_orders", "opportunity_no", "opportunities", "opportunity_no", "框架订单与商机"
)
WORK_ORDER = Relation(
    "work_orders", "sales_order_no", "sales_orders", "sales_order_no", "按单生产工单与销售订单"
)
ALLOCATION_WORK = Relation(
    "production_allocations", "work_order_no", "work_orders", "work_order_no", "分配记录与工单"
)
ALLOCATION_SALE = Relation(
    "production_allocations", "sales_order_no", "sales_orders", "sales_order_no", "分配记录与订单"
)
PATH_RELATIONS: dict[PathCode, tuple[Relation, ...]] = {
    "framework": (ORDER_OPPORTUNITY,),
    "make_to_order": (WORK_ORDER,),
    "merged": (ALLOCATION_WORK, ALLOCATION_SALE),
}


class Findings(list[Issue]):
    def append(self, issue: Issue) -> None:
        if len(self) < 100:
            super().append(issue)
        elif len(self) == 100:
            super().append(Issue(message="仍有更多问题，请修正上述记录后重新校验"))


@dataclass
class Resolved:
    binding: Binding
    columns: set[str]

    def column(self, key: str) -> str | None:
        value = self.binding.fields.get(key)
        return value if value in self.columns else None


def _requirements(paths: set[PathCode]) -> tuple[dict[str, tuple[str, ...]], list[Relation]]:
    fields = BASE_FIELDS.copy()
    relations = [
        ORDER_CONTRACT,
        *(
            relation
            for path, group in PATH_RELATIONS.items()
            if path in paths
            for relation in group
        ),
    ]
    if "framework" in paths:
        fields["opportunities"] = ("opportunity_no",)
        fields["sales_orders"] += ("opportunity_no",)
    if "make_to_order" in paths:
        fields["work_orders"] += ("sales_order_no",)
    if "merged" in paths:
        fields["production_allocations"] = ("work_order_no", "sales_order_no", "allocated_quantity")
    return fields, relations


def _binding_sources(
    warehouse: Warehouse,
    bindings: list[Binding],
    paths: set[PathCode],
    issues: Findings,
) -> tuple[dict[str, Resolved], list[Resolved], dict[str, list[Binding]]]:
    main: dict[str, Resolved] = {}
    details: list[Resolved] = []
    inactive: dict[str, list[Binding]] = defaultdict(list)
    seen_sources: set[tuple[str, str, int | None]] = set()
    for binding in bindings:
        obj = OBJECTS.get(binding.object)
        table = binding.source.table_name
        if not obj:
            issues.append(Issue(message=f"业务对象 {binding.object} 不存在"))
            continue
        if obj.kind == "bridge" and "merged" not in paths:
            inactive[table].append(binding)
            continue
        if binding.kind != obj.kind and not (binding.kind == "detail" and obj.supports_detail):
            issues.append(Issue(message=f"{obj.name}不支持此表关系"))
            continue
        if binding.declared_path and (
            binding.kind != "main"
            or obj.code not in PATH_DISCRIMINATORS
            or binding.declared_path not in PATH_DISCRIMINATORS[obj.code][2]
        ):
            issues.append(Issue(message=f"{obj.name}的来源路径声明不适用"))
        key = (obj.code, table, binding.source.batch_id)
        if key in seen_sources or (binding.kind != "detail" and obj.code in main):
            issues.append(Issue(message=f"{obj.name}重复绑定了 {table} 或存在多个主来源"))
            continue
        seen_sources.add(key)
        try:
            columns = warehouse.columns(binding.source)
        except ValueError as error:
            issues.append(Issue(message=f"{obj.name}的 {table} 无法使用，{error}"))
            columns = set()
        if columns:
            for column in sorted(set(binding.fields.values()) - columns):
                issues.append(Issue(message=f"{obj.name}的 {table} 中找不到列 {column}"))
        resolved = Resolved(binding, columns)
        if binding.kind == "detail":
            details.append(resolved)
        else:
            main[obj.code] = resolved
    return main, details, inactive


def _join_key(join: Join) -> tuple[str, str, str, str]:
    return join.from_table, join.from_column, join.to_table, join.to_column


def _path_fields(
    fields: dict[str, tuple[str, ...]],
    main: dict[str, Resolved],
    paths: set[PathCode],
    overrides: dict[PathCode, str],
) -> None:
    for obj, (discriminator, label, group) in PATH_DISCRIMINATORS.items():
        selected = paths & group
        resolved = main.get(obj)
        if resolved is not None:
            columns = {column.casefold() for column in resolved.columns}
            if (
                len(selected) == 1
                and resolved.binding.declared_path in selected
                and not selected.intersection(overrides)
                and not resolved.column(discriminator)
                and not columns.intersection({discriminator, label})
            ):
                continue
        fields[obj] += (discriminator,)


def _legacy_key(
    binding: Binding, field: str, column: str, visible_columns: dict[str, set[str]]
) -> bool:
    if configured := binding.fields.get(field):
        return configured == column
    return column == field and column not in visible_columns.get(binding.source.table_name, set())


def _join_paths(
    join: Join, primary: dict[str, Binding], visible_columns: dict[str, set[str]]
) -> set[PathCode]:
    matches: set[PathCode] = set()
    for path, relations in PATH_RELATIONS.items():
        for relation in relations:
            child, parent = primary.get(relation.child), primary.get(relation.parent)
            if (
                child is None
                or parent is None
                or join.from_table != child.source.table_name
                or join.to_table != parent.source.table_name
            ):
                continue
            # 显式归属独立于字段改动。旧草稿仅在两端确实使用标准键时识别路径。
            if join.path == path or (
                "path" not in join.model_fields_set
                and _legacy_key(child, relation.foreign_key, join.from_column, visible_columns)
                and _legacy_key(parent, relation.primary_key, join.to_column, visible_columns)
            ):
                matches.add(path)
    return matches


def _has_relation(
    child: Resolved | None,
    key: str,
    parent: Resolved | None,
    identity: str,
    joins: set[tuple[str, str, str, str]],
) -> bool:
    if child is None or parent is None:
        return False
    from_column, to_column = child.column(key), parent.column(identity)
    return bool(
        from_column
        and to_column
        and (
            child.binding.source.table_name,
            from_column,
            parent.binding.source.table_name,
            to_column,
        )
        in joins
    )


def _check_reference(
    values: list[str], keys: set[str], duplicates: set[str], label: str, issues: Findings
) -> None:
    missing = sum(not value or value not in keys for value in values)
    ambiguous = sum(value in duplicates for value in values)
    if missing:
        issues.append(Issue(message=f"{label}有 {missing} 行对单键为空或找不到对应记录"))
    if ambiguous:
        issues.append(Issue(message=f"{label}有 {ambiguous} 行匹配到多个记录，请核对主键或批次"))


def _key_set(warehouse: Warehouse, binding: Binding, key: str) -> tuple[set[str], set[str]]:
    keys: set[str] = set()
    duplicates: set[str] = set()
    for (value,) in warehouse.rows(binding.source, [binding.fields[key]]):
        identity = text_value(value)
        if identity in keys:
            duplicates.add(identity)
        keys.add(identity)
    return keys, duplicates


def _manual_join_checks(
    warehouse: Warehouse,
    sources: list[Resolved],
    joins: set[tuple[str, str, str, str]],
    modeled: set[tuple[str, str, str, str]],
    issues: Findings,
) -> None:
    for from_table, from_column, to_table, to_column in sorted(joins - modeled):
        left = [
            item.binding.source
            for item in sources
            if item.binding.source.table_name == from_table and from_column in item.columns
        ]
        right = [
            item.binding.source
            for item in sources
            if item.binding.source.table_name == to_table and to_column in item.columns
        ]
        label = f"对单键 {from_table}.{from_column} → {to_table}.{to_column}"
        if any(ref != left[0] for ref in left) or any(ref != right[0] for ref in right):
            issues.append(Issue(message=f"{label}匹配到多个来源，请明确唯一批次"))
            continue
        keys: set[str] = set()
        duplicates: set[str] = set()
        for (raw_key,) in warehouse.rows(right[0], [to_column]):
            if key := text_value(raw_key):
                if key in keys:
                    duplicates.add(key)
                keys.add(key)
        values = [text_value(raw_key) for (raw_key,) in warehouse.rows(left[0], [from_column])]
        _check_reference(values, keys, duplicates, label, issues)


def _check_sales(
    warehouse: Warehouse,
    main: dict[str, Resolved],
    paths: set[PathCode],
    overrides: dict[PathCode, str],
    issues: Findings,
) -> SalesOrders:
    sales = main["sales_orders"].binding
    contracts = main["contracts"].binding
    contract_types: dict[str, str] = {}
    duplicate_contracts: set[str] = set()
    relevant_contracts: set[str] = set()
    contract_fields = [contracts.fields["contract_no"]]
    if mode := main["contracts"].column("contract_type"):
        contract_fields.append(mode)
    fallback = next(iter(paths & CONTRACT_PATHS), "")
    types = classifications(CONTRACT_PATHS, overrides)
    for raw_key, *raw_mode in warehouse.rows(contracts.source, contract_fields):
        key = text_value(raw_key)
        if not key:
            continue
        if key in contract_types:
            duplicate_contracts.add(key)
        kind = types.get(text_value(raw_mode[0]), "") if raw_mode else fallback
        if not kind or kind in paths:
            relevant_contracts.add(key)
        contract_types[key] = kind

    sales_fields = [sales.fields["sales_order_no"], sales.fields["contract_no"]]
    if "framework" in paths:
        sales_fields.append(sales.fields["opportunity_no"])
    joined_contracts: list[str] = []
    framework_opportunities: list[str] = []
    unknown_contract = 0
    missing_orders = 0
    seen: set[str] = set()
    sales_orders = SalesOrders()
    for raw_order, raw_contract, *raw_opportunity in warehouse.rows(sales.source, sales_fields):
        order = text_value(raw_order)
        contract = text_value(raw_contract)
        if order in seen:
            sales_orders.duplicates.add(order)
        seen.add(order)
        if not contract:
            joined_contracts.append(contract)
            continue
        if contract in duplicate_contracts and contract in relevant_contracts:
            joined_contracts.append(contract)
            continue
        if contract in contract_types:
            kind = contract_types[contract]
            if not kind:
                unknown_contract += 1
            if kind and kind not in paths:
                sales_orders.inactive.add(order)
                continue
            if kind:
                if order:
                    sales_orders.active.add(order)
                else:
                    missing_orders += 1
            if kind == "framework" and raw_opportunity:
                framework_opportunities.append(text_value(raw_opportunity[0]))
        joined_contracts.append(contract)
    if unknown_contract:
        issues.append(
            Issue(message=f"有 {unknown_contract} 条销售订单的合同类型无法识别，请核对来源值")
        )
    if missing_orders:
        issues.append(Issue(message=f"启用路径下有 {missing_orders} 行销售订单号为空"))
    if duplicates := sales_orders.active & sales_orders.duplicates:
        issues.append(
            Issue(message=f"启用路径下有 {len(duplicates)} 个销售订单号重复，请选定有效批次")
        )
    _check_reference(
        joined_contracts, set(contract_types), duplicate_contracts, ORDER_CONTRACT.label, issues
    )
    if "framework" in paths:
        keys, duplicates = _key_set(warehouse, main["opportunities"].binding, "opportunity_no")
        _check_reference(framework_opportunities, keys, duplicates, ORDER_OPPORTUNITY.label, issues)
    return sales_orders


def _check_work_identities(
    works: list[tuple[str, tuple[object, ...]]], duplicate_keys: set[str], issues: Findings
) -> set[str]:
    blocked: set[str] = set()
    for _, (raw_work, *_) in works:
        work = text_value(raw_work)
        if (not work or work in duplicate_keys) and work not in blocked:
            blocked.add(work)
            issues.append(
                Issue(message=f"工单号 {work} 重复，请选定有效批次" if work else "生产工单号为空")
            )
    return blocked


def _data_checks(
    warehouse: Warehouse,
    main: dict[str, Resolved],
    details: list[Resolved],
    paths: set[PathCode],
    overrides: dict[PathCode, str],
    allocation_page: int,
    issues: Findings,
) -> tuple[list[WorkAllocation], int]:
    sales_orders = _check_sales(warehouse, main, paths, overrides, issues)
    sales = main["sales_orders"].binding
    work = main["work_orders"].binding
    requested = ("work_order_no", "completed_quantity", "product_code")
    if "make_to_order" in paths:
        requested += ("sales_order_no",)
    works = production_rows(warehouse, work, requested, paths & PRODUCTION_PATHS, overrides, issues)
    _, duplicate_work_keys = _key_set(warehouse, work, "work_order_no")
    blocked_work_orders = _check_work_identities(works, duplicate_work_keys, issues)
    if "make_to_order" in paths:
        direct = [text_value(row[3]) for mode, row in works if mode == "make_to_order"]
        _check_reference(
            direct, sales_orders.active, sales_orders.duplicates, WORK_ORDER.label, issues
        )
    for detail in details:
        obj = OBJECTS[detail.binding.object]
        identity = obj.fields[0].code
        keys, duplicates = _key_set(warehouse, main[obj.code].binding, identity)
        foreign = [
            text_value(value)
            for (value,) in warehouse.rows(detail.binding.source, [detail.binding.fields[identity]])
        ]
        _check_reference(foreign, keys, duplicates, f"{obj.name}的主从表", issues)
    if "merged" in paths:
        return preview_allocations(
            warehouse,
            main["production_allocations"].binding,
            works,
            sales,
            [detail.binding for detail in details if detail.binding.object == "sales_orders"],
            sales_orders,
            blocked_work_orders,
            allocation_page,
            issues,
        )
    return [], 0


def validate_mapping(warehouse: Warehouse, draft: Draft, allocation_page: int = 1) -> Validation:
    issues = Findings()
    paths = set(draft.enabled_paths)
    if len(paths) != len(draft.enabled_paths):
        issues.append(Issue(message="业务路径重复，请只选择一次"))
    if not paths & CONTRACT_PATHS or not paths & PRODUCTION_PATHS:
        issues.append(Issue(message="请至少启用一种合同路径和一种生产路径"))
    for group in (CONTRACT_PATHS, PRODUCTION_PATHS):
        first, second = [source_values(path, draft.path_values) for path in group]
        if "" in (first | second) or first & second:
            issues.append(Issue(message="同一组业务路径的来源值应非空且互不重复"))

    fields, relations = _requirements(paths)
    main, details, inactive = _binding_sources(warehouse, draft.bindings, paths, issues)
    _path_fields(fields, main, paths, draft.path_values)
    visible_columns: dict[str, set[str]] = defaultdict(set)
    for resolved in (*main.values(), *details):
        visible_columns[resolved.binding.source.table_name].update(resolved.columns)

    joins: set[tuple[str, str, str, str]] = set()
    primary = {item.object: item for item in draft.bindings if item.kind != "detail"}
    passive_sources: list[Resolved] = []
    loaded: set[str] = set()
    for join in draft.joins:
        key = _join_key(join)
        assigned_paths = _join_paths(join, primary, visible_columns)
        if join.path and not assigned_paths:
            issues.append(Issue(message="对单键的业务路径与两端对象不符"))
            continue
        if assigned_paths and assigned_paths.isdisjoint(paths):
            continue
        for table in (join.from_table, join.to_table):
            if table in loaded:
                continue
            loaded.add(table)
            for binding in inactive.get(table, ()):
                try:
                    columns = warehouse.columns(binding.source)
                except ValueError as error:
                    issues.append(Issue(message=f"人工对单表 {table} 无法使用，{error}"))
                    continue
                visible_columns[table].update(columns)
                passive_sources.append(Resolved(binding, columns))
        if join.from_column not in visible_columns.get(
            join.from_table, set()
        ) or join.to_column not in visible_columns.get(join.to_table, set()):
            issues.append(
                Issue(
                    message=f"对单键 {join.from_table}.{join.from_column} → "
                    f"{join.to_table}.{join.to_column} 未指向已绑定的落仓列"
                )
            )
            continue
        joins.add(key)

    mapped = 0
    modeled: set[tuple[str, str, str, str]] = set()
    covered_by_details: set[str] = set()
    required = sum(map(len, fields.values())) + len(relations) + len(details)
    for detail in details:
        obj = OBJECTS[detail.binding.object]
        identity = obj.fields[0].code
        if _has_relation(detail, identity, main.get(obj.code), identity, joins):
            mapped += 1
            parent = main[obj.code].binding
            modeled.add(
                (
                    detail.binding.source.table_name,
                    detail.binding.fields[identity],
                    parent.source.table_name,
                    parent.fields[identity],
                )
            )
            if obj.code == "sales_orders":
                covered_by_details.update(key for key in ORDER_DETAIL_FIELDS if detail.column(key))
        else:
            issues.append(
                Issue(
                    message=f"{obj.name}从表 {detail.binding.source.table_name} 需要设置主从对单键"
                )
            )
    for code, mandatory in fields.items():
        resolved = main.get(code)
        missing = [
            key
            for key in mandatory
            if not (resolved and resolved.column(key))
            and not (code == "sales_orders" and key in covered_by_details)
        ]
        mapped += len(mandatory) - len(missing)
        if missing:
            obj = OBJECTS[code]
            labels = "、".join(field.name for field in obj.fields if field.code in missing)
            issues.append(Issue(message=f"{obj.name}需要绑定{labels}"))
    for relation in relations:
        if _has_relation(
            main.get(relation.child),
            relation.foreign_key,
            main.get(relation.parent),
            relation.primary_key,
            joins,
        ):
            mapped += 1
            child = main[relation.child].binding
            parent = main[relation.parent].binding
            modeled.add(
                (
                    child.source.table_name,
                    child.fields[relation.foreign_key],
                    parent.source.table_name,
                    parent.fields[relation.primary_key],
                )
            )
        else:
            issues.append(Issue(message=f"请设置{relation.label}的对单键"))
    if not issues:
        _manual_join_checks(
            warehouse, [*main.values(), *details, *passive_sources], joins, modeled, issues
        )
    allocations, count = (
        ([], 0)
        if issues
        else _data_checks(
            warehouse, main, details, paths, draft.path_values, allocation_page, issues
        )
    )
    return Validation(
        valid=not issues,
        coverage=Coverage(mapped=mapped, required=required),
        issues=issues,
        allocation_preview=allocations,
        allocation_count=count,
        allocation_page=allocation_page,
        allocation_page_size=PREVIEW_LIMIT,
        yaml=yaml.safe_dump(
            draft.model_dump(mode="json", exclude_unset=True), allow_unicode=True, sort_keys=False
        ),
    )
