import csv
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import PurePath
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from duckdb import DuckDBPyConnection
from minio.error import S3Error
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import select
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from app.infra.duckdb_manager import DuckDBManager
from app.infra.minio_client import StorageProvider
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.mapping_schemas import BatchSource, SourceRef, WarehouseSource
from app.modules.system.models import as_utc

TRACE_COLUMNS = {"source_system", "raw_doc_no", "ingest_batch_id", "ingested_at"}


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


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class Warehouse:
    workspace_id: int
    raw: DuckDBPyConnection | None
    tables: dict[str, LandedTable]
    storage: StorageProvider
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
        if batch.id not in self.batch_columns:
            self.batch_columns[batch.id] = self._read_file_columns(batch, extension)
        # 落仓表合并了历次导入的列，选择文件批次时须核对该批次的原始表头。
        available = self.batch_columns[batch.id]
        return {column for column in table.columns if column.casefold() in available}

    def _read_file_columns(self, batch: IngestionBatch, extension: str) -> set[str]:
        try:
            content = self.storage.get(
                "raw-uploads", self.workspace_id, f"{batch.id}/original{extension}"
            )
            if extension == ".csv":
                rows = csv.reader(StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
                first = next((row for row in rows if any(row)), [])
                return {cell.strip().casefold() for cell in first if cell}
            book = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
            try:
                sheets = [book[batch.sheet_name]] if batch.sheet_name else book.worksheets
                columns: set[str] = set()
                for sheet in sheets:
                    sheet.reset_dimensions()
                    for row in sheet.values:
                        if any(cell is not None and cell != "" for cell in row):
                            columns.update(str(cell).strip().casefold() for cell in row if cell)
                            break
                return columns
            finally:
                book.close()
        except (
            OSError,
            ValueError,
            KeyError,
            BadZipFile,
            ParseError,
            InvalidFileException,
            S3Error,
            HTTPError,
            csv.Error,
        ):
            raise ValueError("无法核实该批次的原始表头，请检查落仓归档") from None

    def rows(self, source: SourceRef, columns: Sequence[str]) -> Iterator[tuple[object, ...]]:
        assert self.raw is not None
        table = self.tables[source.table_name]
        batch_ids = [source.batch_id] if source.batch_id is not None else list(table.batches)
        # 标识符来自已核实的仓库列，批次通过参数绑定，查询固定在物理工作空间。
        projection = ", ".join(_quote(column) for column in columns)
        cursor = self.raw.execute(
            f"SELECT {projection} FROM main.{_quote(source.table_name)} "
            "WHERE ingest_batch_id IN (SELECT unnest(?))",
            [batch_ids],
        )
        while page := cursor.fetchmany(2048):
            yield from page

    def matching_rows(
        self,
        source: SourceRef,
        columns: Sequence[str],
        field: str,
        values: list[str],
        *,
        include_row_witness: bool = False,
        landed_by: datetime | None = None,
    ) -> Iterator[tuple[object, ...]]:
        """按映射字段和登记批次读取匹配行，并保留业务记录的来源。"""
        table = self.tables.get(source.table_name)
        if self.raw is None or table is None or not values:
            return
        if not {*columns, field} <= set(table.columns):
            raise ValueError("映射字段已不在落仓表内")
        batch_ids = list(table.batches)
        if source.batch_id is not None:
            batch = table.batches.get(source.batch_id)
            if batch is None or source.sheet_name not in (None, batch.sheet_name):
                return
            batch_ids = [batch.id]
        projection = ", ".join(_quote(column) for column in columns)
        witness = ""
        if include_row_witness:
            # 行标识只在同一次落仓快照的多个投影之间作比较。
            if any(column.casefold() == "rowid" for column in table.columns):
                raw_fields = ", ".join(_quote(column) for column in table.columns)
                witness = f"sha256(to_json(list_value({raw_fields}))), "
            else:
                witness = "rowid, "
        parameters: list[object] = [batch_ids, values]
        landing_cutoff = ""
        if landed_by is not None:
            landing_cutoff = "AND ingested_at <= ? "
            parameters.append(as_utc(landed_by).replace(tzinfo=None))
        cursor = self.raw.execute(
            f"SELECT ingest_batch_id, raw_doc_no, {witness}{projection} "
            f"FROM main.{_quote(source.table_name)} "
            f"WHERE ingest_batch_id IN (SELECT unnest(?)) AND trim({_quote(field)}) IN (SELECT unnest(?)) "
            f"{landing_cutoff}"
            f"ORDER BY ingest_batch_id, raw_doc_no, {projection}",
            parameters,
        )
        while page := cursor.fetchmany(2048):
            yield from page


@contextmanager
def open_warehouse(
    db: Session, manager: DuckDBManager, storage: StorageProvider, workspace_id: int
) -> Iterator[Warehouse]:
    batches: dict[str, dict[int, IngestionBatch]] = defaultdict(dict)
    for batch in db.scalars(
        select(IngestionBatch)
        .where(IngestionBatch.workspace_id == workspace_id, IngestionBatch.status == "completed")
        .order_by(IngestionBatch.id.desc())
    ):
        batches[batch.target_table][batch.id] = batch

    if not batches or not (manager.data_dir / f"{workspace_id}.duckdb").is_file():
        yield Warehouse(workspace_id, None, {}, storage)
        return
    # 与既有落仓入口使用相同连接模式，以便读取期间落仓仍可提交。
    with manager.connect(workspace_id) as raw:
        raw.begin()
        tables: dict[str, LandedTable] = {}
        by_physical_name: dict[str, dict[int, IngestionBatch]] = defaultdict(dict)
        for target, entries in batches.items():
            by_physical_name[target.casefold()].update(entries)
        for physical, column in raw.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_catalog = current_database() AND table_schema = 'main' "
            "ORDER BY table_name, ordinal_position"
        ).fetchall():
            imported = by_physical_name.get(physical.casefold())
            if imported is not None and column.casefold() not in TRACE_COLUMNS:
                if physical not in tables:
                    tables[physical] = LandedTable(batches=imported)
                tables[physical].columns.append(column)
        yield Warehouse(workspace_id, raw, tables, storage)
        raw.commit()
