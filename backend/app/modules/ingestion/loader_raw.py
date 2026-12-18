import csv
import io
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import PurePath
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from minio.error import MinioException
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy import Delete, delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from app.core.policy import PermissionContext, require_current_web_session
from app.infra.minio_client import StorageProvider
from app.infra.raw_warehouse import TRACE, RawWorkspace
from app.modules.ingestion.cde_catalog import CSV_MIME, XLSX_MIME
from app.modules.ingestion.connectors_db import MAX_ROWS
from app.modules.ingestion.models import IngestionBatch
from app.modules.system.models import User, Workspace, utc_now
from app.modules.system.service import audit

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_COLUMNS = 256
_DOC_COLUMNS = ("doc_no", "单号", "编号")
_CUSTOMER_COLUMNS = frozenset({"customer_no", "客户编号", "客户单号"})
logger = logging.getLogger(__name__)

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
        or lower.intersection(TRACE)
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
        width = len(columns)
        if len(row) > width and any(value is not None and value != "" for value in row[width:]):
            raise ValueError("存在没有表头的数据列，请先补齐列名")
        if len(row) == width:
            values.append(tuple(row))
        else:
            values.append(tuple(row[:width]) + (None,) * max(0, width - len(row)))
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
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (datetime, date, time)):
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
        same_layout = indexes == list(range(len(columns)))
        for row in rows:
            if len(row) != len(indexes):
                raise ValueError("原始行的列数与表头不符")
            if same_layout:
                values = tuple(map(_source_value, row))
            else:
                aligned: list[str | None] = [None] * len(columns)
                for idx, cell in zip(indexes, row, strict=True):
                    aligned[idx] = _source_value(cell)
                values = tuple(aligned)
            doc_no = next(
                (value for idx in candidates if (value := values[idx]) and value.strip()), None
            )
            normalized.append((values, doc_no or f"row:{len(normalized) + 1}"))
    return columns, normalized


def _lock_web_actor(db: Session, context: PermissionContext) -> None:
    if context.credential_type == "web":
        actor = (
            db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
            if context.user_id is not None else None
        )
        require_current_web_session(context, actor)


def discard_revoked_archive(
    db: Session,
    storage: StorageProvider,
    workspace_id: int,
    relative_key: str | None,
    discard_registration: Delete,
) -> None:
    # 对象删除失败时，保留登记以便按批次定位未发布的原件。
    try:
        if relative_key is not None:
            storage.delete("raw-uploads", workspace_id, relative_key)
        db.execute(discard_registration)
        db.commit()
    except (OSError, ValueError, MinioException, HTTPError, SQLAlchemyError):
        db.rollback()
        logger.warning("撤权落仓的未发布原件暂未清理，保留批次登记等待核查")


def _locked_batch(
    db: Session, workspace_id: int, batch_id: int, request_key: str | None,
) -> IngestionBatch | None:
    return db.scalar(
        select(IngestionBatch).where(
            IngestionBatch.id == batch_id,
            IngestionBatch.workspace_id == workspace_id,
            IngestionBatch.fde_request_key == request_key,
        ).with_for_update().execution_options(populate_existing=True)
    )


def _discard_fde_attempt(
    db: Session,
    storage: StorageProvider,
    workspace_id: int,
    batch_id: int,
    request_key: str | None,
    attempt: str | None,
    relative_key: str | None,
    storage_key: str | None,
) -> None:
    if request_key is None or attempt is None or relative_key is None or storage_key is None:
        return
    # 归档尝试标识只会随成功的原始回执持久化。释放行锁后，其他尝试只能选自己的新键。
    try:
        if storage_key != storage.object_key("raw-uploads", workspace_id, relative_key):
            return
        with db.begin():
            batch = _locked_batch(db, workspace_id, batch_id, request_key)
            if batch is None or batch.status not in {"processing", "completed"}:
                return
            if RawWorkspace(db.connection(), workspace_id).archive_attempt(batch.target_table, batch_id) == attempt:
                return
            if db.scalar(select(IngestionBatch.id).where(
                IngestionBatch.workspace_id == workspace_id,
                IngestionBatch.storage_key == storage_key,
            ).limit(1)) is not None:
                return
        storage.delete("raw-uploads", workspace_id, relative_key)
    except (OSError, ValueError, MinioException, HTTPError, SQLAlchemyError):
        db.rollback()
        logger.warning("治理落仓尝试的对象状态未确认，保留原件待核查")


def land_batch(
    db: Session,
    context: PermissionContext,
    storage: StorageProvider,
    batch: IngestionBatch,
    grids: list[RawGrid],
    doc_no_column: str | None,
    archive: Archive | None = None,
    *,
    authorize_write: Callable[[], None] | None = None,
    record_completed: Callable[[int], None] | None = None,
) -> IngestionBatch:
    if batch.workspace_id != context.selected_workspace():
        raise HTTPException(403, "批次不属于当前工作空间")
    columns, rows = normalize_rows(
        grids, doc_no_column, excel=archive is not None and archive.extension == ".xlsx"
    )
    new_web_batch = context.credential_type == "web" and batch.id is None
    if new_web_batch:
        db.scalar(select(Workspace.id).where(Workspace.id == batch.workspace_id).with_for_update(read=True))
        _lock_web_actor(db, context)
        if authorize_write is not None:
            authorize_write()
    batch.status = "processing"
    db.add(batch)
    # 先登记可追溯批次，随后在任何行锁之外保存原件。
    db.commit()
    batch_id, workspace_id = batch.id, batch.workspace_id
    request_key = batch.fde_request_key
    can_resume = request_key is not None
    archive_attempt = owned_attempt = None
    relative_key = f"{batch_id}/original{archive.extension}" if archive else None
    storage_key = None
    try:
        if archive is not None or can_resume:
            if can_resume and authorize_write is not None:
                authorize_write()
            registered = _locked_batch(db, workspace_id, batch_id, request_key)
            if registered is None or registered.status not in {"processing", "completed"}:
                raise HTTPException(409, "落仓登记已变化，请重新提交")
            _lock_web_actor(db, context)
            if authorize_write is not None:
                authorize_write()
            if registered.status == "completed":
                db.commit()
                return registered
            if can_resume and archive is not None:
                raw = RawWorkspace(db.connection(), workspace_id)
                if raw.receipt(registered.target_table, batch_id) is None:
                    archive_attempt = owned_attempt = uuid4().hex
                else:
                    archive_attempt = raw.archive_attempt(registered.target_table, batch_id)
                if archive_attempt is not None:
                    relative_key = f"{batch_id}/{archive_attempt}/original{archive.extension}"
            db.rollback()
        if archive is not None and relative_key is not None:
            storage_key = storage.put(
                "raw-uploads",
                workspace_id,
                relative_key,
                archive.content,
                content_type=CSV_MIME if archive.extension == ".csv" else XLSX_MIME,
            )
        if authorize_write is not None:
            authorize_write()
        current = _locked_batch(db, workspace_id, batch_id, request_key)
        if current is None:
            raise ValueError("落仓批次不存在")
        if current.status == "completed":
            db.rollback()
            _discard_fde_attempt(
                db, storage, workspace_id, batch_id, request_key, owned_attempt, relative_key, storage_key,
            )
            return current
        raw = RawWorkspace(db.connection(), workspace_id)
        receipt = raw.receipt(current.target_table, batch_id)
        if receipt is None:
            raw.land(
                current.target_table, columns, batch_id, current.source_system,
                utc_now().replace(tzinfo=None), rows,
                archive_attempt=archive_attempt,
            )
        elif not can_resume or receipt != (len(rows), None):
            raise ValueError("落仓批次已有不同回执")
        # 只在原始行已写完后串行发布。企业 MCP 在查数期间持同一空间的发布锁，
        # 若在 COPY 前加锁，查询会一直等待大批次写完。
        db.scalar(
            select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(read=True)
        )
        _lock_web_actor(db, context)
        before = {
            "status": current.status, "batch_id": batch_id, "row_count": current.row_count,
            "source_id": current.datasource_id,
        }
        current.status = "completed"
        current.row_count = len(rows)
        current.storage_key = storage_key
        audit(
            db, context.user_id, workspace_id, "ingestion.batch.completed", batch_id,
            before=before, after={**before, "status": current.status, "row_count": len(rows)},
        )
        if record_completed is not None:
            record_completed(batch_id)
        if authorize_write is not None:
            authorize_write()
        db.commit()
    except Exception as error:
        db.rollback()
        if isinstance(error, HTTPException) and error.status_code in {401, 403, 404}:
            if can_resume:
                _discard_fde_attempt(
                    db, storage, workspace_id, batch_id, request_key, owned_attempt, relative_key, storage_key,
                )
                raise
            if new_web_batch:
                discard_revoked_archive(
                    db, storage, workspace_id, relative_key if storage_key is not None else None,
                    delete(IngestionBatch).where(
                        IngestionBatch.id == batch_id, IngestionBatch.workspace_id == workspace_id,
                        IngestionBatch.status == "processing",
                    ),
                )
                raise
        try:
            current = _locked_batch(db, workspace_id, batch_id, request_key)
            if current is not None and current.status == "completed":
                db.rollback()
                _discard_fde_attempt(
                    db, storage, workspace_id, batch_id, request_key, owned_attempt, relative_key, storage_key,
                )
                return current
            if current is None:
                db.rollback()
            else:
                before = {"status": current.status, "batch_id": batch_id, "row_count": current.row_count}
                if not can_resume:
                    current.status = "failed"
                    current.storage_key = storage_key
                    current.row_count = 0
                suffix = "interrupted" if can_resume else "failed"
                audit(
                    db, context.user_id, workspace_id, f"ingestion.batch.{suffix}", batch_id,
                    before=before,
                    after={
                        "status": current.status, "interrupted": can_resume,
                        "batch_id": batch_id, "row_count": current.row_count,
                    },
                )
                db.commit()
        except Exception:  # noqa: BLE001 - 补偿失败仍保留批次台账供定位。
            db.rollback()
        _discard_fde_attempt(
            db, storage, workspace_id, batch_id, request_key, owned_attempt, relative_key, storage_key,
        )
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(503, "落仓未完成，请查看批次台账后重试") from None
    return current
