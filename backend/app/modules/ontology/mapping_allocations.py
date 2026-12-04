from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext

from app.modules.ingestion.quality_values import text_value
from app.modules.ontology.mapping_schemas import (
    Allocation,
    Binding,
    Issue,
    PathCode,
    WorkAllocation,
)
from app.modules.ontology.mapping_sources import Warehouse
from app.modules.ontology.mapping_templates import PATH_LABELS

PREVIEW_LIMIT = 100


@dataclass
class SalesOrders:
    active: set[str] = field(default_factory=set)
    inactive: set[str] = field(default_factory=set)
    duplicates: set[str] = field(default_factory=set)


def quantity(value: object) -> Decimal | None:
    try:
        number = Decimal(text_value(value))
    except InvalidOperation:
        return None
    if number.is_zero():
        return Decimal(0)
    if not number.is_finite() or number < 0 or not -28 <= number.adjusted() <= 28:
        return None
    parts = number.as_tuple()
    if not isinstance(parts.exponent, int):
        return None
    excess = -28 - parts.exponent
    if excess <= 0:
        return number
    if any(parts.digits[-excess:]):
        return None
    return Decimal((parts.sign, parts.digits[:-excess] or (0,), -28))


def number_for_display(value: Decimal) -> int | str:
    # 小数及超出浏览器整数安全范围的值以精确文本返回。
    if value == value.to_integral_value() and value <= 2**53 - 1:
        return int(value)
    return format(value, "f")


def source_values(path: PathCode, overrides: dict[PathCode, str]) -> set[str]:
    if path in overrides:
        return {overrides[path].strip()}
    values = {path, PATH_LABELS[path]}
    if path == "merged":
        values.add("合产")
    return values


def classifications(paths: set[PathCode], overrides: dict[PathCode, str]) -> dict[str, PathCode]:
    return {label: path for path in paths for label in source_values(path, overrides)}


def production_rows(
    warehouse: Warehouse,
    binding: Binding,
    requested: tuple[str, ...],
    enabled: set[PathCode],
    overrides: dict[PathCode, str],
    issues: list[Issue],
) -> list[tuple[str, tuple[object, ...]]]:
    modes = classifications({"make_to_order", "merged"}, overrides)
    default = next(iter(enabled)) if len(enabled) == 1 else ""
    columns = [binding.fields[key] for key in requested]
    mode_column = binding.fields.get("production_mode")
    if not mode_column:
        return [(default, row) for row in warehouse.rows(binding.source, columns)]
    rows: list[tuple[str, tuple[object, ...]]] = []
    unknown = 0
    for *values, mode in warehouse.rows(binding.source, [*columns, mode_column]):
        path = modes.get(text_value(mode))
        if not path:
            unknown += 1
        elif path in enabled:
            rows.append((path, tuple(values)))
    if unknown:
        issues.append(Issue(message=f"生产工单中有 {unknown} 行无法识别生产方式，请核对来源值"))
    return rows


def preview_allocations(
    warehouse: Warehouse,
    bridge: Binding,
    works: list[tuple[str, tuple[object, ...]]],
    sales: Binding,
    sales_details: list[Binding],
    sales_orders: SalesOrders,
    blocked_work_orders: set[str],
    page: int,
    issues: list[Issue],
) -> tuple[list[WorkAllocation], int]:
    """按明确的记录逐笔汇总。超额或不可信工单不生成余额。"""
    orders: dict[str, set[str]] = {}
    main_columns = [sales.fields["sales_order_no"]]
    if product_column := sales.fields.get("product_code"):
        main_columns.append(product_column)
    for raw_order, *raw_products in warehouse.rows(sales.source, main_columns):
        order = text_value(raw_order)
        if order in sales_orders.active:
            orders[order] = {product for value in raw_products if (product := text_value(value))}
    for detail in sales_details:
        if column := detail.fields.get("product_code"):
            for raw_order, raw_product in warehouse.rows(
                detail.source, [detail.fields["sales_order_no"], column]
            ):
                order, product = text_value(raw_order), text_value(raw_product)
                if order in orders and product:
                    orders[order].add(product)

    completed: dict[str, tuple[Decimal, str]] = {}
    blocked = blocked_work_orders.copy()
    for mode, (raw_work, raw_total, raw_product, *_) in works:
        work, product = text_value(raw_work), text_value(raw_product)
        if mode != "merged":
            continue
        total = quantity(raw_total)
        if not work or not product or total is None:
            issues.append(Issue(message="合产工单缺少有效工单号、产品编码或完工数量，无法核对分配"))
            blocked.add(work)
            continue
        completed[work] = (total, product)

    bridge_columns = [
        bridge.fields[key] for key in ("work_order_no", "sales_order_no", "allocated_quantity")
    ]
    if allocation_id := bridge.fields.get("allocation_no"):
        bridge_columns.append(allocation_id)

    allocations: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    balance: dict[str, Decimal] = {work: total for work, (total, _) in completed.items()}
    allocation_keys: dict[str, str] = {}
    with localcontext() as arithmetic:
        # 仓库数量有效指数为 -28 至 28，小数最多 28 位。每次从完工余额扣减，
        # 不累计超量值，60 位足够容纳任意一步减法的所有有效位。
        arithmetic.prec = 60
        for raw_work, raw_order, raw_quantity, *record in warehouse.rows(
            bridge.source, bridge_columns
        ):
            work, order = text_value(raw_work), text_value(raw_order)
            amount = quantity(raw_quantity)
            key = text_value(record[0]) if record else None
            if key is not None and (not key or key in allocation_keys):
                issues.append(Issue(message=f"工单 {work or '（空）'} 的分配记录号为空或重复"))
                blocked.add(work)
                if key in allocation_keys:
                    blocked.add(allocation_keys[key])
                continue
            if key is not None:
                allocation_keys[key] = work
            if work in blocked:
                continue
            if order in sales_orders.inactive and order not in sales_orders.active:
                issues.append(
                    Issue(
                        message=f"工单 {work or '（空）'} 的分配记录指向未启用合同路径的订单 {order}"
                    )
                )
                blocked.add(work)
                continue
            if (
                work not in completed
                or not order
                or order not in orders
                or order in sales_orders.duplicates
                or completed[work][1] not in orders[order]
                or amount is None
            ):
                issues.append(
                    Issue(
                        message=f"工单 {work or '（空）'} 的分配记录无法核对"
                        "工单、销售订单、产品编码或分配数量"
                    )
                )
                blocked.add(work)
                continue
            balance[work] -= amount
            if balance[work] < 0:
                issues.append(Issue(message=f"工单 {work} 的分配数量超过完工数量"))
                blocked.add(work)
                continue
            allocations[work][order] += amount

        result: list[WorkAllocation] = []
        first = (page - 1) * PREVIEW_LIMIT
        count = 0
        for work, (total, _) in sorted(completed.items()):
            if work in blocked:
                continue
            assigned = allocations.get(work, {})
            count += 1
            if first < count <= first + PREVIEW_LIMIT:
                result.append(
                    WorkAllocation(
                        work_order_no=work,
                        completed_quantity=number_for_display(total),
                        allocations=[
                            Allocation(
                                sales_order_no=order, allocated_quantity=number_for_display(amount)
                            )
                            for order, amount in sorted(assigned.items())
                        ],
                        unallocated_quantity=number_for_display(balance[work]),
                    )
                )
    return result, count
