import csv
import io
from _thread import LockType
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import PurePath
from threading import Lock
from weakref import WeakValueDictionary
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import duckdb
from fastapi import HTTPException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.duckdb_manager import DuckDBManager
from app.infra.minio_client import StorageProvider
from app.modules.ingestion.cde_catalog import CSV_MIME, XLSX_MIME
from app.modules.ingestion.connectors_db import MAX_ROWS
from app.modules.ingestion.models import IngestionBatch
from app.modules.system.models import Workspace, utc_now
from app.modules.system.service import audit

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_COLUMNS = 256
_TRACE_COLUMNS = ("source_system", "raw_doc_no", "ingest_batch_id", "ingested_at")
_DOC_COLUMNS = ("doc_no", "单号", "编号")
_CUSTOMER_COLUMNS = frozenset({"customer_no", "客户编号", "客户单号"})
_WRITE_LOCKS: WeakValueDictionary[int, LockType] = WeakValueDictionary()
_WRITE_LOCKS_GUARD = Lock()

type RawGrid = tuple[list[str], list[tuple[object, ...]]]
type NormalizedRow = tuple[tuple[str | None, ...], str]


@dataclass(frozen=True)
class Archive:
    filename: str
    content: bytes

    @property
    def extension(self) -> str:
        return PurePath(self.filename).suffix.lower()


def _identifier(value: str) -> str:
    if not value.isidentifier() or len(value) > 128:
        raise ValueError("表名和列名只能包含字母、汉字、数字和下划线，且不能以数字开头")
    return value


def target_table(value: str) -> str:
    result = _identifier(value)
    if not result.startswith("raw_") or len(result) <= 4:
        raise ValueError("目标原始表名须以 raw_ 开头")
    return result


def _columns(header: Sequence[object]) -> list[str]:
    cols = [_identifier(str(col).strip()) if col is not None else _identifier("") for col in header]
    lower = {col.casefold() for col in cols}
    if (
        not cols
        or len(cols) > MAX_COLUMNS
        or len(lower) != len(cols)
        or lower.intersection(_TRACE_COLUMNS)
    ):
        raise ValueError("请检查表头，列名不得重复或占用原始层追溯字段，每批最多 256 列")
    return cols


def _grid(rows: Iterable[Sequence[object]]) -> RawGrid:
    columns: list[str] = []
    values: list[tuple[object, ...]] = []
    for row in rows:
        if not any(value is not None and value != "" for value in row):
            continue
        if not columns:
            header = list(row)
            while header and header[-1] in {None, ""}:
                header.pop()
            columns = _columns(header)
            continue
        if any(value is not None and value != "" for value in row[len(columns) :]):
            raise ValueError("存在没有表头的数据列，请先补齐列名")
        values.append(tuple(row[: len(columns)]) + (None,) * max(0, len(columns) - len(row)))
        if len(values) > MAX_ROWS:
            raise ValueError("单批最多处理 100,000 行，请分批落仓")
    return columns, values


def _xlsx_grids(content: bytes, sheet_name: str | None) -> list[RawGrid]:
    stream = io.BytesIO(content)
    with ZipFile(stream) as archive:
        if sum(item.file_size for item in archive.infolist()) > 120 * 1024 * 1024:
            raise ValueError("工作簿解压体积过大，请拆分后上传")
    stream.seek(0)
    book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
    try:
        if sheet_name and sheet_name not in book.sheetnames:
            raise ValueError("找不到指定的工作表")
        grids: list[RawGrid] = []
        total_rows = 0
        for sheet in book.worksheets:
            if sheet_name and sheet.title != sheet_name:
                continue
            # 按实际单元格读取，接受省略维度和尾部格式化空列的工作簿。
            sheet.reset_dimensions()
            grid = _grid(sheet.values)
            total_rows += len(grid[1])
            if total_rows > MAX_ROWS:
                raise ValueError("单批最多处理 100,000 行，请分批落仓")
            if grid[0]:
                grids.append(grid)
        return grids
    finally:
        book.close()


def parse_upload(filename: str, content: bytes, sheet_name: str | None = None) -> list[RawGrid]:
    try:
        if PurePath(filename).suffix.lower() == ".csv":
            if sheet_name:
                raise ValueError("CSV 文件没有工作表，请清空工作表名称")
            grid = _grid(
                csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
            )
            grids = [grid] if grid[0] else []
        elif PurePath(filename).suffix.lower() == ".xlsx":
            grids = _xlsx_grids(content, sheet_name)
        else:
            raise ValueError("请选择 CSV 或 XLSX 文件")
    except (BadZipFile, InvalidFileException, ParseError, UnicodeError, csv.Error, KeyError):
        raise ValueError("无法读取文件，请检查 XLSX 是否完整，或将 CSV 保存为 UTF-8") from None
    if not grids:
        raise ValueError("文件中没有可用的列名")
    return grids


def _source_value(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def normalize_rows(
    grids: list[RawGrid],
    doc_no_column: str | None,
    *,
    excel: bool = False,
) -> tuple[list[str], list[NormalizedRow]]:
    if sum(len(rows) for _, rows in grids) > MAX_ROWS:
        raise ValueError("单批最多处理 100,000 行，请分批落仓")
    grids = [(_columns(columns), rows) for columns, rows in grids]
    combined: dict[str, str] = {}
    for columns, _ in grids:
        for column in columns:
            combined.setdefault(column.casefold(), column)
    columns = _columns(list(combined.values()))
    positions = {column.casefold(): idx for idx, column in enumerate(columns)}
    explicit_key = doc_no_column.casefold() if doc_no_column else None
    if explicit_key is not None and explicit_key not in positions:
        raise ValueError("在数据中找不到所选的单号列")

    normalized: list[NormalizedRow] = []
    for source_columns, rows in grids:
        names = [column.casefold() for column in source_columns]
        indexes = [positions[name] for name in names]
        if explicit_key is not None:
            keys = [explicit_key]
        else:
            keys = [name for name in names if name.endswith(("_no", *_DOC_COLUMNS))]
            if excel:
                # 单号按本表列序确定，且客户外键不能抢占单据主键。
                keys.sort(key=lambda name: name in _CUSTOMER_COLUMNS)
                keys = keys[:1]
        candidates = [positions[name] for name in keys]
        for row in rows:
            values: list[str | None] = [None] * len(columns)
            for idx, cell in zip(indexes, row, strict=True):
                values[idx] = _source_value(cell)
            doc_no = next(
                (value for idx in candidates if (value := values[idx]) and value.strip()), None
            )
            normalized.append((tuple(values), doc_no or f"row:{len(normalized) + 1}"))
    return columns, normalized


def _quote(name: str) -> str:
    return '"' + _identifier(name) + '"'


def _insert_raw(
    db: duckdb.DuckDBPyConnection,
    target: str,
    columns: list[str],
    batch: IngestionBatch,
    rows: list[NormalizedRow],
    *,
    replace_batch: bool = False,
) -> None:
    table = f"main.{_quote(target)}"
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {table} (source_system VARCHAR NOT NULL, "
        "raw_doc_no VARCHAR NOT NULL, ingest_batch_id BIGINT NOT NULL, ingested_at TIMESTAMP NOT NULL)"
    )
    existing = db.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_catalog = current_database() "
        "AND table_schema = 'main' AND lower(table_name) = lower(?)",
        [target],
    ).fetchall()
    present = {str(row[0]).casefold() for row in existing}
    for column in columns:
        if column.casefold() not in present:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {_quote(column)} VARCHAR")
    if replace_batch:
        db.execute(f"DELETE FROM {table} WHERE ingest_batch_id = ?", [batch.id])
    if rows:
        names = ", ".join(_quote(column) for column in (*columns, *_TRACE_COLUMNS))
        parameters = ", ".join("?" for _ in (*columns, *_TRACE_COLUMNS))
        now = utc_now().replace(tzinfo=None)
        db.executemany(
            f"INSERT INTO {table} ({names}) VALUES ({parameters})",
            [(*values, batch.source_system, doc_no, batch.id, now) for values, doc_no in rows],
        )


def land_batch(
    db: Session,
    context: PermissionContext,
    warehouse: DuckDBManager,
    storage: StorageProvider,
    batch: IngestionBatch,
    grids: list[RawGrid],
    doc_no_column: str | None,
    archive: Archive | None = None,
    *,
    authorize_write: Callable[[], None] | None = None,
    record_completed: Callable[[int], None] | None = None,
    resume_processing: bool = False,
) -> IngestionBatch:
    columns, rows = normalize_rows(
        grids, doc_no_column, excel=archive is not None and archive.extension == ".xlsx"
    )
    batch.status = "processing"
    db.add(batch)
    # 首先登记批次，进程中断后仍可按批次定位已生成的归档或原始行。
    db.commit()
    can_resume = batch.fde_request_key is not None
    storage_key = None
    raw_committed = False
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(batch.workspace_id)
        if lock is None:
            lock = _WRITE_LOCKS[batch.workspace_id] = Lock()
    with lock:
        try:
            if authorize_write is not None:
                authorize_write()
            if archive:
                storage_key = storage.put(
                    "raw-uploads",
                    batch.workspace_id,
                    f"{batch.id}/original{archive.extension}",
                    archive.content,
                    content_type=CSV_MIME if archive.extension == ".csv" else XLSX_MIME,
                )
            # 归档完成后才获取锁，正式可见顺序统一为工作空间、DuckDB、批次提交。
            db.scalar(
                select(Workspace.id)
                .where(Workspace.id == batch.workspace_id)
                .with_for_update(read=True)
            )
            with warehouse.connect(batch.workspace_id) as raw:
                raw.begin()
                _insert_raw(
                    raw, batch.target_table, columns, batch, rows, replace_batch=resume_processing
                )
                batch.status = "completed"
                batch.row_count = len(rows)
                batch.storage_key = storage_key
                audit(
                    db, context.user_id, batch.workspace_id, "ingestion.batch.completed", batch.id
                )
                if record_completed is not None:
                    record_completed(batch.id)
                db.flush()
                raw.commit()
                raw_committed = True
            # 发布拿到工作空间锁时，完成批次的 DuckDB 写连接须已关闭。
            db.commit()
        except Exception:  # noqa: BLE001  落仓跨三种存储，任何故障都应补偿并返回脱敏错误。
            db.rollback()
            # 只有元数据确实未完成时才补偿，避免丢失已确认提交的批次。
            try:
                current = db.scalar(
                    select(IngestionBatch).where(
                        IngestionBatch.id == batch.id,
                        IngestionBatch.workspace_id == batch.workspace_id,
                    )
                )
                if current is not None and current.status == "completed":
                    return current
                if can_resume:
                    # 保留处理中状态。再次重放会用同一批次事务替换未完成的原始行。
                    audit(
                        db,
                        context.user_id,
                        batch.workspace_id,
                        "ingestion.batch.interrupted",
                        batch.id,
                    )
                else:
                    if raw_committed:
                        with warehouse.connect(batch.workspace_id) as raw:
                            raw.execute(
                                f"DELETE FROM main.{_quote(batch.target_table)} WHERE ingest_batch_id = ?",
                                [batch.id],
                            )
                    batch.status = "failed"
                    batch.storage_key = storage_key
                    batch.row_count = 0
                    audit(
                        db, context.user_id, batch.workspace_id, "ingestion.batch.failed", batch.id
                    )
                db.commit()
            except Exception:  # noqa: BLE001  补偿失败仍保留已登记批次供定位。
                db.rollback()
            raise HTTPException(503, "落仓未完成，请查看批次台账后重试") from None
    return batch
