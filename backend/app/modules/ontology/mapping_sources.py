from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from json import dumps
from pathlib import PurePath
from sqlite3 import Connection

from sqlalchemy import Text, all_, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session
from sqlalchemy.sql.selectable import CTE

from app.core.policy import PermissionContext
from app.infra.raw_warehouse import ROW_NUMBER, TRACE, RawColumn, RawFilter, RawWorkspace
from app.modules.ingestion.data_gap_service import receipt_supplement_dates
from app.modules.ingestion.models import IngestionBatch
from ontology_core.schema import SourceRef
from otc_domain_pack.mapping_schemas import BatchSource, WarehouseSource

TRACE_COLUMNS = set(TRACE)


@dataclass(frozen=True)
class BatchView:
    id: int
    workspace_id: int
    target_table: str
    row_count: int
    source_system: str
    filename: str | None
    sheet_name: str | None
    datasource_id: int | None
    created_at: datetime
    storage_key: str | None
    fde_request_key: str | None

    @classmethod
    def from_record(cls, row: IngestionBatch) -> 'BatchView':
        return cls(
            row.id, row.workspace_id, row.target_table, row.row_count, row.source_system,
            row.filename, row.sheet_name, row.datasource_id, row.created_at, row.storage_key,
            row.fde_request_key,
        )


@dataclass
class LandedTable:
    columns: list[str] = field(default_factory=list)
    batches: dict[int, BatchView] = field(default_factory=dict)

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
class CatalogView:
    workspace_id: int
    _raw: RawWorkspace | None
    tables: dict[str, LandedTable]
    batch_columns: dict[int, set[str]] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self._raw is not None

    @property
    def postgres(self) -> bool:
        return self._raw is not None and self._raw.postgres

    def register_sqlite_function(self, name: str, arity: int, function: Callable) -> None:
        if self._raw is not None and not self._raw.postgres:
            connection = self._raw.connection.connection.driver_connection
            assert isinstance(connection, Connection)
            connection.create_function(name, arity, function, deterministic=True)

    def receipt_supplements(
        self, db: Session, context: PermissionContext, shipment_numbers: set[str],
    ) -> dict[str, date]:
        if self._raw is None:
            return {}
        return receipt_supplement_dates(db, context, self._raw, shipment_numbers)

    def catalog_rows(
        self, table: str, columns: Sequence[RawColumn], batch_ids: Sequence[int], *,
        relation: RawFilter | None = None, organization: Sequence[RawFilter] | None = None,
    ) -> Iterator[tuple[object, ...]]:
        landed = self.tables.get(table)
        if self._raw is not None and landed is not None:
            yield from self._raw.rows(
                table, columns, [batch for batch in batch_ids if batch in landed.batches],
                relation=relation, organization=organization,
            )

    def quality_projection(
        self, source: SourceRef, fields: Sequence[str], *, include_fingerprint: bool = False,
    ) -> CTE | None:
        table = self.tables.get(source.table_name)
        if self._raw is None or table is None:
            return None
        if not set(fields) <= set(table.columns):
            raise ValueError("映射字段已不在落仓表内")
        batch_ids = list(table.batches)
        if source.batch_id is not None:
            batch = table.batches.get(source.batch_id)
            if batch is None or source.sheet_name not in (None, batch.sheet_name):
                return None
            batch_ids = [batch.id]
        return self._raw.quality_projection(
            source.table_name, fields, batch_ids, include_fingerprint=include_fingerprint,
        )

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
        extension = PurePath(batch.filename or "").suffix.lower()
        if extension not in {".xlsx", ".csv"}:
            raise ValueError("该同步批次没有独立列记录，请选择整张落仓表")
        return self.registered_batch_columns(source)

    def registered_batch_columns(self, source: SourceRef) -> set[str]:
        """按原落仓回执取实列，适用于文件、同步和演示批次。"""
        table = self.tables.get(source.table_name)
        batch = table.batches.get(source.batch_id) if table is not None and source.batch_id is not None else None
        if batch is None:
            raise ValueError("所选批次不属于当前空间或当前表")
        if source.sheet_name is not None and batch.sheet_name != source.sheet_name:
            raise ValueError("所选工作表与该批次登记的工作表不一致")
        if self._raw is None or table is None:
            raise ValueError("未找到落仓批次的原始表头")
        if batch.id not in self.batch_columns:
            self.batch_columns[batch.id] = self._raw.batch_columns(source.table_name, batch.id)
        available = self.batch_columns[batch.id]
        return {column for column in table.columns if column.casefold() in available}

    def supports_metric_columns(self, source: SourceRef, fields: Sequence[str]) -> bool:
        registered = self.registered_batch_columns(source)
        required = set(fields) - TRACE_COLUMNS
        if not required <= registered:
            return False
        assert self._raw is not None and source.batch_id is not None
        receipt = self._raw.receipt(source.table_name, source.batch_id)
        if receipt is None:
            raise ValueError("未找到指标来源的落仓批次回执")
        table = self.tables[source.table_name]
        batch = table.batches[source.batch_id]
        # 旧仓迁移按文件后缀读取并核验 CSV/XLSX 的原始表头。
        if receipt[1] is None or PurePath(batch.filename or "").suffix.lower() in {".csv", ".xlsx"}:
            return True
        # 其他旧仓迁入回执登记的是整表推定列，须有同批实值支持。
        table_fields = set(table.columns)
        return all(self._raw.batch_has_values_outside(
            source.table_name, source.batch_id, table_fields - {column},
        ) for column in sorted(required))

    def rows(self, source: SourceRef, columns: Sequence[str]) -> Iterator[tuple[object, ...]]:
        assert self._raw is not None
        table = self.tables[source.table_name]
        batch_ids = [source.batch_id] if source.batch_id is not None else list(table.batches)
        if not set(columns) <= set(table.columns) | TRACE_COLUMNS:
            raise ValueError("映射字段已不在落仓表内")
        if source.batch_id is not None and source.batch_id not in table.batches:
            return
        yield from self._raw.rows(source.table_name, columns, batch_ids)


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
        if self._raw is None or table is None or not values:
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
        yield from self._raw.rows(
            source.table_name, (*trace, *columns), batch_ids, relation=RawFilter(field, values),
        )


@contextmanager
def open_warehouse(
    db: Session, workspace_id: int, *,
    source_tables: Collection[str] | None = None,
) -> Iterator[CatalogView]:
    batches: dict[str, dict[int, IngestionBatch]] = defaultdict(dict)
    query = select(IngestionBatch).where(
        IngestionBatch.workspace_id == workspace_id, IngestionBatch.status == "completed",
    )
    keys = {table.casefold() for table in source_tables} if source_tables is not None else None
    if keys is not None:
        if not keys:
            yield CatalogView(workspace_id, None, {})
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
        yield CatalogView(workspace_id, None, {})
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
        tables[name] = LandedTable(
            list(raw.columns(name)), {key: BatchView.from_record(row) for key, row in entries.items()},
        )
    yield CatalogView(workspace_id, raw, tables)
