from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import BaseModel, Field

from app.modules.analytics.overview_service import ZERO, business_event_date
from app.modules.analytics.playbook_traces import FulfillmentWarehouse, RawEvidence
from app.modules.analytics.schemas import Order
from app.modules.ingestion.quality_values import text_value
from app.modules.system.models import DataScope
from ontology_core.values import quantity
from otc_domain_pack.mapping_allocations import classifications
from otc_domain_pack.mapping_templates import CONTRACT_PATHS

RATE_UNIT = "ratio"


class FrameworkExecution(BaseModel):
    unit: Literal["ratio"] = RATE_UNIT
    rate: Decimal | None = None
    delivered_quantity: Decimal | None = None
    agreed_quantity: Decimal | None = None
    reasons: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class ContractSource:
    table: str
    agreed: Decimal | None
    signed_on: date | None
    evidence: RawEvidence | None


def framework_sources(
    warehouse: FulfillmentWarehouse, day: date
) -> dict[str, list[ContractSource]]:
    paths = CONTRACT_PATHS.intersection(warehouse.draft.enabled_paths)
    default_path = next(iter(paths)) if len(paths) == 1 else None
    paths_by_value = classifications(CONTRACT_PATHS, warehouse.draft.path_values)
    sources: dict[str, list[ContractSource]] = defaultdict(list)
    for binding in warehouse.bindings("contracts"):
        if not warehouse.usable(binding, {"contract_no"}):
            continue
        fields = ("contract_no", "contract_type", "contract_quantity", "signed_date")
        for row in warehouse.rows(
            "contracts", fields, selectors=[(binding, None)], include_source=True
        ):
            kind = (
                paths_by_value.get(text_value(row["contract_type"]))
                if "contract_type" in binding.fields
                else binding.declared_path or default_path
            )
            if kind != "framework" or binding.declared_path not in (None, kind):
                continue
            number = text_value(row["contract_no"])
            signed_on = business_event_date(row["signed_date"])
            if number and (signed_on is None or signed_on <= day):
                agreed = quantity(row["contract_quantity"])
                source = warehouse.source(row, "框架合同约定数量", number, "contracts")
                sources[number].append(
                    ContractSource(binding.source.table_name, agreed, signed_on, source)
                )
    return sources


def complete_order_scope(
    warehouse: FulfillmentWarehouse, sources: dict[str, list[ContractSource]]
) -> set[str]:
    """只核定已获准合同的关联覆盖，隐藏订单的标识、数量和条款不进入结果。"""
    covered: set[str] = set()
    incomplete: set[str] = set()
    for binding in warehouse.bindings("sales_orders"):
        if binding.declared_path not in (None, "framework"):
            continue
        if not warehouse.usable(binding, {"contract_no"}):
            continue
        field = binding.fields["contract_no"]
        tables = {
            item.source.table_name for item in warehouse.joins(binding, "contract_no", "contracts")
        }
        matched = (
            {
                number
                for number, rows in sources.items()
                if len(rows) == 1 and rows[0].table in tables
            }
            if warehouse.usable(binding, {"sales_order_no"})
            else set()
        )
        unmatched = sources.keys() - matched
        if unmatched:
            incomplete.update(
                text_value(value)
                for (value,) in warehouse.scan(
                    binding, (field,), relation=(field, unmatched), within_scope=False
                )
            )
        covered.update(matched)
        if matched and warehouse.context.data_scope != DataScope.ALL:
            if {"department_id", "owner_user_id"}.isdisjoint(binding.fields):
                incomplete.update(
                    text_value(value)
                    for (value,) in warehouse.scan(
                        binding, (field,), relation=(field, matched), within_scope=False
                    )
                )
            else:
                incomplete.update(warehouse.withheld_keys(binding, field, matched, None))
    return covered - incomplete


def deliveries_by_order(
    warehouse: FulfillmentWarehouse, orders: dict[str, Order], day: date, *, signed: bool
) -> dict[str, Decimal]:
    if not orders:
        return {}

    def current(_number: str, value: object) -> bool:
        posted = business_event_date(value)
        return posted is None or posted <= day

    raw, covered = warehouse.related_rows(
        "shipments",
        "sales_orders",
        "sales_order_no",
        orders.keys(),
        {"shipment_no", "shipped_quantity", "shipped_date"},
        activity=("shipped_date", current),
    )
    for binding in warehouse.bindings("shipments"):
        if warehouse.usable(binding, {"sales_order_no"}) and not warehouse.usable(
            binding, {"shipment_no", "shipped_quantity", "shipped_date"}
        ):
            parent_key = binding.fields["sales_order_no"]
            covered.difference_update(
                text_value(value)
                for (value,) in warehouse.scan(
                    binding,
                    (parent_key,),
                    relation=(parent_key, orders.keys()),
                    within_scope=False,
                )
            )
    expected: dict[str, set[str]] = defaultdict(set)
    for row in raw:
        if current("", row["shipped_date"]):
            number = text_value(row["sales_order_no"])
            expected[number].add(text_value(row["shipment_no"]))
            if business_event_date(row["shipped_date"]) is None:
                covered.discard(number)
    results = {}
    for number, order in orders.items():
        if (
            number not in covered
            or order.review_sources
            or order.review_shipment_nos
            or expected[number] != {row.shipment_no for row in order.shipments}
        ):
            continue
        quantities = [
            row.signed_quantity if signed else row.shipped_quantity for row in order.shipments
        ]
        if all(amount is not None for amount in quantities):
            results[number] = sum((amount for amount in quantities if amount is not None), ZERO)
    return results


def framework_execution(
    warehouse: FulfillmentWarehouse, orders: list[Order], day: date, *, signed: bool
) -> tuple[FrameworkExecution, list[RawEvidence]]:
    if "framework" not in warehouse.draft.enabled_paths:
        return FrameworkExecution(reasons=["当前生效映射未启用框架合同。"]), []
    source = framework_sources(warehouse, day)
    if not any(
        warehouse.usable(binding, {"contract_quantity"})
        for binding in warehouse.bindings("contracts")
    ):
        reason = "当前生效映射缺少框架合同约定数量。"
        pending = [
            record.model_copy(update={
                "label": "框架合同约定数量待核", "observed_date": row.signed_on, "review_reason": reason,
            })
            for rows in source.values()
            for row in rows
            if (record := row.evidence) is not None
        ]
        return FrameworkExecution(reasons=[reason]), pending
    if not source:
        return FrameworkExecution(reasons=["当前可查范围内没有已生效的框架合同。"]), []
    numbers = set(source)
    unique = warehouse.related_keys("contracts", "contract_no", numbers)
    covered = complete_order_scope(warehouse, source)
    order_groups: dict[str, set[str]] = defaultdict(set)
    for row in warehouse.rows("sales_orders", ("sales_order_no", "contract_no")):
        if (number := text_value(row["contract_no"])) in numbers:
            order_groups[number].add(text_value(row["sales_order_no"]))
    relevant = {number for group in order_groups.values() for number in group}
    deliveries = deliveries_by_order(
        warehouse,
        {order.sales_order_no: order for order in orders if order.sales_order_no in relevant},
        day,
        signed=signed,
    )
    reasons = set()
    evidence = []
    agreed_total = delivered_total = ZERO
    delivery_gap = "部分框架合同缺少当前口径所需的完整发收依据。"
    for number, rows in source.items():
        complete = len(rows) == 1 and number in unique and number in covered
        verified_deliveries = order_groups[number] <= deliveries.keys()
        visible_agreed = complete and (
            verified_deliveries or warehouse.context.data_scope == DataScope.ALL
        )
        agreed = rows[0].agreed
        reason = None
        if not complete:
            reason = "部分框架合同的记录归属或订单范围无法完整核对。"
        elif not visible_agreed:
            reason = delivery_gap
        elif rows[0].signed_on is None:
            reason = "部分框架合同缺少可核实的签订日期，无法确认在所选业务日生效。"
        elif agreed is None or rows[0].evidence is None:
            reason = "部分框架合同缺少可定位的约定数量。"
        elif agreed == ZERO:
            reason = "部分框架合同约定数量为零。"
        elif not verified_deliveries:
            reason = delivery_gap
        else:
            agreed_total += agreed
            delivered_total += sum((deliveries[key] for key in order_groups[number]), ZERO)
        if reason is not None:
            reasons.add(reason)
        for row in rows:
            if (record := row.evidence) is not None:
                record.observed_date = row.signed_on
                record.observed_quantity = row.agreed if visible_agreed else None
                if reason is not None:
                    record.label = "框架合同约定数量待核"
                    record.review_reason = reason
                evidence.append(record)
    if reasons:
        # 任何合同无法核算时，当前范围的汇总比率仍为未知。
        return FrameworkExecution(reasons=sorted(reasons)), evidence
    with localcontext(prec=28):
        rate = delivered_total / agreed_total
    return FrameworkExecution(
        rate=rate,
        delivered_quantity=delivered_total,
        agreed_quantity=agreed_total,
    ), evidence
