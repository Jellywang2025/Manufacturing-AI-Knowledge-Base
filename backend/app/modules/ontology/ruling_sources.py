from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, localcontext
from pathlib import PurePath

from fastapi import HTTPException

from app.modules.ingestion.quality_values import date_value, decimal_value, text_value
from app.modules.ontology.mapping_sources import BatchView, CatalogView
from app.modules.ontology.ruling_schemas import BatchOption
from ontology_core.ports import MappingView
from ontology_core.schema import SourceRef
from otc_domain_pack.delivery import DELIVERY_FIELDS, Method
from otc_domain_pack.mapping_schemas import Binding, Draft


@dataclass(frozen=True)
class DeliverySource:
    batch: BatchView
    ref: SourceRef
    columns: tuple[str, ...]

    def option(self, mapping_id: int) -> BatchOption:
        return BatchOption(
            batch_id=self.batch.id,
            mapping_version_id=mapping_id,
            source_system=self.batch.source_system,
            filename=self.batch.filename,
            sheet_name=self.batch.sheet_name,
            created_at=self.batch.created_at,
        )


@dataclass(frozen=True)
class DeliveryTotals:
    values: dict[Method, Decimal]
    raw_doc_nos: list[str]


def _bindings(mapping: MappingView) -> list[Binding]:
    return [
        binding
        for binding in Draft.model_validate(mapping.public_draft).bindings
        if binding.object == "shipments"
    ]


def _delivery_source(
    warehouse: CatalogView, bindings: list[Binding], batch: BatchView
) -> DeliverySource | None:
    matches = [
        binding
        for binding in bindings
        if binding.source.table_name.casefold() == batch.target_table.casefold()
        and binding.source.batch_id in (None, batch.id)
    ]
    # 生效映射明确登记了该批次时，使用该工作表自己的映射。
    explicit = next((binding for binding in matches if binding.source.batch_id == batch.id), None)
    binding = explicit or next(iter(matches), None)
    if binding is None or not set(DELIVERY_FIELDS) <= binding.fields.keys():
        return None
    columns = tuple(binding.fields[field] for field in DELIVERY_FIELDS)
    table = warehouse.tables[binding.source.table_name]
    if PurePath(batch.filename or "").suffix.lower() in {".xlsx", ".csv"}:
        try:
            available = warehouse.columns(
                SourceRef(
                    table_name=binding.source.table_name,
                    batch_id=batch.id,
                    sheet_name=batch.sheet_name,
                )
            )
        except ValueError:
            return None
    else:
        available = set(table.columns)
    if not set(columns) <= available or len(set(columns)) != len(columns):
        return None
    # 数据库同步也只读这一次落仓，即使映射本身指向整张表。
    ref = SourceRef(
        table_name=binding.source.table_name, batch_id=batch.id, sheet_name=batch.sheet_name
    )
    return DeliverySource(batch, ref, columns)


def delivery_sources(
    warehouse: CatalogView, mapping: MappingView, batch_id: int | None = None
) -> Iterator[DeliverySource]:
    bindings = _bindings(mapping)
    for table_name in dict.fromkeys(binding.source.table_name for binding in bindings):
        table = warehouse.tables.get(table_name)
        if table is None:
            continue
        if batch_id is None:
            candidates = table.batches.values()
        elif batch_id in table.batches:
            candidates = (table.batches[batch_id],)
        else:
            continue
        for batch in candidates:
            # 物理表名以已验证映射为准。落仓登记可能保留了请求时的大小写。
            if batch.target_table.casefold() != table_name.casefold() or batch.row_count == 0:
                continue
            source = _delivery_source(warehouse, bindings, batch)
            if source is not None:
                yield source


def calculate_delivery(warehouse: CatalogView, source: DeliverySource) -> DeliveryTotals:
    shipped = signed = Decimal(0)
    documents: set[str] = set()
    row_count = 0
    with localcontext() as decimal_context:
        decimal_context.prec = 64
        for (
            shipment_no,
            shipped_on,
            shipped_count,
            signed_on,
            signed_count,
            raw_no,
        ) in warehouse.rows(source.ref, (*source.columns, "raw_doc_no")):
            row_count += 1
            document = str(raw_no) if raw_no is not None else ""
            shipped_quantity = decimal_value(shipped_count)
            if (
                not document.strip()
                or not text_value(shipment_no)
                or date_value(shipped_on) is None
                or shipped_quantity is None
            ):
                raise HTTPException(422, "本批发货单号、发货日期或发货件数待核对")
            documents.add(document)
            shipped += shipped_quantity
            if not text_value(signed_on) and not text_value(signed_count):
                continue
            signed_quantity = decimal_value(signed_count)
            if date_value(signed_on) is None or signed_quantity is None:
                raise HTTPException(422, "本批签收日期或签收件数待核对")
            signed += signed_quantity
    if row_count != source.batch.row_count:
        raise HTTPException(503, "落仓行数与批次登记不一致，请核对后重试")
    return DeliveryTotals(
        {"shipped_quantity": shipped, "signed_quantity": signed}, sorted(documents)
    )
