from collections import defaultdict
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from json import dumps
from pathlib import PurePath

from sqlalchemy import Text, all_, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from app.infra.minio_client import StorageProvider
from app.infra.raw_warehouse import ROW_NUMBER, TRACE, RawFilter, RawWorkspace
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.mapping_schemas import BatchSource, SourceRef, WarehouseSource

TRACE_COLUMNS = set(TRACE)


@dataclass
class LandedTable:
    columns: list[str] = field(default_factory=list)
    batches: dict[int, IngestionBatch] = field(default_factory=dict)

    def public_source(self, table_name: str) -> WarehouseSource:
        batches = [
            BatchSource(
                batch_id=item.id,
                filename=item.filename,
                sheet_name=item.sheet_name,
                source_system=item.source_system,
                datasource_id=item.datasource_id,
            )
            for item in self.batches.values()
        ]
        return WarehouseSource(
            table_name=table_name,
            columns=self.columns,
            batches=batches,
            excel_sources=[
                batch
                for batch in batches
                if PurePath(batch.filename or "").suffix.lower() == ".xlsx"
            ],
        )


@dataclass
class Warehouse:
    workspace_id: int
    raw: RawWorkspace | None
    tables: dict[str, LandedTable]
    batch_columns: dict[int, set[str]] = field(default_factory=dict)

    def columns(self, source: SourceRef) -> set[str]:
        table = self.tables.get(source.table_name)
        if table is None:
            raise ValueError("当前空间没有这张已落仓表")
        if source.batch_id is None:
            if source.sheet_name is not None:
                raise ValueError("选择工作表时须同时选择其落仓批次")
            return set(table.columns)
        batch = table.batches.get(source.batch_id)
        if batch is None:
            raise ValueError("所选批次不属于当前空间或当前表")
        if source.sheet_name is not None and batch.sheet_name != source.sheet_name:
            raise ValueError("所选工作表与该批次登记的工作表不一致")
        extension = PurePath(batch.filename or "").suffix.lower()
        if extension not in {".xlsx", ".csv"}:
            raise ValueError("该同步批次没有独立列记录，请选择整张落仓表")
        if self.raw is None:
            raise ValueError("未找到落仓批次的原始表头")
        if batch.id not in self.batch_columns:
            self.batch_columns[batch.id] = self.raw.batch_columns(source.table_name, batch.id)
        available = self.batch_columns[batch.id]
        return {column for column in table.columns if column.casefold() in available}

    def rows(self, source: SourceRef, columns: Sequence[str]) -> Iterator[tuple[object, ...]]:
        assert self.raw is not None
        table = self.tables[source.table_name]
        batch_ids = [source.batch_id] if source.batch_id is not None else list(table.batches)
        if not set(columns) <= set(table.columns) | TRACE_COLUMNS:
            raise ValueError("映射字段已不在落仓表内")
        if source.batch_id is not None and source.batch_id not in table.batches:
            return
        yield from self.raw.rows(source.table_name, columns, batch_ids)


    def matching_rows(
        self,
        source: SourceRef,
        columns: Sequence[str],
        field: str,
        values: list[str],
        *,
        include_row_witness: bool = False,
        visible_batches: set[int] | None = None,
    ) -> Iterator[tuple[object, ...]]:
        """按映射字段和登记批次读取匹配行，并保留业务记录的来源。"""
        table = self.tables.get(source.table_name)
        if self.raw is None or table is None or not values:
            return
        if not {*columns, field} <= set(table.columns):
            raise ValueError("映射字段已不在落仓表内")
        batch_ids = [
            batch_id
            for batch_id in table.batches
            if visible_batches is None or batch_id in visible_batches
        ]
        if source.batch_id is not None:
            batch = table.batches.get(source.batch_id)
            if (
                batch is None
                or batch.id not in batch_ids
                or source.sheet_name not in (None, batch.sheet_name)
            ):
                return
            batch_ids = [batch.id]
        if not batch_ids:
            return
        trace = ("ingest_batch_id", "raw_doc_no", ROW_NUMBER) if include_row_witness else (
            "ingest_batch_id", "raw_doc_no",
        )
        yield from self.raw.rows(
            source.table_name, (*trace, *columns), batch_ids, relation=RawFilter(field, values),
        )


@contextmanager
def open_warehouse(
    db: Session, _storage: StorageProvider, workspace_id: int, *,
    source_tables: Collection[str] | None = None,
) -> Iterator[Warehouse]:
    batches: dict[str, dict[int, IngestionBatch]] = defaultdict(dict)
    query = select(IngestionBatch).where(
        IngestionBatch.workspace_id == workspace_id, IngestionBatch.status == "completed",
    )
    keys = {table.casefold() for table in source_tables} if source_tables is not None else None
    if keys is not None:
        if not keys:
            yield Warehouse(workspace_id, None, {})
            return
        # 只排除已知无关拼写，下一次查询仍能纳入并发提交的目标表别名。
        targets = query.with_only_columns(IngestionBatch.target_table).distinct()
        unrelated = sorted(name for name in db.scalars(targets) if name.casefold() not in keys)
        if unrelated:
            target_table = IngestionBatch.target_table
            # 工作空间表名数量没有固定上限，排除集合只绑定一个参数。
            if db.get_bind().dialect.name == "postgresql":
                query = query.where(target_table != all_(literal(unrelated, type_=ARRAY(Text()))))
            else:
                names = func.json_each(dumps(unrelated)).table_valued("value")
                query = query.where(target_table.not_in(select(names.c.value)))
    for batch in db.scalars(query.order_by(IngestionBatch.id.desc())):
        if keys is None or batch.target_table.casefold() in keys:
            batches[batch.target_table][batch.id] = batch

    if not batches:
        yield Warehouse(workspace_id, None, {})
        return
    raw = RawWorkspace(db.connection(), workspace_id)
    tables: dict[str, LandedTable] = {}
    by_key: dict[str, dict[int, IngestionBatch]] = defaultdict(dict)
    for target, entries in batches.items():
        by_key[target.casefold()].update(entries)
    for key, entries in sorted(by_key.items()):
        layouts = raw.layouts.get(key)
        if not layouts:
            raise ValueError("原始层批次尚未迁移或物理表缺失")
        raw.require_batches(layouts[0].logical, entries.keys())
        name = layouts[0].logical
        tables[name] = LandedTable(list(raw.columns(name)), entries)
    yield Warehouse(workspace_id, raw, tables)
