"""用现有台账身份和生效映射核对单据及组织范围。"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import cache

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_list_queries import contract_rows, logical_contract_number
from app.modules.knowledge.contract_projection_service import (
    ContractRecord,
    contract_records,
    link_number,
)
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from otc_domain_pack.mapping_schemas import Draft


@dataclass(frozen=True)
class OrderFact:
    number: str
    contract_no: str
    planned_quantity: Decimal | None
    source_batch_id: int
    source_record_no: str


@dataclass(frozen=True)
class ContractFact:
    record: ContractRecord
    amount: Decimal | None

    def origin(self) -> dict[str, str | int]:
        return {
            "contract_id": self.record.id,
            "contract_no": self.record.contract_no,
            "source_batch_id": self.record.source_batch_id,
            "source_record_no": self.record.source_record_no,
        }


def decimal_value(value: object) -> Decimal | None:
    try:
        result = Decimal(text_value(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


class Facts:
    def __init__(self, db: Session, source: AnalyticsWarehouse):
        self.db = db
        self.source = source
        # 缓存仅限本次带权限的台账读取，避免一页多行重复核对同一合同。
        self.contract = cache(self._contract)
        self.order = cache(self._order)

    def _contract(self, identifier: str) -> ContractFact | None:
        number = link_number(identifier)
        if number is None:
            return None
        fact = next((
            item for item in self.source.contracts(self.db, number)
            if item.id == identifier and item.unambiguous
        ), None)
        if fact is None:
            return None
        record = next((
            record for record in contract_records(
                self.db, self.source.warehouse, self.source.mapping, number,
            ) if record.id == identifier
        ), None)
        if record is None:
            return None
        amount = decimal_value(fact.values.get("receivable_amount"))
        if amount is None:
            amount = decimal_value(fact.values.get("contract_amount"))
        return ContractFact(record, amount)

    def _order(self, number: str, contract_no: str) -> OrderFact | None:
        source = self.source
        if number not in source.related_keys("sales_orders", "sales_order_no", {number}):
            return None
        for binding in source.bindings("sales_orders"):
            fields = ("sales_order_no", "contract_no", "order_quantity")
            if not source.usable(binding, set(fields)):
                continue
            if not source.joins(binding, "contract_no", "contracts"):
                continue
            physical = tuple(binding.fields[field] for field in fields)
            for batch, raw_no, _, contract, quantity in source.scan(
                binding, ("ingest_batch_id", "raw_doc_no", *physical),
                relation=(physical[0], (number,)),
            ):
                if text_value(contract) == contract_no:
                    assert isinstance(batch, int)
                    return OrderFact(number, contract_no, decimal_value(quantity), batch, text_value(raw_no))
        return None

    def require_contract(self, identifier: str) -> ContractFact:
        result = self.contract(identifier)
        if result is None:
            raise HTTPException(404, "找不到可操作的合同单据")
        return result

    def delivery(self, identifier: str, number: str) -> tuple[ContractFact, OrderFact] | None:
        contract = self.contract(identifier)
        if contract is None:
            return None
        order = self.order(number, contract.record.contract_no)
        return (contract, order) if order is not None else None

    def require_delivery(self, identifier: str, number: str) -> tuple[ContractFact, OrderFact]:
        result = self.delivery(identifier, number)
        if result is None:
            raise HTTPException(404, "找不到当前范围内关联此合同的销售订单")
        return result

    def contract_choices(self, query: str | None, limit: int) -> Iterator[ContractFact]:
        catalog, draft, context = self.source.warehouse, self.source.draft, self.source.context
        rows = contract_rows(catalog, draft, number_search=query, settlement_scope=context)
        if rows is None:
            return
        numbers = self.db.scalars(select(rows.c.number).distinct().order_by(rows.c.number).limit(limit))
        for number in numbers:
            for item in self.source.contracts(self.db, logical_contract_number(number)):
                found = self.contract(item.id)
                if found is not None:
                    yield found

    def order_choices(self, contract_no: str, limit: int) -> Iterator[OrderFact]:
        source = self.source
        numbers = set()
        for binding in source.bindings("sales_orders"):
            if source.usable(binding, {"sales_order_no", "contract_no"}):
                number, contract = (binding.fields[field] for field in ("sales_order_no", "contract_no"))
                numbers.update(
                    text_value(value) for (value,) in source.scan(
                        binding, (number,), relation=(contract, (contract_no,)),
                    )
                )
        for number in sorted(numbers)[:limit]:
            if order := self.order(number, contract_no):
                yield order


@contextmanager
def open_facts(
    db: Session, context: PermissionContext, *, orders: bool = False,
) -> Iterator[Facts | None]:
    mapping = ontology_queries(db, context).active_mapping()
    if mapping is None:
        yield None
        return
    objects = {"contracts", "customers", "sales_orders"} if orders else {"contracts", "customers"}
    draft = Draft.model_validate(mapping.public_draft)
    tables = {binding.source.table_name for binding in draft.bindings if binding.object in objects}
    with read_landed_catalog(db, context, source_tables=tables) as catalog:
        yield Facts(db, AnalyticsWarehouse(catalog, context, mapping))
