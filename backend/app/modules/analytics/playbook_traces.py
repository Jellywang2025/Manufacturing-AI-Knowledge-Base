from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.analytics.overview_service import business_event_date
from app.modules.analytics.schemas import Order, WorkOrder
from app.modules.analytics.warehouse import ActivityWindow, AnalyticsWarehouse, ContractRow
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_router import identified_contracts
from app.modules.ontology.mapping_allocations import quantity
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_schemas import Binding
from app.modules.ontology.mapping_sources import Warehouse


class RawEvidence(BaseModel):
    kind: Literal["raw"] = "raw"
    raw_doc_no: str
    business_no: str
    batch_id: int
    source_system: str
    label: str
    object_code: str | None = Field(default=None, exclude=True)
    contract_record_id: str | None = Field(default=None, exclude=True)
    parent_order_no: str | None = Field(default=None, exclude=True)
    fact_row_index: int | None = None
    observed_date: date | None = None
    observed_quantity: Decimal | None = None
    observed_amount: Decimal | None = None
    observed_repetitions: int = 1
    review_reason: str | None = None


class BusinessDateWarehouse(AnalyticsWarehouse):
    def __init__(
        self, warehouse: Warehouse, context: PermissionContext, mapping: MappingVersion, day: date
    ) -> None:
        super().__init__(warehouse, context, mapping)
        self.day = day

    def scan(
        self,
        binding: Binding,
        columns: Sequence[str],
        *,
        relation: tuple[str, Collection[str]] | None = None,
        within_scope: bool = True,
        identity: bool = False,
        fingerprint: bool = False,
        visible_batches: set[int] | None = None,
    ) -> Iterator[tuple[object, ...]]:
        # 正式合同标识仍使用完整的历史投影。日期只约束分析中的业务行与关联覆盖。
        dated = not identity and binding.object == "contracts" and self.usable(binding, {"signed_date"})
        if dated:
            columns = (*columns, binding.fields["signed_date"])
        rows = super().scan(
            binding, columns, relation=relation, within_scope=within_scope, identity=identity,
            fingerprint=fingerprint, visible_batches=visible_batches,
        )
        if not dated:
            yield from rows
            return
        for row in rows:
            if (signed := business_event_date(row[-1])) is None or signed <= self.day:
                yield row[:-1]


class ReceivablesWarehouse(BusinessDateWarehouse):
    """保留业务日内回款核对采用的实际流水。"""

    def __init__(
        self, warehouse: Warehouse, context: PermissionContext, mapping: MappingVersion, day: date
    ) -> None:
        super().__init__(warehouse, context, mapping, day)
        self.payment_rows: list[dict[str, object]] = []
        self.batch_systems = {
            batch_id: batch.source_system
            for table in warehouse.tables.values()
            for batch_id, batch in table.batches.items()
        }

    def contracts(self, db: Session, number: str | None = None) -> list[ContractRow]:
        rows = super().contracts(db, number)
        counts = defaultdict(int)
        for row in rows:
            counts[text_value(row.values["contract_no"])] += 1
        verified = self.related_keys("contracts", "contract_no", set(counts)) if counts else set()
        return [
            replace(row, unambiguous=contract_no in verified and counts[contract_no] == 1)
            for row in rows
            for contract_no in [text_value(row.values["contract_no"])]
        ]

    def rows(
        self,
        object_code: str,
        fields: Sequence[str],
        *,
        selectors: Sequence[tuple[Binding, tuple[str, Collection[str]] | None]] | None = None,
        include_source: bool = False,
        respect_related_ownership: bool = False,
    ) -> list[dict[str, object]]:
        capture = object_code == "payments" and respect_related_ownership
        rows = super().rows(
            object_code, fields, selectors=selectors, include_source=include_source or capture,
            respect_related_ownership=respect_related_ownership,
        )
        if capture:
            self.payment_rows.extend(rows)
        return rows

    def contract_sources(self, db: Session, contracts: list[ContractRow]) -> list[RawEvidence]:
        by_number: dict[str, set[str]] = defaultdict(set)
        for row in contracts:
            by_number[text_value(row.values["contract_no"])].add(row.id)
        return [
            RawEvidence(
                raw_doc_no=source.source_no, business_no=number, batch_id=source.batch,
                source_system=self.batch_systems[source.batch], label="合同台账",
                object_code="contracts", contract_record_id=record_id,
            )
            for number, record_ids in by_number.items()
            for source, record_id in identified_contracts(
                db, self.warehouse, self.mapping, self.draft, number, read_rows=self.identity_rows
            )
            if record_id in record_ids and source.source_no
        ]

    def payment_sources(
        self, contracts: list[ContractRow], totals: dict[str, Decimal | None]
    ) -> list[RawEvidence]:
        records = {text_value(row.values["contract_no"]): row.id for row in contracts if row.unambiguous}
        result: dict[tuple[str, int, str, str, str, str], RawEvidence] = {}
        for row in self.payment_rows:
            number = text_value(row["contract_no"])
            date_paid = business_event_date(row["payment_date"])
            raw_number = text_value(row["raw_doc_no"])
            if number not in records or not raw_number or (date_paid and date_paid > self.day):
                continue
            batch = int(text_value(row["ingest_batch_id"]))
            payment_number = text_value(row["payment_no"]) or raw_number
            amount = quantity(row["payment_amount"])
            key = (records[number], batch, raw_number, payment_number, str(date_paid), str(amount))
            if key in result:
                result[key].observed_repetitions += 1
                continue
            result[key] = RawEvidence(
                raw_doc_no=raw_number, business_no=payment_number,
                batch_id=batch, source_system=self.batch_systems[batch],
                label="回款原单" if totals.get(number) is not None else "回款待核原单",
                object_code="payments", contract_record_id=records[number], observed_date=date_paid,
                observed_amount=amount,
            )
        return list(result.values())


class FulfillmentWarehouse(BusinessDateWarehouse):
    """保留既有履约计算读取的来源，并由最终采用的事实筛选证据。"""

    def __init__(
        self, warehouse: Warehouse, context: PermissionContext, mapping: MappingVersion, day: date
    ) -> None:
        super().__init__(warehouse, context, mapping, day)
        self.headers: dict[str, object] = {}
        self.work_products: dict[str, str] = {}
        self.details: dict[str, list[dict[str, object]]] = defaultdict(list)
        self.shipment_headers: list[dict[str, object]] = []
        self.shipment_date_rows: list[dict[str, object]] = []
        self.incomplete_receipt_numbers: set[str] = set()
        self.partial_receipts: list[dict[str, object]] = []
        self.batches = {
            key: batch.source_system
            for table in warehouse.tables.values()
            for key, batch in table.batches.items()
        }

    def rows(
        self,
        object_code: str,
        fields: Sequence[str],
        *,
        selectors: Sequence[tuple[Binding, tuple[str, Collection[str]] | None]] | None = None,
        include_source: bool = False,
        respect_related_ownership: bool = False,
    ) -> list[dict[str, object]]:
        fields_key = tuple(fields)
        sources = (
            (object_code == "sales_orders" and fields_key == ("sales_order_no", "order_quantity"))
            or (
                object_code == "shipments"
                and fields_key == ("shipment_no", "customer_signed_at", "signed_quantity")
            )
            or object_code == "production_allocations"
        )
        product_details = (
            object_code == "sales_orders"
            and selectors is not None
            and fields_key == ("sales_order_no", "product_code")
        )
        shipment_headers = (
            object_code == "shipments"
            and respect_related_ownership
            and "sales_order_no" in fields_key
            and "shipped_date" in fields_key
        )
        rows = super().rows(
            object_code,
            fields,
            selectors=selectors,
            include_source=include_source or sources or product_details or shipment_headers,
            respect_related_ownership=respect_related_ownership,
        )
        if shipment_headers and not self.shipment_headers:
            self.shipment_headers = rows
        elif sources:
            self.details[object_code].extend(rows)
        elif product_details:
            self.details["allocation_products"].extend(rows)
        elif object_code == "sales_orders" and include_source:
            self.headers.update(
                (text_value(row["sales_order_no"]), row["order_quantity"]) for row in rows
            )
        elif object_code == "work_orders" and "product_code" in fields:
            self.work_products.update(
                (text_value(row["work_order_no"]), text_value(row["product_code"])) for row in rows
            )
        return rows

    def shipment_dates(self, numbers: set[str]) -> list[dict[str, object]]:
        self.shipment_date_rows = super().shipment_dates(numbers)
        return self.shipment_date_rows

    def detail_rows(
        self,
        object_code: str,
        key: str,
        keys: set[str],
        fields: Sequence[str],
        *,
        activity: ActivityWindow | None = None,
    ) -> tuple[list[dict[str, object]], set[str]]:
        rows, incomplete = super().detail_rows(object_code, key, keys, fields, activity=activity)
        receipt = object_code == "shipments" and key == "shipment_no" and "signed_quantity" in fields
        order_quantity = (
            object_code == "sales_orders" and key == "sales_order_no" and "order_quantity" in fields
        )
        if not incomplete or not (receipt or order_quantity):
            return rows, incomplete
        # 只补读现有归属过滤准许的明细，履约引擎仍接收原来的完整性判定。
        needed = set(fields) | {key}
        selectors = [
            (binding, (binding.fields[key], incomplete))
            for binding in self.draft.bindings
            if binding.object == object_code and binding.kind == "detail"
            and self.usable(binding, needed) and self.joins(binding, key, object_code)
        ]
        available = super().rows(
            object_code, fields, selectors=selectors, include_source=True,
            respect_related_ownership=True,
        )
        if receipt:
            self.incomplete_receipt_numbers.update(incomplete)
            self.partial_receipts.extend(available)
        else:
            self.details["sales_orders"].extend(available)
        return rows, incomplete

    def source(
        self, row: dict[str, object], label: str, number: str, object_code: str
    ) -> RawEvidence | None:
        raw_no = text_value(row["raw_doc_no"])
        if not raw_no:
            return None
        batch = int(text_value(row["ingest_batch_id"]))
        return RawEvidence(
            raw_doc_no=raw_no,
            label=label,
            object_code=object_code,
            business_no=number,
            batch_id=batch,
            source_system=self.batches[batch],
        )

    def contribution_sources(
        self, orders: list[Order], work: list[WorkOrder], day: date
    ) -> list[RawEvidence]:
        order_details = {
            order.sales_order_no: order.order_quantity is None
            for order in orders
            if not order.review_sources and quantity(self.headers.get(order.sales_order_no)) is None
        }
        receipts = {
            (shipment.shipment_no, shipment.signed_date, shipment.signed_quantity)
            for order in orders
            for shipment in order.shipments
            if shipment.signed_date is not None
        }
        dispatch = {
            shipment.shipment_no: (order.sales_order_no, shipment.shipped_date)
            for order in orders
            for shipment in order.shipments
        }
        review_dispatch = {
            (order.sales_order_no, shipment_no)
            for order in orders for shipment_no in order.review_shipment_nos
        }
        unresolved_orders = {order.sales_order_no for order in orders if order.unshipped_quantity is None}
        current_dates: dict[str, list[date | None]] = defaultdict(list)
        for row in self.shipment_date_rows:
            if (shipped := business_event_date(row["shipped_date"])) is None or shipped <= day:
                current_dates[text_value(row["shipment_no"])].append(shipped)
        header_counts = Counter(
            text_value(row["shipment_no"])
            for row in self.shipment_headers
            if (shipped := business_event_date(row["shipped_date"])) is None or shipped <= day
        )
        # 仅凭已读取的关联和履约引擎所用的唯一性投影保留待核签收来源。
        for row in self.shipment_headers:
            number = text_value(row["shipment_no"])
            order_no = text_value(row["sales_order_no"])
            if (
                number not in dispatch and current_dates.get(number) == [None] and header_counts[number] == 1
                and order_no in unresolved_orders and business_event_date(row["shipped_date"]) is None
            ):
                dispatch[number] = (order_no, None)
        candidates: dict[str, list[tuple[date, Decimal, dict[str, object]]]] = defaultdict(list)
        pending_receipts: list[tuple[str, str, date | None, Decimal | None, str, dict[str, object]]] = []
        # 与履约引擎采用同一批已授权主单和独立明细，两类凭据可以互相冲突。
        for row in (*self.shipment_headers, *self.details["shipments"], *self.partial_receipts):
            number = text_value(row["shipment_no"])
            if number not in dispatch:
                continue
            order_no, shipped = dispatch[number]
            if "sales_order_no" in row and (
                text_value(row["sales_order_no"]) != order_no
                or business_event_date(row["shipped_date"]) != shipped
            ):
                continue
            signed = business_event_date(row["customer_signed_at"])
            amount = quantity(row["signed_quantity"])
            if signed is not None and signed > day:
                continue
            incomplete = number in self.incomplete_receipt_numbers
            if (
                not incomplete and shipped is not None and signed is not None
                and amount is not None and shipped <= signed
            ):
                candidates[number].append((signed, amount, row))
            elif "sales_order_no" not in row or any(
                text_value(row[key]) for key in ("customer_signed_at", "signed_quantity")
            ):
                if shipped is None:
                    reason = "出库日期待核，无法核对发收先后。"
                elif incomplete:
                    reason = "当前可查签收依据不完整，签收量待核。"
                elif signed is None:
                    reason = "原单签收日期缺失或无法解析。"
                elif signed < shipped:
                    reason = "原单签收日期早于出库日期。"
                else:
                    reason = "原单签收数量缺失或无法解析。"
                pending_receipts.append((number, order_no, signed, amount, reason, row))
        allocations = {
            (item.work_order_no, allocation.sales_order_no, allocation.allocated_quantity)
            for item in work
            for allocation in item.allocations
        }
        allocated_products = {
            (order_no, self.work_products[work_no]) for work_no, order_no, _ in allocations
        }
        chosen = [
            (row, "订单数量待核明细" if order_details[number] else "订单数量明细", number, "sales_orders")
            for row in self.details["sales_orders"]
            if (number := text_value(row["sales_order_no"])) in order_details
        ]
        chosen.extend(
            (row, "签收明细", text_value(row["shipment_no"]), "shipments")
            for row in self.details["shipments"]
            if (
                text_value(row["shipment_no"]),
                business_event_date(row["customer_signed_at"]),
                quantity(row["signed_quantity"]),
            )
            in receipts
        )
        chosen.extend(
            (row, "合产分配", text_value(row["work_order_no"]), "work_orders")
            for row in self.details["production_allocations"]
            if (
                text_value(row["work_order_no"]),
                text_value(row["sales_order_no"]),
                quantity(row["allocated_quantity"]),
            )
            in allocations
        )
        chosen.extend(
            (row, "合产对应订单明细", text_value(row["sales_order_no"]), "sales_orders")
            for row in self.details["allocation_products"]
            if (text_value(row["sales_order_no"]), text_value(row["product_code"]))
            in allocated_products
        )
        evidence: dict[tuple[int, str, str, str, str, str, str], RawEvidence] = {}
        for order in orders:
            for original in order.review_sources:
                if not original.raw_doc_no:
                    continue
                item = RawEvidence(
                    raw_doc_no=original.raw_doc_no, business_no=order.sales_order_no,
                    batch_id=original.batch_id, source_system=self.batches[original.batch_id],
                    label="订单待核原单", object_code="sales_orders",
                    observed_date=original.promised_date, observed_quantity=original.order_quantity,
                    review_reason="同号订单的主记录或归属待核。",
                )
                key = (
                    item.batch_id, item.raw_doc_no, item.business_no, item.label,
                    str(item.observed_date), str(item.observed_quantity), "",
                )
                if key in evidence:
                    evidence[key].observed_repetitions += 1
                else:
                    evidence[key] = item
        for row, label, number, object_code in chosen:
            item = self.source(row, label, number, object_code)
            if item is None:
                continue
            if label in {"订单数量明细", "订单数量待核明细"}:
                item.observed_quantity = quantity(row["order_quantity"])
                if item.observed_quantity is None:
                    item.review_reason = "原单数量缺失或无法解析。"
            elif label == "签收明细":
                item.observed_date = business_event_date(row["customer_signed_at"])
                item.observed_quantity = quantity(row["signed_quantity"])
                item.parent_order_no = dispatch[number][0]
            elif label == "合产分配":
                item.observed_quantity = quantity(row["allocated_quantity"])
            linked_order = text_value(row.get("sales_order_no"))
            key = (
                item.batch_id, item.raw_doc_no, item.business_no, label,
                str(item.observed_date), str(item.observed_quantity), item.parent_order_no or linked_order,
            )
            if key in evidence and (
                item.observed_quantity is not None or item.review_reason is not None
            ):
                evidence[key].observed_repetitions += 1
            else:
                evidence[key] = item
        for number, order_no, signed, amount, reason, row in pending_receipts:
            label = "签收待核原单" if "sales_order_no" in row else "签收待核明细"
            if (item := self.source(row, label, number, "shipments")) is not None:
                item.observed_date = signed
                item.observed_quantity = amount
                item.parent_order_no = order_no
                item.review_reason = reason
                key = (item.batch_id, item.raw_doc_no, number, label, str(signed), str(amount), order_no)
                if key in evidence:
                    evidence[key].observed_repetitions += 1
                else:
                    evidence[key] = item
        for number, rows in candidates.items():
            if len({(signed, amount) for signed, amount, _ in rows}) > 1:
                label = "冲突待核签收单"
                for signed, amount, row in rows:
                    if (item := self.source(row, label, number, "shipments")) is not None:
                        item.observed_date = signed
                        item.observed_quantity = amount
                        evidence[
                            item.batch_id, item.raw_doc_no, item.business_no, label,
                            signed.isoformat(), str(amount), "",
                        ] = item
        for row in self.shipment_headers:
            number = text_value(row["shipment_no"])
            order_no = text_value(row["sales_order_no"])
            shipped = business_event_date(row["shipped_date"])
            amount = quantity(row["shipped_quantity"])
            incomplete = order_no in unresolved_orders and (shipped is None or not number or amount is None)
            if ((order_no, number) not in review_dispatch and not incomplete) or (shipped and shipped > day):
                continue
            number = number or text_value(row["raw_doc_no"])
            if (item := self.source(row, "出库待核原单", number, "shipments")) is not None:
                item.observed_date = shipped
                item.observed_quantity = amount
                item.parent_order_no = order_no
                key = (
                    item.batch_id, item.raw_doc_no, item.business_no, item.label,
                    str(item.observed_date), str(item.observed_quantity), order_no,
                )
                if key in evidence:
                    evidence[key].observed_repetitions += 1
                else:
                    evidence[key] = item
        return [evidence[key] for key in sorted(evidence)]
