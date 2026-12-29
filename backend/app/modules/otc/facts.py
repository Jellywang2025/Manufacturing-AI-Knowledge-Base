"""用现有台账身份和生效映射核对单据及组织范围。"""

from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import batched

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
from otc_domain_pack.mapping_schemas import Binding, Draft

ORDER_FIELDS = ("sales_order_no", "contract_no", "order_quantity")


@dataclass(frozen=True)
class OrderFact:
    number: str
    contract_no: str
    planned_quantity: Decimal | None
    source_batch_id: int
    source_record_no: str
    source_position: int

    @property
    def source_identity(self) -> tuple[int, int]:
        return self.source_batch_id, self.source_position


@dataclass(frozen=True)
class ContractFact:
    record: ContractRecord
    amount: Decimal | None
    source_table: str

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
        self._contracts: dict[str, ContractFact | None] = {}
        self._orders: dict[tuple[str, ContractFact], OrderFact | None] = {}

    def clear(self) -> None:
        self._contracts.clear()
        self._orders.clear()

    def contract(self, identifier: str) -> ContractFact | None:
        if identifier not in self._contracts:
            self._contracts[identifier] = self._contract(identifier)
        return self._contracts[identifier]

    def order(self, number: str, contract: ContractFact) -> OrderFact | None:
        key = (number, contract)
        if key not in self._orders:
            self._orders[key] = self._order(number, contract)
        return self._orders[key]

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
                self.db, self.source.warehouse, self.source.mapping, number, draft=self.source.draft,
            ) if record.id == identifier
        ), None)
        if record is None:
            return None
        amount = decimal_value(fact.values.get("receivable_amount"))
        if amount is None:
            amount = decimal_value(fact.values.get("contract_amount"))
        catalog = self.source.warehouse
        source_table = next((
            table_name for table_name, table in catalog.tables.items()
            if record.source_batch_id in table.batches
        ), None)
        return ContractFact(record, amount, source_table) if source_table is not None else None

    def _order_bindings(self, contract: ContractFact) -> Iterator[Binding]:
        source = self.source
        for binding in source.bindings("sales_orders"):
            if source.usable(binding, set(ORDER_FIELDS)) and any(
                parent.source.table_name == contract.source_table
                and parent.source.batch_id in (None, contract.record.source_batch_id)
                for parent in source.joins(binding, "contract_no", "contracts")
            ):
                yield binding

    def _order_rows(self, contract: ContractFact, number: str | None) -> Iterator[OrderFact]:
        code = contract.record.contract_no
        for binding in self._order_bindings(contract):
            physical = tuple(binding.fields[field] for field in ORDER_FIELDS)
            relation = (physical[0], (number,)) if number is not None else (physical[1], (code,))
            for batch, raw_no, position, order, reference, quantity in self.source.scan(
                binding, ("ingest_batch_id", "raw_doc_no", *physical), relation=relation, identity=True,
            ):
                if text_value(reference) == code:
                    assert isinstance(batch, int) and isinstance(position, int)
                    yield OrderFact(
                        text_value(order), code, decimal_value(quantity), batch, text_value(raw_no), position,
                    )

    def _order(self, number: str, contract: ContractFact) -> OrderFact | None:
        if number not in self.source.related_keys("sales_orders", "sales_order_no", {number}):
            return None
        return next(self._order_rows(contract, number), None)

    def require_contract(self, identifier: str) -> ContractFact:
        result = self.contract(identifier)
        if result is None:
            raise HTTPException(404, "找不到可操作的合同单据")
        return result

    def delivery(
        self, identifier: str, number: str, *, original: tuple[int, int] | None = None,
    ) -> tuple[ContractFact, OrderFact] | None:
        contract = self.contract(identifier)
        if contract is None:
            return None
        order = self.order(number, contract)
        if order is None or (original is not None and order.source_identity != original):
            return None
        return contract, order

    def deliveries(self, references: list[tuple[str, str, tuple[int, int]]]) -> set[tuple[str, str, tuple[int, int]]]:
        """按映射批量重验授权订单的唯一性和原始批次、行号。"""
        if len(references) == 1:
            identifier, number, origin = references[0]
            return set(references) if self.delivery(identifier, number, original=origin) is not None else set()
        bindings: dict[int, Binding] = {}
        requested: dict[int, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for identifier, number, _ in references:
            contract = self.contract(identifier)
            if contract is not None:
                for binding in self._order_bindings(contract):
                    index = id(binding)
                    bindings[index] = binding
                    requested[index][number].add(contract.record.contract_no)
        numbers = set().union(*(entry.keys() for entry in requested.values()))
        unique = set().union(*(
            self.source.related_keys("sales_orders", "sales_order_no", set(part))
            for part in batched(sorted(numbers), 500)
        ))
        verified: set[tuple[str, str, tuple[int, int]]] = set()
        for index, binding in bindings.items():
            order, reference = (binding.fields[key] for key in ("sales_order_no", "contract_no"))
            expected = requested[index]
            for part in batched(sorted(unique.intersection(expected)), 500):
                for batch, _, position, raw_order, raw_reference in self.source.scan(
                    binding, ("ingest_batch_id", "raw_doc_no", order, reference), relation=(order, part), identity=True,
                ):
                    number, code = text_value(raw_order), text_value(raw_reference)
                    if code in expected.get(number, set()):
                        assert isinstance(batch, int) and isinstance(position, int)
                        verified.add((number, code, (batch, position)))
        return {
            (identifier, number, origin) for identifier, number, origin in references
            if (contract := self._contracts.get(identifier)) is not None
            and (number, contract.record.contract_no, origin) in verified
        }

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

    def order_choices(self, contract: ContractFact, search: str | None) -> list[OrderFact]:
        term = (search or "").strip().casefold()
        candidates = {
            order.number: order for order in self._order_rows(contract, None)
            if order.number and term in order.number.casefold()
        }
        unique = set().union(*(
            self.source.related_keys("sales_orders", "sales_order_no", set(part))
            for part in batched(candidates, 500)
        ))
        return [candidates[number] for number in sorted(unique)]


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
        facts = Facts(db, AnalyticsWarehouse(catalog, context, mapping, draft=draft))
        try:
            yield facts
        finally:
            facts.clear()
