"""离线迁移单厂 DuckDB 原始数据。先停止旧写入端，再运行本命令。"""

from argparse import ArgumentParser
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from json import dumps
from pathlib import Path
from typing import cast

import duckdb
import psycopg
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.infra.minio_client import LocalFsStorageProvider
from app.infra.raw_warehouse import FINGERPRINT, TRACE, RawRecord, RawWorkspace, row_fingerprint
from app.modules.ingestion.data_gap_service import SUPPLEMENTS
from app.modules.ingestion.loader_raw import parse_upload
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_models import DataGap, DataGapSupplement
from app.modules.system.models import Workspace


@dataclass(frozen=True)
class LegacyBatch:
    table: str
    id: int
    status: str
    row_count: int
    filename: str | None = None
    sheet_name: str | None = None


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def batch_list(db: Session, workspace: int) -> list[LegacyBatch]:
    raw = db.scalars(select(IngestionBatch).where(IngestionBatch.workspace_id == workspace))
    gaps = db.execute(
        select(DataGap.gap_type, DataGapSupplement)
        .join(
            DataGap,
            (DataGap.id == DataGapSupplement.gap_id) & (DataGap.workspace_id == workspace),
        )
        .where(DataGapSupplement.workspace_id == workspace)
    )
    return [
        *(
            LegacyBatch(
                row.target_table, row.id, row.status, row.row_count, row.filename, row.sheet_name
            )
            for row in raw
        ),
        *(
            LegacyBatch(SUPPLEMENTS[kind].table(row.gap_id), row.id, row.status, row.row_count)
            for kind, row in gaps
        ),
    ]


def signature(fields: tuple[str, ...], rows: Iterable[tuple[object, ...]]) -> tuple[int, str]:
    digest = sha256()
    digest.update(dumps(fields, ensure_ascii=False).encode())
    count = 0
    for row in rows:
        digest.update(dumps(row, default=str, ensure_ascii=False, separators=(",", ":")).encode())
        digest.update(b"\n")
        count += 1
    return count, digest.hexdigest()


def old_rows(
    source: duckdb.DuckDBPyConnection,
    table: str,
    fields: tuple[str, ...],
    batch_id: int,
) -> Iterator[tuple[object, ...]]:
    names = ", ".join(map(quote, ("source_system", "raw_doc_no", "ingested_at", *fields)))
    cursor = source.execute(
        f"SELECT {names} FROM main.{quote(table)} WHERE ingest_batch_id = ?",
        [batch_id],
    )
    page_size = max(1, min(2048, 262_144 // (len(fields) + 3)))
    while page := cursor.fetchmany(page_size):
        yield from page


def typed_records(rows: Iterable[tuple[object, ...]]) -> Iterator[RawRecord]:
    for system, number, when, *values in rows:
        if (
            not isinstance(system, str)
            or not isinstance(number, str)
            or not isinstance(when, datetime)
        ):
            raise TypeError("旧批次追溯字段不完整")
        if any(item is not None and not isinstance(item, str) for item in values):
            raise ValueError("旧业务列类型与原始层契约不一致")
        yield system, number, when, cast(tuple[str | None, ...], tuple(values))


def verified_rows(
    raw: RawWorkspace,
    table: str,
    fields: tuple[str, ...],
    occupied: tuple[str, ...],
    batch_id: int,
) -> Iterator[tuple[object, ...]]:
    if raw.batch_has_values_outside(table, batch_id, occupied):
        raise ValueError(f"批次 {batch_id} 在目标存在未声明的列值")
    projection = ("source_system", "raw_doc_no", "ingested_at", FINGERPRINT, *occupied)
    slots = {name: index for index, name in enumerate(occupied)}
    indices = tuple(slots.get(name) for name in fields)
    for system, number, when, witness, *values in raw.rows(table, projection, (batch_id,)):
        complete = tuple(values[index] if index is not None else None for index in indices)
        if witness != row_fingerprint(fields, complete):
            raise ValueError(f"批次 {batch_id} 的历史行指纹改变")
        yield system, number, when, *complete


def inspected_batch(
    rows: Iterable[tuple[object, ...]], fields: tuple[str, ...],
) -> tuple[tuple[int, str], set[str]]:
    populated: set[str] = set()

    def inspected() -> Iterator[tuple[object, ...]]:
        for row in rows:
            populated.update(
                name for name, value in zip(fields, row[3:], strict=True) if value is not None
            )
            yield row

    receipt = signature(fields, inspected())
    return receipt, populated


def archived_fields(
    backup_root: Path | None,
    workspace: int,
    batch: LegacyBatch,
) -> tuple[str, ...] | None:
    extension = Path(batch.filename or "").suffix.lower()
    if extension not in {".csv", ".xlsx"}:
        return None
    if backup_root is None:
        raise ValueError("迁移文件批次须提供原始归档备份目录 --archive-root")
    storage = LocalFsStorageProvider(backup_root)
    content = storage.get("raw-uploads", workspace, f"{batch.id}/original{extension}")
    return tuple(
        dict.fromkeys(
            name
            for header, _ in parse_upload(f"original{extension}", content, batch.sheet_name)
            for name in header
        )
    )


def migrate_source(
    db: Session,
    workspace: int,
    path: Path,
    archive_root: Path | None = None,
) -> tuple[int, int, int]:
    """返回新增批次、已校验重跑批次、保留在旧源的未完成批次数。"""
    if path.is_symlink() or not path.is_file():
        raise ValueError("请选择非符号链接的旧 DuckDB 文件")
    if path.with_name(path.name + ".wal").exists():
        raise ValueError("旧源有未归档 WAL；请使用完成 checkpoint 的离线备份")
    if db.get(Workspace, workspace) is None:
        raise ValueError("目标数据库中不存在此工作空间")
    raw = RawWorkspace(db.connection(), workspace)
    raw.lock_writes(73572013)
    known = {(batch.table.casefold(), batch.id): batch for batch in batch_list(db, workspace)}
    verified: set[tuple[str, int]] = set()
    imported = replayed = 0
    with duckdb.connect(str(path.resolve()), read_only=True, config={"threads": "1"}) as old:
        tables: dict[str, list[str]] = {}
        for table, name in old.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_catalog = current_database() AND table_schema = 'main' "
            "ORDER BY table_name, ordinal_position"
        ).fetchall():
            tables.setdefault(table, []).append(name)
        for table, columns in tables.items():
            if not set(TRACE) <= set(columns):
                raise ValueError(f"旧表 {table} 缺少追溯字段")
            fields = tuple(name for name in columns if name not in TRACE)
            ids = {
                batch_id
                for (batch_id,) in old.execute(
                    f"SELECT DISTINCT ingest_batch_id FROM main.{quote(table)}"
                ).fetchall()
            }
            key = table.casefold()
            if any((key, batch_id) not in known for batch_id in ids):
                raise ValueError(f"旧表 {table} 存在不属于本工作空间台账的批次")
            for (target, batch_id), batch in known.items():
                if key != target or batch.status != "completed":
                    continue
                previous = raw.receipt(table, batch_id)
                if batch_id not in ids and previous == (batch.row_count, None):
                    # 本系统已正式写入的后续批次不属于冻结的旧仓备份。
                    continue
                receipt, populated = inspected_batch(old_rows(old, table, fields, batch_id), fields)
                length, digest = receipt
                if length != batch.row_count:
                    raise ValueError(f"批次 {batch_id} 的旧源行数与台账不符")
                declared = archived_fields(archive_root, workspace, batch)
                if declared is None:
                    occupied = tuple(name for name in fields if name in populated)
                else:
                    names = {name.casefold() for name in declared}
                    occupied = tuple(name for name in fields if name.casefold() in names)
                    if len(occupied) != len(names) or not populated.issubset(occupied):
                        raise ValueError(f"批次 {batch_id} 的归档表头与旧仓列不一致")
                if previous is None:
                    raw.land_records(
                        table,
                        occupied,
                        batch_id,
                        typed_records(old_rows(old, table, occupied, batch_id)),
                        source_digest=digest,
                        batch_fields=fields if declared is None else declared,
                    )
                    imported += 1
                elif previous == receipt:
                    replayed += 1
                else:
                    raise ValueError(f"批次 {batch_id} 已存在不同目标回执")
                if signature(fields, verified_rows(raw, table, fields, occupied, batch_id)) != receipt:
                    raise ValueError(f"批次 {batch_id} 迁移校验不一致")
                if declared is not None and raw.batch_columns(table, batch_id) != {
                    name.casefold() for name in declared
                }:
                    raise ValueError(f"批次 {batch_id} 的独立原始表头已改变")
                verified.add((key, batch_id))
            raw.retain_logical_columns(table, fields)
    missing = {
        key
        for key, batch in known.items()
        if batch.status == "completed"
        and key not in verified
        and (raw.receipt(batch.table, batch.id) != (batch.row_count, None))
    }
    if missing:
        raise ValueError("有已完成批次在旧源中缺失，请核对源备份和批次台账")
    return imported, replayed, sum(batch.status != "completed" for batch in known.values())


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=int)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--archive-root", type=Path, help="包含 raw-uploads 的旧对象存储备份目录")
    args = parser.parse_args()
    settings = DatabaseSettings()  # pyright: ignore[reportCallIssue]
    engine = make_engine(settings)
    try:
        with Session(engine) as db, db.begin():
            imported, replayed, unfinished = migrate_source(
                db,
                args.workspace,
                args.source,
                args.archive_root,
            )
        print(f"新增 {imported} 批，已核实重跑 {replayed} 批，旧源未完成 {unfinished} 批")
    except (OSError, TypeError, ValueError, duckdb.Error, psycopg.Error, SQLAlchemyError) as error:
        # 不回显原始行或连接参数。
        message = (
            str(error)
            if isinstance(error, ValueError | TypeError)
            else "无法读取离线原始仓或归档备份"
        )
        parser.exit(1, f"{message}\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
