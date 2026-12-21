from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal, localcontext
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import RawFilter
from app.modules.analytics.models import OverviewPreference, OverviewSettings, SettlementRevision
from app.modules.analytics.schemas import (
    AllocationView,
    MetricDefinition,
    MissingItem,
    Order,
    OrderLabel,
    OrderReviewSource,
    Overview,
    Priority,
    Receivable,
    ReceivableStatus,
    ReferenceLetter,
    RiskKpis,
    Shipment,
    SupplementSource,
    WorkOrder,
)
from app.modules.analytics.warehouse import (
    AnalyticsWarehouse,
    ContractRow,
)
from app.modules.ingestion.data_gap_service import RECEIPT, supplement_targets
from app.modules.ingestion.quality_values import (
    BUSINESS_TZ,
    business_event_date,
    date_value,
    text_value,
)
from app.modules.ontology.mapping_allocations import classifications, quantity
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.system.models import DataScope, utc_now

ZERO = Decimal(0)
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

RECEIVABLE_METRIC_STATUSES: dict[str, ReceivableStatus] = {
    "overdue_receivables": "已确认逾期",
    "upcoming_receivables": "即将到期",
    "insufficient_receivables": "资料不足·待补依据",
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


def shipment_view(
    number: str,
    shipped_on: date,
    shipped: Decimal | None,
    today: date,
    receipt_rows: Sequence[dict[str, object]],
) -> Shipment:
    receipts = {
        (signed_on, signed)
        for row in receipt_rows
        if (signed_on := business_event_date(row["customer_signed_at"])) is not None
        and shipped_on <= signed_on <= today
        and (signed := quantity(row["signed_quantity"])) is not None
    }
    signed_on, signed = next(iter(receipts)) if len(receipts) == 1 else (None, None)
    difference = shipped - signed if shipped is not None and signed is not None else None
    return Shipment(
        shipment_no=number,
        shipped_quantity=shipped,
        signed_quantity=signed,
        shipped_date=shipped_on,
        signed_date=signed_on,
        difference_quantity=difference,
    )


def group_by(rows: Sequence[dict[str, object]], key: str) -> dict[str, list[dict[str, object]]]:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for entry in rows:
        if value := text_value(entry[key]):
            grouped[value].append(entry)
    return grouped


def shipment_facts(
    rows: Sequence[dict[str, object]],
    receipt_details: dict[str, list[dict[str, object]]],
    incomplete_receipts: set[str],
    dispatch_counts: Counter[str],
    today: date,
    promised: date | None,
) -> tuple[list[Shipment], list[str], Decimal | None, Decimal | None]:
    shipments: list[Shipment] = []
    review = []
    shipped = on_time = ZERO
    complete = True
    candidates: defaultdict[str, list[tuple[date | None, Decimal | None, dict[str, object]]]] = (
        defaultdict(list)
    )
    for row in rows:
        shipped_on = business_event_date(row["shipped_date"])
        if shipped_on is not None and shipped_on > today:
            continue
        number = text_value(row["shipment_no"])
        if not number:
            complete = False
            continue
        candidates[number].append((shipped_on, quantity(row["shipped_quantity"]), row))
    for number, records in candidates.items():
        dispatch = {(shipped_on, amount) for shipped_on, amount, _ in records}
        if dispatch_counts[number] > len(records) or len(dispatch) != 1:
            complete = False
            review.append(number)
            continue
        (shipped_on, amount) = next(iter(dispatch))
        if shipped_on is None:
            complete = False
            continue
        receipts = (
            [record[2] for record in records] + receipt_details.get(number, [])
            if number not in incomplete_receipts
            else []
        )
        fact = shipment_view(number, shipped_on, amount, today, receipts)
        shipments.append(fact)
        if amount is None:
            complete = False
            continue
        shipped += amount
        if promised is not None and shipped_on <= promised:
            on_time += amount
    if not complete:
        return shipments, sorted(review), None, None
    return shipments, [], shipped, on_time


def reference_letters(rows: Sequence[dict[str, object]]) -> list[ReferenceLetter]:
    letters = {
        (
            letter,
            date_value(row["reference_delivery_date"]),
            is_effective(row["reference_letter_effective"]),
        )
        for row in rows
        if (letter := text_value(row["reference_letter_no"]))
    }
    return [
        ReferenceLetter(
            reference_no=letter,
            proposed_date=proposed,
            label="函件生效待核" if effective else "未生效参考函件",
        )
        for letter, proposed, effective in sorted(
            letters, key=lambda entry: (entry[0], entry[1] or date.min, entry[2])
        )
    ]


def supplemental_receipt_dates(
    db: Session, warehouse: AnalyticsWarehouse, shipment_numbers: set[str],
) -> dict[str, date]:
    """按已授权且唯一关联的发货单读取各自最近一次成功补录。"""
    raw = warehouse.warehouse.raw
    if raw is None or not shipment_numbers:
        return {}
    sources: dict[str, list[int]] = defaultdict(list)
    for batch, (kind, table) in supplement_targets(db, warehouse.context.selected_workspace()).items():
        if kind == RECEIPT:
            sources[table].append(batch)
    latest: dict[str, tuple[int, date]] = {}
    for table, batches in sources.items():
        for batch, number, value in raw.rows(
            table, ("ingest_batch_id", "shipment_no", "signed_date"), batches,
            relation=RawFilter("shipment_no", shipment_numbers),
        ):
            assert isinstance(batch, int)
            number = text_value(number)
            day = date_value(value)
            if day is not None and (number not in latest or batch >= latest[number][0]):
                latest[number] = batch, day
    return {number: day for number, (_, day) in latest.items()}


def apply_receipt_supplements(
    db: Session, warehouse: AnalyticsWarehouse, today: date,
    shipment_rows: Sequence[dict[str, object]], unique_dates: dict[str, date | None],
    receipt_details: dict[str, list[dict[str, object]]], incomplete_receipts: set[str],
) -> None:
    """只填入唯一发货单缺失的日期，保留原始凭据、数量及冲突。"""
    corrections = supplemental_receipt_dates(db, warehouse, set(unique_dates))
    for shipment in shipment_rows:
        number = text_value(shipment["shipment_no"])
        shipped_on = unique_dates.get(number)
        signed_on = corrections.get(number)
        if (
            shipped_on is None or signed_on is None or not shipped_on <= signed_on <= today
            or number in incomplete_receipts or text_value(shipment["customer_signed_at"])
            or quantity(shipment["signed_quantity"]) is None
            or business_event_date(shipment["shipped_date"]) != shipped_on
        ):
            continue
        if any(
            (original_day := business_event_date(detail["customer_signed_at"])) is not None
            and shipped_on <= original_day <= today
            and quantity(detail["signed_quantity"]) is not None
            for detail in receipt_details.get(number, ())
        ):
            continue
        shipment["customer_signed_at"] = signed_on
        shipment["receipt_date_supplemented"] = True


def order_views(
    warehouse: AnalyticsWarehouse, today: date, days: int, *, db: Session,
) -> list[Order]:
    def current_activity(_number: str, value: object) -> bool:
        event_date = business_event_date(value)
        return event_date is None or event_date <= today

    orders_in_scope = warehouse.rows(
        "sales_orders", warehouse.object_fields("sales_orders"), include_source=True
    )
    active_contracts = warehouse.enabled_order_contracts(
        {text_value(row["contract_no"]) for row in orders_in_scope}
    )
    source = group_by(
        [row for row in orders_in_scope if text_value(row["contract_no"]) in active_contracts],
        "sales_order_no",
    )
    keys = warehouse.related_keys("sales_orders", "sales_order_no", set(source))
    quantities, _ = warehouse.detail_rows(
        "sales_orders", "sales_order_no", keys, ("sales_order_no", "order_quantity")
    )
    details = group_by(quantities, "sales_order_no")
    shipment_rows, shipment_keys = warehouse.related_rows(
        "shipments",
        "sales_orders",
        "sales_order_no",
        keys,
        {"shipment_no", "shipped_quantity"},
        activity=("shipped_date", current_activity),
    )
    receipt_fields = ("shipment_no", "customer_signed_at", "signed_quantity")
    shipment_numbers = {
        number for row in shipment_rows if (number := text_value(row["shipment_no"]))
    }
    available_dates = [
        (text_value(link["shipment_no"]), shipped_on)
        for link in warehouse.shipment_dates(shipment_numbers)
        if (shipped_on := business_event_date(link["shipped_date"])) is None or shipped_on <= today
    ]
    dispatch_counts = Counter(number for number, _ in available_dates)
    unique_dates = {
        number: shipped_on for number, shipped_on in available_dates if dispatch_counts[number] == 1
    }

    def current_receipt(number: str, value: object) -> bool:
        signed_on = business_event_date(value)
        shipped_on = unique_dates[number]
        return signed_on is None or ((shipped_on or date.min) <= signed_on <= today)

    receipts, incomplete_receipts = warehouse.detail_rows(
        "shipments",
        "shipment_no",
        set(unique_dates),
        receipt_fields,
        activity=("customer_signed_at", current_receipt),
    )
    receipt_details = group_by(receipts, "shipment_no")
    apply_receipt_supplements(
        db, warehouse, today, shipment_rows, unique_dates, receipt_details, incomplete_receipts,
    )
    related = group_by(shipment_rows, "sales_order_no")
    orders = []
    for number, rows in sorted(source.items()):
        letters = reference_letters(rows)
        if number not in keys or len(rows) != 1:
            # 同号范围未能唯一定位主记录，只展示按当前组织权限裁剪的订单原件。
            review_sources = [
                OrderReviewSource(
                    batch_id=int(text_value(row["ingest_batch_id"])),
                    raw_doc_no=text_value(row["raw_doc_no"]),
                    promised_date=date_value(row["promised_date"]),
                    order_quantity=quantity(row["order_quantity"]),
                )
                for row in rows
            ]
            orders.append(
                Order(
                    sales_order_no=number,
                    labels=[],
                    promised_date=None,
                    order_quantity=None,
                    unshipped_quantity=None,
                    shipments=[],
                    reference_letters=letters,
                    review_sources=sorted(
                        review_sources, key=lambda row: (row.batch_id, row.raw_doc_no)
                    ),
                )
            )
            continue

        promised = date_value(rows[0]["promised_date"])
        ordered = quantity(rows[0]["order_quantity"])
        if ordered is None and (lines := details.get(number)):
            amounts = [quantity(line["order_quantity"]) for line in lines]
            if None not in amounts:
                ordered = sum((item for item in amounts if item is not None), ZERO)
        shipments, review_shipments, shipped, on_time = shipment_facts(
            related.get(number, []),
            receipt_details,
            incomplete_receipts,
            dispatch_counts,
            today,
            promised,
        )
        if number not in shipment_keys:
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
        orders.append(
            Order(
                sales_order_no=number,
                labels=labels,
                promised_date=promised,
                order_quantity=ordered,
                unshipped_quantity=unshipped,
                shipments=shipments,
                reference_letters=letters,
                review_shipment_nos=review_shipments,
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
    unique_sales = warehouse.related_keys("sales_orders", "sales_order_no", sales_keys)
    ambiguous_sales = sales_keys - unique_sales
    sale_details, _ = warehouse.detail_rows(
        "sales_orders", "sales_order_no", unique_sales, order_fields
    )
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
        review_orders: set[str] = set()
        for row in allocations.get(number, []):
            order_no = text_value(row["sales_order_no"])
            if order_no in ambiguous_sales:
                # 同号订单无法确认这笔分配归属，数量随未确认部分继续待定。
                review_orders.add(order_no)
                continue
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
                        review_order_nos=sorted(review_orders),
                    )
                )
    return result


def latest_revisions(
    db: Session, context: PermissionContext, record_keys: set[str], day: date
) -> dict[str, SettlementRevision]:
    if not record_keys:
        return {}
    cutoff = datetime.combine(day, time.max, BUSINESS_TZ).astimezone(UTC)
    rows = db.scalars(
        select(SettlementRevision)
        .where(
            SettlementRevision.workspace_id == context.selected_workspace(),
            SettlementRevision.record_key.in_(record_keys),
            SettlementRevision.created_at <= cutoff,
        )
        .order_by(SettlementRevision.version)
    )
    return {row.record_key: row for row in rows}


def payments(
    warehouse: AnalyticsWarehouse, contracts: list[ContractRow], today: date
) -> tuple[dict[str, Decimal | None], set[str]]:
    def in_payment_window(paid_on: date | None) -> bool:
        return paid_on is None or paid_on <= today

    numbers = {
        text_value(row.values["contract_no"])
        for row in contracts
        if row.unambiguous and row.signed_on is not None
    }
    if not numbers:
        return {}, set()
    rows, covered = warehouse.related_rows(
        "payments",
        "contracts",
        "contract_no",
        numbers,
        {"payment_no", "payment_amount"},
        activity=(
            "payment_date",
            lambda _number, value: in_payment_window(business_event_date(value)),
        ),
    )
    grouped = group_by(
        [row for row in rows if in_payment_window(business_event_date(row["payment_date"]))],
        "contract_no",
    )
    # 未来合同可能已有预付款。同号的现行流水暂不归单，避免跨部门归集。
    with_payments = numbers.intersection(grouped)
    ambiguous = (
        with_payments
        - warehouse.related_keys(
            "contracts", "contract_no", with_payments, include_future_contracts=True
        )
        if with_payments
        else set()
    )
    result: dict[str, Decimal | None] = {}
    for number in covered:
        if number in ambiguous:
            result[number] = None
            continue
        total = ZERO
        seen: set[str] = set()
        for row in grouped.get(number, []):
            paid_on = business_event_date(row["payment_date"])
            payment_no = text_value(row["payment_no"])
            amount = quantity(row["payment_amount"])
            if paid_on is None or not payment_no or payment_no in seen or amount is None:
                result[number] = None
                break
            seen.add(payment_no)
            total += amount
        else:
            result[number] = total
    return result, ambiguous


def receivable_view(
    row: ContractRow,
    paid: Decimal | None,
    revision: SettlementRevision | None,
    today: date,
    days: int,
    writable: bool,
) -> Receivable | None:
    values = row.values
    source = (
        SupplementSource(
            user_id=revision.user_id, username=revision.username, created_at=revision.created_at
        )
        if revision
        else None
    )
    if row.signed_on is None:
        return Receivable(
            id=row.id,
            contract_no=text_value(values["contract_no"]),
            status="资料不足·待补依据",
            due_date=None,
            trigger_date=None,
            payment_node=None,
            missing_items=["contract_signed_date"],
            paid_amount=None,
            outstanding_amount=None,
            prepayment_status=None,
            can_supplement=False,
            source=source,
        )
    due = (
        revision.due_date
        if revision and revision.due_date
        else business_event_date(values.get("payment_due_date"))
    )
    trigger = (
        revision.trigger_date
        if revision and revision.trigger_date
        else business_event_date(values.get("payment_trigger_date"))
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
    # 到账流水待核不能用结算依据补录解决。
    missing_basis = any(item != "payment_amount" for item in missing)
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
        can_supplement=writable and row.unambiguous and (missing_basis or revision is not None),
        source=source,
    )


def receivable_totals(rows: Sequence[Receivable]) -> dict[str, Decimal | None]:
    amounts: dict[ReceivableStatus, list[Decimal | None]] = defaultdict(list)
    for row in rows:
        if row.status is not None:
            amounts[row.status].append(row.outstanding_amount)
    totals = {}
    with localcontext(prec=90):
        for code, status in RECEIVABLE_METRIC_STATUSES.items():
            values = amounts[status]
            known = [value for value in values if value is not None]
            totals[code] = None if values and not known else sum(known, ZERO)
    return totals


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
    receivables_warehouse = AnalyticsWarehouse(
        warehouse.warehouse, context, warehouse.mapping, day=today
    )
    with localcontext(prec=90):
        contracts = receivables_warehouse.contracts(db)
        revisions = latest_revisions(db, context, {row.settlement_key for row in contracts}, today)
        paid, _ = payments(receivables_warehouse, contracts, today)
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
        orders = order_views(warehouse, today, days, db=db)
        work_orders = work_order_views(warehouse)
        totals = receivable_totals(receivables)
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
            orders=orders,
            work_orders=work_orders,
            kpis=RiskKpis(
                confirmed_delayed_order_count=sum("已确认延期" in row.labels for row in orders),
                confirmed_overdue_amount=totals["overdue_receivables"],
                insufficient_evidence_amount=totals["insufficient_receivables"],
                unallocated_production_quantity=sum(
                    (row.unallocated_quantity for row in work_orders), ZERO
                ),
            ),
            receivables=[entry for entry in receivables if entry.status is not None],
            monitored_receivables=[entry for entry in receivables if entry.status is None],
        )
