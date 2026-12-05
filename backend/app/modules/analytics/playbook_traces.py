from collections import defaultdict
from collections.abc import Collection, Sequence
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.core.policy import PermissionContext
from app.modules.analytics.overview_service import business_event_date
from app.modules.analytics.schemas import Order, WorkOrder
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.ingestion.quality_values import text_value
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
    observed_date: date | None = None
    observed_quantity: Decimal | None = None


class FulfillmentWarehouse(AnalyticsWarehouse):
    """保留既有履约计算读取的来源，并由最终采用的事实筛选证据。"""

    def __init__(self, warehouse: Warehouse, context: PermissionContext, mapping: MappingVersion):
        super().__init__(warehouse, context, mapping)
        self.headers: dict[str, object] = {}
        self.work_products: dict[str, str] = {}
        self.details: dict[str, list[dict[str, object]]] = defaultdict(list)
        self.shipment_headers: list[dict[str, object]] = []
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
            order.sales_order_no
            for order in orders
            if order.order_quantity is not None
            and quantity(self.headers.get(order.sales_order_no)) is None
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
        candidates: dict[str, list[tuple[date, Decimal, dict[str, object]]]] = defaultdict(list)
        # 与履约引擎采用同一批已授权主单和独立明细，两类凭据可以互相冲突。
        for row in (*self.shipment_headers, *self.details["shipments"]):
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
            if shipped and signed and amount is not None and shipped <= signed <= day:
                candidates[number].append((signed, amount, row))
        allocations = {
            (item.work_order_no, allocation.sales_order_no, allocation.allocated_quantity)
            for item in work
            for allocation in item.allocations
        }
        allocated_products = {
            (order_no, self.work_products[work_no]) for work_no, order_no, _ in allocations
        }
        chosen = [
            (row, "订单数量明细", text_value(row["sales_order_no"]), "sales_orders")
            for row in self.details["sales_orders"]
            if text_value(row["sales_order_no"]) in order_details
            and quantity(row["order_quantity"]) is not None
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
        evidence: dict[tuple[int, str, str, str, str, str], RawEvidence] = {}
        for row, label, number, object_code in chosen:
            item = self.source(row, label, number, object_code)
            if item is not None:
                evidence[item.batch_id, item.raw_doc_no, item.business_no, label, "", ""] = item
        for number, rows in candidates.items():
            if len({(signed, amount) for signed, amount, _ in rows}) > 1:
                label = "冲突待核签收单"
                for signed, amount, row in rows:
                    if (item := self.source(row, label, number, "shipments")) is not None:
                        item.observed_date = signed
                        item.observed_quantity = amount
                        evidence[
                            item.batch_id, item.raw_doc_no, item.business_no, label,
                            signed.isoformat(), str(amount),
                        ] = item
        return [evidence[key] for key in sorted(evidence)]
