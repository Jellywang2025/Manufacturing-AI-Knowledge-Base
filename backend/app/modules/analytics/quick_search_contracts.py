from collections import defaultdict
from collections.abc import Iterator
from typing import NamedTuple

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, current_web_operation_condition
from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace, _decode, _encode
from app.modules.knowledge.contract_list_queries import (
    contract_rows,
    logical_contract_number,
    mapped_source,
    trim,
)
from app.modules.knowledge.contract_projection_service import (
    contract_projections,
    contract_timeline,
    identified_contracts,
)
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.mapping_schemas import Binding, Draft
from app.modules.ontology.mapping_service import READ as MAPPING_READ
from app.modules.ontology.mapping_sources import Warehouse


class ContractKey(NamedTuple):
    table: str
    batch: int
    source_no: str
    values: tuple[object, ...]


def identity_rows(
    warehouse: Warehouse, binding: Binding, fields: tuple[str, ...], number_field: str, number: str,
    visible_batches: set[int] | None, keys: set[ContractKey], limit: int,
) -> Iterator[tuple[object, ...]]:
    raw = warehouse.raw
    source = mapped_source(warehouse, binding, fields)
    if raw is None or source is None:
        return
    batch = source.c.ingest_batch_id
    source_no = source.c.raw_doc_no
    position = source.c[ROW_NUMBER.value]
    values = [source.c[RawWorkspace.quality_field(field)] for field in fields]
    scope = [
        and_(
            batch == key.batch, source_no == key.source_no,
            *(column.is_not_distinct_from(value) for column, value in zip(values, key.values, strict=True)),
        )
        for key in keys
        if key.table == binding.source.table_name and len(key.values) == len(fields)
        and (visible_batches is None or key.batch in visible_batches)
    ]
    if not scope:
        return
    projection = select(batch, source_no, position, *values).where(
        or_(*scope),
        trim(source.c[RawWorkspace.quality_field(number_field)], raw.postgres, matching=True) == _encode(number),
    )
    ranked = projection.add_columns(
        func.row_number().over(partition_by=(batch, source_no, *values), order_by=position),
    ).subquery()
    *row_columns, occurrence = ranked.c
    for row in raw.connection.execute(
        select(*row_columns).where(occurrence <= limit)
        .order_by(ranked.c.ingest_batch_id, ranked.c[ROW_NUMBER.value])
    ):
        yield tuple(map(_decode, row))


def visible_contract_ids(
    db: Session, context: PermissionContext, warehouse: Warehouse, version: MappingVersion,
    draft: Draft, query: str, limit: int,
) -> list[tuple[str, str]]:
    allowed = current_web_operation_condition(context, MAPPING_READ, all_company=True)
    rows = contract_rows(warehouse, draft, number_search=query)
    if rows is None:
        return []
    page = [
        (logical_contract_number(number), binding, batch, position)
        for number, binding, batch, position in db.execute(
            select(rows.c.number, rows.c.binding, rows.c.batch, rows.c.position)
            .where(allowed).order_by(rows.c.number, rows.c.binding, rows.c.batch, rows.c.position)
            .limit(limit)
        )
    ]
    if not page:
        return []
    projections = contract_projections(draft)
    witnesses: dict[int, dict[tuple[int, int], str]] = defaultdict(dict)
    for number, binding_index, batch, position in page:
        witnesses[binding_index][(batch, position)] = number

    keys: dict[str, set[ContractKey]] = defaultdict(set)
    for binding_index, positions in witnesses.items():
        binding, fields = projections[binding_index]
        source = mapped_source(warehouse, binding, fields)
        if source is None:
            continue
        batch = source.c.ingest_batch_id
        position = source.c[ROW_NUMBER.value]
        columns = [source.c[RawWorkspace.quality_field(field)] for field in fields]
        for batch_no, row_no, source_no, *values in db.execute(
            select(batch, position, source.c.raw_doc_no, *columns)
            .where(tuple_(batch, position).in_(list(positions)), allowed)
        ):
            number = positions[(batch_no, row_no)]
            keys[number].add(ContractKey(binding.source.table_name, batch_no, source_no, tuple(values)))

    def read_rows(
        binding: Binding, fields: tuple[str, ...], column: str, number: str,
        visible_batches: set[int] | None,
    ) -> Iterator[tuple[object, ...]]:
        # 同号在一页最多出现 limit 次。每个精确投影键另留一行供历史判定有无重复。
        yield from identity_rows(warehouse, binding, fields, column, number, visible_batches,
                                 keys[number], limit + 1)

    timeline = contract_timeline(db, version)
    identifiers = {
        (number, raw.table, raw.columns, raw.batch, raw.row_witness): identifier
        for number in keys
        for raw, identifier in identified_contracts(
            db, warehouse, version, draft, number, read_rows=read_rows, timeline=timeline,
        )
    }
    if db.scalar(select(1).where(allowed)) is None:
        return []
    hits = []
    for number, binding_index, batch, position in page:
        binding, columns = projections[binding_index]
        if identifier := identifiers.get((number, binding.source.table_name, columns, batch, position)):
            hits.append((number, identifier))
    return hits
