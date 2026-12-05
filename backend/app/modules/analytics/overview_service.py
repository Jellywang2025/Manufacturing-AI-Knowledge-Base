from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.analytics.models import OverviewPreference, OverviewSettings, SettlementRevision
from app.modules.analytics.schemas import (
    AllocationView,
    MetricDefinition,
    MissingItem,
    Order,
    OrderLabel,
    Overview,
    Priority,
    Receivable,
    ReceivableStatus,
    ReferenceLetter,
    Shipment,
    SupplementSource,
    WorkOrder,
)
from app.modules.analytics.warehouse import AnalyticsWarehouse, ContractRow
from app.modules.ingestion.quality_values import date_value, text_value
from app.modules.ontology.mapping_allocations import classifications, quantity
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.system.models import DataScope, utc_now

ZERO = Decimal(0)
BUSINESS_TZ = timezone(timedelta(hours=8))
DEFAULT_WARNING_DAYS = 7


def business_date() -> date:
    return utc_now().astimezone(BUSINESS_TZ).date()


def preference(db: Session, context: PermissionContext) -> Priority:
    row = db.get(OverviewPreference, (context.selected_workspace(), context.user_id))
    return "receivables_first" if row and row.priority == "receivables_first" else "order_first"


def warning_days(db: Session, context: PermissionContext) -> int:
    row = db.get(OverviewSettings, context.selected_workspace())
    return row.warning_days if row else DEFAULT_WARNING_DAYS


# 履约事实与财务分类沿用固定口径，交付率分子引用已生效的裁决方法。
OTC_METRICS = {
    "framework_execution_rate": "框架合同已交付数量 ÷ 约定数量",
    "unshipped_quantity": "订单数量减已发数量，最低为零",
    "awaiting_receipt_quantity": "缺有效签收凭据的已发数量",
    "shipment_difference": "已发数量与已核实签收数量的差额",
    "unallocated_quantity": "合产完工数量减明确分配数量",
    "overdue_receivables": "三项逾期条件齐备的未收齐金额",
    "upcoming_receivables": "处于预警期内的未收齐金额",
    "insufficient_receivables": "资料不足记录中已明确的未收齐金额",
}


def effective_ruling(
    db: Session, workspace_id: int, mapping_id: int, today: date
) -> RulingVersion | None:
    return db.scalar(
        select(RulingVersion)
        .join(RulingCard, RulingCard.id == RulingVersion.card_id)
        .where(
            RulingCard.workspace_id == workspace_id,
            RulingCard.mapping_version_id == mapping_id,
            RulingVersion.effective_on <= today,
        )
        .order_by(RulingVersion.effective_on.desc(), RulingVersion.id.desc())
        .limit(1)
    )


def shipment_view(row: dict[str, object]) -> Shipment:
    shipped, signed = quantity(row["shipped_quantity"]), quantity(row["signed_quantity"])
    signed_on = date_value(row["customer_signed_at"])
    difference = (
        shipped - signed if shipped is not None and signed is not None and signed_on else None
    )
    return Shipment(
        shipment_no=text_value(row["shipment_no"]),
        shipped_quantity=shipped,
        signed_quantity=signed,
        shipped_date=date_value(row["shipped_date"]),
        signed_date=signed_on,
        difference_quantity=difference,
    )


def group_by(rows: Sequence[dict[str, object]], key: str) -> dict[str, list[dict[str, object]]]:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for entry in rows:
        if value := text_value(entry[key]):
            grouped[value].append(entry)
    return grouped


def shipment_totals(
    shipments: list[Shipment], promised: date | None, today: date
) -> tuple[Decimal | None, Decimal | None]:
    total = on_time = ZERO
    dated = True
    for shipment in shipments:
        if shipment.shipped_quantity is None:
            return None, None
        if shipment.shipped_date is None:
            dated = False
        if shipment.shipped_date is None or shipment.shipped_date <= today:
            total += shipment.shipped_quantity
        if promised and shipment.shipped_date and shipment.shipped_date <= promised:
            on_time += shipment.shipped_quantity
    return total, on_time if dated else None


def order_views(warehouse: AnalyticsWarehouse, today: date, days: int) -> list[Order]:
    orders_in_scope = warehouse.rows("sales_orders", warehouse.object_fields("sales_orders"))
    active_contracts = warehouse.enabled_order_contracts(
        {text_value(row["contract_no"]) for row in orders_in_scope}
    )
    source = group_by(
        [row for row in orders_in_scope if text_value(row["contract_no"]) in active_contracts],
        "sales_order_no",
    )
    keys = warehouse.related_keys("sales_orders", "sales_order_no", set(source))
    details = group_by(
        warehouse.detail_rows(
            "sales_orders", "sales_order_no", keys, ("sales_order_no", "order_quantity")
        ),
        "sales_order_no",
    )
    shipment_rows, shipment_keys = warehouse.related_rows(
        "shipments", "sales_orders", "sales_order_no", keys, {"shipment_no", "shipped_quantity"}
    )
    related = group_by(shipment_rows, "sales_order_no")
    orders = []
    for number, rows in sorted(source.items()):
        promises = {date_value(row["promised_date"]) for row in rows}
        promised = next(iter(promises)) if len(promises) == 1 else None
        amounts = [quantity(row["order_quantity"]) for row in rows]
        if amounts == [None] and (lines := details.get(number)):
            amounts = [quantity(line["order_quantity"]) for line in lines]
        ordered = (
            None if None in amounts else sum((item for item in amounts if item is not None), ZERO)
        )
        evidence = related.get(number, [])
        shipments = [shipment_view(row) for row in evidence if text_value(row["shipment_no"])]
        shipped, on_time = shipment_totals(shipments, promised, today)
        if (
            number not in shipment_keys
            or len(evidence) != len(shipments)
            or len({row.shipment_no for row in shipments}) != len(shipments)
        ):
            shipped, on_time = None, None
        unshipped = (
            max(ordered - shipped, ZERO) if ordered is not None and shipped is not None else None
        )
        labels: list[OrderLabel] = []
        if promised and ordered is not None:
            remaining = (promised - today).days
            if remaining < 0 and (
                (unshipped is not None and unshipped > ZERO)
                or (on_time is not None and on_time < ordered)
            ):
                labels.append("已确认延期")
            if 0 <= remaining <= days and unshipped is not None and unshipped > ZERO:
                labels.append("临期未发齐")
        if any(row.difference_quantity not in (None, ZERO) for row in shipments):
            labels.append("发收有差异")
        if any(row.signed_date is None or row.signed_quantity is None for row in shipments):
            labels.append("缺签收凭据")
        letters = {
            (
                letter,
                date_value(row["reference_delivery_date"]),
                is_effective(row["reference_letter_effective"]),
            )
            for row in rows
            if (letter := text_value(row["reference_letter_no"]))
        }
        orders.append(
            Order(
                sales_order_no=number,
                labels=labels,
                promised_date=promised,
                order_quantity=ordered,
                unshipped_quantity=unshipped,
                shipments=shipments,
                reference_letters=[
                    ReferenceLetter(
                        reference_no=letter,
                        proposed_date=proposed,
                        label="函件生效待核" if effective else "未生效参考函件",
                    )
                    for letter, proposed, effective in sorted(
                        letters, key=lambda entry: (entry[0], entry[1] or date.min, entry[2])
                    )
                ],
            )
        )
    return orders


def is_effective(value: object) -> bool:
    return text_value(value).casefold() in {"1", "true", "yes", "是", "已生效"}


def work_order_views(warehouse: AnalyticsWarehouse) -> list[WorkOrder]:
    # 企业全域汇总包含所有参与订单，即使只显示余量也能反推其他部门的分配量。
    if (
        warehouse.context.data_scope != DataScope.ALL
        or "merged" not in warehouse.draft.enabled_paths
    ):
        return []
    rows = group_by(
        warehouse.rows("work_orders", warehouse.object_fields("work_orders")), "work_order_no"
    )
    production_paths = {"merged", "make_to_order"}.intersection(warehouse.draft.enabled_paths)
    work_binding = next(iter(warehouse.bindings("work_orders")), None)
    bridge = next(iter(warehouse.bindings("production_allocations")), None)
    if work_binding is None or bridge is None:
        return []
    mode_mapped = "production_mode" in work_binding.fields
    default_mode = work_binding.declared_path or (
        next(iter(production_paths)) if len(production_paths) == 1 else None
    )
    modes = classifications({"merged", "make_to_order"}, warehouse.draft.path_values)
    unique = {
        number: entries[0]
        for number, entries in rows.items()
        if len(entries) == 1
        and (modes.get(text_value(entries[0]["production_mode"])) if mode_mapped else default_mode)
        == "merged"
    }
    assigned, allocatable = warehouse.related_rows(
        "production_allocations",
        "work_orders",
        "work_order_no",
        unique.keys(),
        {"allocated_quantity", "sales_order_no"},
        other_relation=("sales_order_no", "sales_orders"),
    )
    allocations = group_by(assigned, "work_order_no")
    order_fields = ("sales_order_no", "product_code")
    joined_orders = warehouse.rows("sales_orders", (*order_fields, "contract_no"))
    active_contracts = warehouse.enabled_order_contracts(
        {text_value(row["contract_no"]) for row in joined_orders}
    )
    sales_headers = [
        row for row in joined_orders if text_value(row["contract_no"]) in active_contracts
    ]
    sales_keys = {text_value(row["sales_order_no"]) for row in sales_headers}
    sale_details = warehouse.detail_rows("sales_orders", "sales_order_no", sales_keys, order_fields)
    sales = group_by(
        sales_headers + sale_details,
        "sales_order_no",
    )
    allocation_counts = Counter(
        text_value(row["allocation_no"]) for row in assigned if text_value(row["allocation_no"])
    )
    result = []
    for number, work in sorted(unique.items()):
        completed = quantity(work["completed_quantity"])
        product = text_value(work["product_code"])
        if completed is None or number not in allocatable or not product:
            continue
        found = []
        for row in allocations.get(number, []):
            order_no = text_value(row["sales_order_no"])
            allocation_no = text_value(row["allocation_no"])
            amount = quantity(row["allocated_quantity"])
            if (
                ("allocation_no" in bridge.fields and allocation_counts[allocation_no] != 1)
                or product
                not in {text_value(order["product_code"]) for order in sales.get(order_no, [])}
                or amount is None
            ):
                break
            found.append(AllocationView(sales_order_no=order_no, allocated_quantity=amount))
        else:
            allocated = sum((row.allocated_quantity for row in found), ZERO)
            if allocated <= completed:
                result.append(
                    WorkOrder(
                        work_order_no=number,
                        completed_quantity=completed,
                        unallocated_quantity=completed - allocated,
                        unallocated_label="分配待定" if allocated < completed else None,
                        allocations=found,
                    )
                )
    return result


def latest_revisions(
    db: Session, context: PermissionContext, record_keys: set[str]
) -> dict[str, SettlementRevision]:
    if not record_keys:
        return {}
    rows = db.scalars(
        select(SettlementRevision)
        .where(
            SettlementRevision.workspace_id == context.selected_workspace(),
            SettlementRevision.record_key.in_(record_keys),
        )
        .order_by(SettlementRevision.version)
    )
    return {row.record_key: row for row in rows}


def payments(
    warehouse: AnalyticsWarehouse, contracts: list[ContractRow], today: date
) -> dict[str, Decimal | None]:
    numbers = {text_value(row.values["contract_no"]) for row in contracts if row.unambiguous}
    rows, covered = warehouse.related_rows(
        "payments", "contracts", "contract_no", numbers, {"payment_no", "payment_amount"}
    )
    grouped = group_by(rows, "contract_no")
    require_payment_date = any(
        "payment_date" in binding.fields for binding in warehouse.bindings("payments")
    )
    result: dict[str, Decimal | None] = {}
    for number in covered:
        total = ZERO
        seen: set[str] = set()
        for row in grouped.get(number, []):
            payment_no = text_value(row["payment_no"])
            amount = quantity(row["payment_amount"])
            paid_on = date_value(row["payment_date"])
            if (
                not payment_no
                or payment_no in seen
                or amount is None
                or (require_payment_date and paid_on is None)
            ):
                result[number] = None
                break
            seen.add(payment_no)
            if paid_on is None or paid_on <= today:
                total += amount
        else:
            result[number] = total
    return result


def receivable_view(
    row: ContractRow,
    paid: Decimal | None,
    revision: SettlementRevision | None,
    today: date,
    days: int,
    writable: bool,
) -> Receivable | None:
    values = row.values
    due = (
        revision.due_date
        if revision and revision.due_date
        else date_value(values.get("payment_due_date"))
    )
    trigger = (
        revision.trigger_date
        if revision and revision.trigger_date
        else date_value(values.get("payment_trigger_date"))
    )
    node = (
        revision.payment_node
        if revision and revision.payment_node
        else text_value(values.get("payment_node"))
    )
    # 显式补录到期日和说明可以佐证账期，实际触发日仍须独立提供。
    manual_due = revision is not None and revision.due_date is not None
    contract_amount = quantity(values.get("contract_amount"))
    ledger_raw = text_value(values.get("receivable_amount"))
    ledger_amount = quantity(ledger_raw)
    confirmed = revision.confirmed_amount if revision else None
    amount = confirmed if confirmed is not None else contract_amount
    missing: list[MissingItem] = []
    if not row.unambiguous or (
        confirmed is None
        and ledger_raw
        and (ledger_amount is None or contract_amount != ledger_amount)
    ):
        missing.append("amount_conflict")
        amount = None
    if amount is None and "amount_conflict" not in missing:
        missing.append("receivable_amount")
    if paid is None:
        missing.append("payment_amount")
    balance = max(amount - paid, ZERO) if amount is not None and paid is not None else None
    if due is None or (not node and not manual_due) or (trigger is not None and due < trigger):
        missing.append("payment_term")
    if trigger is None or trigger > today:
        missing.append("trigger_date")
    status: ReceivableStatus | None = "资料不足·待补依据"
    if balance == ZERO and not missing:
        status = "已结清"
    elif not missing and due is not None:
        remaining = (due - today).days
        if remaining < 0:
            status = "已确认逾期"
        elif remaining <= days:
            status = "即将到期"
        elif revision is None:
            return None
        else:
            status = None
    prepayment = quantity(values.get("prepayment_amount"))
    prepayment_status: Literal["已结清"] | None = (
        "已结清"
        if prepayment is not None and prepayment > ZERO and paid is not None and paid >= prepayment
        else None
    )
    return Receivable(
        id=row.id,
        contract_no=text_value(values["contract_no"]),
        status=status,
        due_date=due,
        trigger_date=trigger,
        payment_node=node or None,
        missing_items=missing,
        paid_amount=paid,
        outstanding_amount=balance,
        prepayment_status=prepayment_status,
        can_supplement=(
            writable and row.unambiguous and (status == "资料不足·待补依据" or revision is not None)
        ),
        source=(
            SupplementSource(
                user_id=revision.user_id, username=revision.username, created_at=revision.created_at
            )
            if revision
            else None
        ),
    )


def build_overview(
    db: Session,
    context: PermissionContext,
    warehouse: AnalyticsWarehouse,
    *,
    today: date,
    writable: bool,
) -> Overview:
    workspace = context.selected_workspace()
    days = warning_days(db, context)
    ruling = effective_ruling(db, workspace, warehouse.mapping.id, today)
    with localcontext(prec=90):
        contracts = warehouse.contracts(db)
        revisions = latest_revisions(db, context, {row.settlement_key for row in contracts})
        paid = payments(warehouse, contracts, today)
        receivables = [
            entry
            for row in contracts
            if (
                entry := receivable_view(
                    row,
                    paid.get(text_value(row.values["contract_no"])),
                    revisions.get(row.settlement_key),
                    today,
                    days,
                    writable,
                )
            )
            is not None
        ]
        return Overview(
            priority=preference(db, context),
            warning_days=days,
            mapping_version_id=warehouse.mapping.id,
            ruling_version_id=ruling.id if ruling else None,
            delivered_quantity_method=ruling.method if ruling else None,
            metric_dictionary=[
                MetricDefinition(code=code, definition=definition, ruling_version_id=ruling.id)
                for code, definition in OTC_METRICS.items()
            ]
            if ruling
            else [],
            orders=order_views(warehouse, today, days),
            work_orders=work_order_views(warehouse),
            receivables=[entry for entry in receivables if entry.status is not None],
            monitored_receivables=[entry for entry in receivables if entry.status is None],
        )
