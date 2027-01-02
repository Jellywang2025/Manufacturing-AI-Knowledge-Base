"""工作空间原始表的事务内目录、分列落仓和参数化读投影。"""

from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from functools import lru_cache
from hashlib import sha256
from heapq import merge
from itertools import batched
from json import dumps
from typing import Any, cast
from uuid import UUID

import psycopg
import sqlalchemy as sa
from psycopg import sql
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE

TRACE = ("source_system", "raw_doc_no", "ingest_batch_id", "ingested_at")


class RowWitness(Enum):
    NUMBER = "__raw_row_number"
    FINGERPRINT = "__raw_fingerprint"


ROW_NUMBER = RowWitness.NUMBER
FINGERPRINT = RowWitness.FINGERPRINT
type RawColumn = str | RowWitness
_RESERVED = {"tableoid", "xmin", "cmin", "xmax", "cmax", "ctid"}
_SQLITE_COMPOUND_TERMS = 256
# 沿用 V1 DuckDB 默认 SQL TRIM 的字符集。业务字段与行指纹保留原值。
_SPACE = "".join(chr(value) for value in (32, 160, 5760, *range(8192, 8203), 8239, 8287, 12288))
# 体检与其取证沿用 Python str.strip()，原始表值和普通查询规则保持各自口径。
QUALITY_SPACE = "".join(
    chr(value)
    for value in (
        *range(9, 14),
        *range(28, 33),
        133,
        160,
        5760,
        *range(8192, 8203),
        8232,
        8233,
        8239,
        8287,
        12288,
    )
)
_ESCAPE = "\ue000"
_JSON_ESCAPE = {
    **{value: f"\\u{value:04X}" for value in range(32)},
    8: r"\b",
    9: r"\t",
    10: r"\n",
    12: r"\f",
    13: r"\r",
    ord('"'): r"\"",
    ord("\\"): r"\\",
}
type RawRecord = tuple[str, str, datetime, tuple[str | None, ...]]


def workspace_namespace(workspace_id: int) -> str:
    if type(workspace_id) is not int or not 1 <= workspace_id <= 2_147_483_647:
        raise ValueError("无效的工作空间 ID")
    return f"ws_raw_{workspace_id}"


def fingerprint_fields(columns: Sequence[str]) -> tuple[tuple[int, str], ...]:
    ordered = sorted(enumerate(columns), key=lambda entry: entry[1])
    return tuple((position, f'["{name.translate(_JSON_ESCAPE)}","') for position, name in ordered)


def _fingerprint_text(value: object) -> str:
    text = str(value)
    if text.isprintable() and '"' not in text and "\\" not in text:
        return text
    return text.translate(_JSON_ESCAPE)


def fingerprint(values: Sequence[object], fields: Sequence[tuple[int, str]]) -> str:
    payload = ",".join(
        prefix + _fingerprint_text(value) + '"]'
        for position, prefix in fields
        if (value := values[position]) is not None
    )
    return sha256(payload.encode("utf-8")).hexdigest()


def row_fingerprint(columns: Sequence[str], values: Sequence[object]) -> str:
    # 与旧 DuckDB to_json 的控制字符编码一致；扩列的 NULL 不参与历史结算键。
    if len(columns) != len(values):
        raise ValueError("行指纹的列名与值个数不一致")
    return fingerprint(values, fingerprint_fields(columns))


def _encode(value: str) -> str:
    # PostgreSQL 的 text 禁止零字符；用可逆转义保留原始 CSV 和历史数据。
    return value.replace(_ESCAPE, _ESCAPE + "1").replace("\x00", _ESCAPE + "0")


def _decode(value: object) -> object:
    if isinstance(value, str) and _ESCAPE in value:
        return value.replace(_ESCAPE + "0", "\x00").replace(_ESCAPE + "1", _ESCAPE)
    return value


def _digest(value: object) -> str:
    return sha256(dumps(value, ensure_ascii=False).encode("utf-8")).hexdigest()


def _physical_column(name: str) -> str:
    if (
        len(name.encode("utf-8")) > 63
        or name.lower() in _RESERVED
        or name.lower().startswith("__raw_")
    ):
        return "__raw_c_" + _digest(name)[:55]
    return name


@dataclass(frozen=True)
class RawLayout:
    logical: str
    physical: str
    columns: tuple[str, ...]
    logical_columns: tuple[str, ...] = ()


@dataclass(frozen=True)
class BatchReceipt:
    physical: str | None
    columns: frozenset[str]


@dataclass(frozen=True)
class RawFilter:
    field: str
    values: Collection[str]


def _raw_table_definition(schema: str | None, name: str, columns: tuple[str, ...]) -> sa.Table:
    return sa.Table(
        name,
        sa.MetaData(),
        sa.Column("source_system", sa.Text, nullable=False),
        sa.Column("raw_doc_no", sa.Text, nullable=False),
        sa.Column("ingest_batch_id", sa.BigInteger, primary_key=True),
        sa.Column("ingested_at", sa.DateTime, nullable=False),
        sa.Column(ROW_NUMBER.value, sa.BigInteger, primary_key=True),
        sa.Column(FINGERPRINT.value, sa.String(64), nullable=False),
        *(sa.Column(_physical_column(column), sa.Text, quote=True) for column in columns),
        schema=schema,
        quote=True,
    )


@lru_cache(maxsize=256)
def _read_table_definition(
    _dialect: tuple[str, str], schema: str | None, name: str, columns: tuple[str, ...],
) -> sa.Table:
    # SQLAlchemy 的编译键包含 Table 对象本身。仅缓存无连接和数据的定型表定义。
    return _raw_table_definition(schema, name, columns)


@lru_cache(maxsize=256)
def _catalog_table_definitions(
    _dialect: tuple[str, str], schema: str | None, catalog_name: str, receipt_name: str,
) -> tuple[sa.Table, sa.Table]:
    catalog = sa.Table(
        catalog_name,
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("logical", sa.Text, nullable=False),
        sa.Column("logical_key", sa.Text, nullable=False),
        sa.Column("physical", sa.Text, nullable=False, unique=True),
        sa.Column("signature", sa.String(64), nullable=False),
        sa.Column("fields", sa.JSON, nullable=False),
        sa.UniqueConstraint("logical_key", "signature"),
        schema=schema,
    )
    receipts = sa.Table(
        receipt_name,
        sa.MetaData(),
        sa.Column("logical_key", sa.Text, primary_key=True),
        sa.Column("batch_id", sa.BigInteger, primary_key=True),
        sa.Column("row_count", sa.BigInteger, nullable=False),
        sa.Column("source_digest", sa.String(64), nullable=True),
        sa.Column("fields", sa.JSON, nullable=False),
        schema=schema,
    )
    return catalog, receipts


class RawWorkspace:
    """SQLAlchemy 事务由调用者管理，读取和原始行与业务元数据一起可见。"""

    def __init__(self, connection: Connection, workspace_id: int):
        self.connection = connection
        self.workspace_id = workspace_id
        self.namespace = workspace_namespace(workspace_id)
        dialect = connection.dialect
        self._dialect = (dialect.name, dialect.driver)
        self.postgres = dialect.name == "postgresql"
        if not self.postgres and dialect.name != "sqlite":
            raise ValueError("原始层仅支持 PostgreSQL 与本地 SQLite")
        self.schema = self.namespace if self.postgres else None
        self.catalog, self.receipts = _catalog_table_definitions(
            self._dialect,
            self.schema,
            self._table_name("__raw_layouts"),
            self._table_name("__raw_batches"),
        )
        self._layouts: dict[str, list[RawLayout]] | None = None

    def _table_name(self, name: str) -> str:
        return name if self.postgres else f"{self.namespace}__{name}"

    def _read_layouts(self) -> dict[str, list[RawLayout]]:
        entries: dict[str, list[RawLayout]] = {}
        if not sa.inspect(self.connection).has_table(self.catalog.name, schema=self.schema):
            return entries
        cols = self.catalog.c
        query = sa.select(cols.logical, cols.physical, cols.fields).order_by(cols.id)
        for logical, physical, fields in self.connection.execute(query):
            key = logical.casefold()
            columns = fields.get("columns") if isinstance(fields, dict) else fields
            logical_columns = fields.get("logical_columns") if isinstance(fields, dict) else []
            if (not isinstance(columns, list) or not isinstance(logical_columns, list)
                    or not all(isinstance(name, str) and name for name in (*columns, *logical_columns))):
                raise ValueError("原仓布局缺少可核实的字段清单")
            layout = RawLayout(logical, physical, tuple(columns), tuple(logical_columns))
            entries.setdefault(key, []).append(layout)
        return entries

    @property
    def layouts(self) -> dict[str, list[RawLayout]]:
        if self._layouts is None:
            self._layouts = self._read_layouts()
        return self._layouts

    def columns(self, table: str) -> tuple[str, ...]:
        ordered: dict[str, str] = {}
        for layout in self.layouts.get(table.casefold(), ()):
            for column in (*layout.logical_columns, *layout.columns):
                ordered.setdefault(column.casefold(), column)
        return tuple(ordered.values())

    def retain_logical_columns(self, table: str, columns: Sequence[str]) -> None:
        layouts = self.layouts.get(table.casefold(), [])
        if not layouts:
            return
        existing = self.columns(table)
        ordered: dict[str, str] = {}
        for column in (*columns, *existing):
            ordered.setdefault(column.casefold(), column)
        logical_columns = tuple(ordered.values())
        if logical_columns != existing:
            first = layouts[0]
            self.connection.execute(
                self.catalog.update()
                .where(self.catalog.c.physical == first.physical)
                .values(fields={"columns": list(first.columns), "logical_columns": logical_columns})
            )
            layouts[0] = replace(first, logical_columns=logical_columns)

    def require_batches(self, table: str, batch_ids: Collection[int]) -> None:
        if not batch_ids:
            return
        actual = set(
            self.connection.scalars(
                sa.select(self.receipts.c.batch_id).where(
                    self.receipts.c.logical_key == table.casefold(),
                    self._members(
                        self.receipts.c.batch_id, "required_batches", sorted(batch_ids), text=False
                    ),
                )
            )
        )
        if actual != set(batch_ids):
            raise ValueError("原始层批次尚未迁移或落仓回执缺失")

    def _verify_layouts(self, layouts: Sequence[RawLayout]) -> None:
        """按当前快照核对原仓表、列序、类型和可空性。"""
        expected: dict[str, RawLayout] = {}
        for layout in layouts:
            if (not all(isinstance(c, str) and c for c in (*layout.columns, *layout.logical_columns))
                    or len({c.casefold() for c in layout.columns}) != len(layout.columns)
                    or layout.physical in expected):
                raise ValueError("原仓布局存在歧义")
            expected[layout.physical] = layout
        if not expected:
            return
        if not self.postgres:
            # 使用当前事务的连接；目录的缓存表定义不能证明 SQLite 实列仍在。
            for layout in layouts:
                relation = self._relation(layout)
                columns = self.connection.execute(sa.text("""
                    SELECT cid, name, lower(type), "notnull", pk
                    FROM pragma_table_xinfo(:name, 'main') ORDER BY cid
                """), {"name": relation.name}).all()
                primary = {c.name: i for i, c in enumerate(relation.primary_key, 1)}
                declared_columns = [
                    (i, c.name, c.type.compile(dialect=self.connection.dialect).lower(),
                     int(not c.nullable), primary.get(c.name, 0))
                    for i, c in enumerate(relation.columns)
                ]
                if columns != declared_columns:
                    raise ValueError("原仓物理列与布局不符")
            return
        # 列编号也参与核对，删除后以原名加回的空列不能继承原证明。
        actual: dict[str, list[tuple[int, str, str, bool]]] = {}
        for table, position, name, kind, required in self.connection.execute(sa.text("""
            SELECT c.relname, a.attnum, a.attname,
                   pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull
            FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_class c ON c.relnamespace=n.oid
            JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
            JOIN pg_catalog.pg_type t ON t.oid=a.atttypid
            WHERE n.nspname=:schema AND c.relname=ANY(:names)
              AND c.relkind='r' AND NOT c.relrowsecurity AND NOT c.relhassubclass
              AND a.attcollation=t.typcollation AND a.attgenerated=''
              AND a.attnum>0 AND NOT a.attisdropped
            ORDER BY c.oid, a.attnum
        """), {"schema": self.schema, "names": list(expected)}):
            actual.setdefault(table, []).append((position, name, kind, required))
        for name, layout in expected.items():
            declared = []
            for i, column in enumerate(self._relation(layout).columns, 1):
                kind = column.type.compile(dialect=self.connection.dialect).lower()
                declared.append((i, column.name, kind.replace("varchar", "character varying"), not column.nullable))
            if actual.get(name) != declared:
                raise ValueError("原仓物理列与布局不符")

    def batch_receipts(
        self, table: str, expected: dict[int, int], *, lock: bool = False,
    ) -> dict[int, BatchReceipt]:
        """新回执声明物理表，旧回执只声明表头。两者都必须符合落仓列约定。"""
        if not expected:
            return {}
        key = table.casefold()
        physical = {layout.physical: layout for layout in self.layouts.get(key, [])}
        logical = {col.casefold() for col in self.columns(table)}
        cols = self.receipts.c
        receipts = {}
        predicate = self._members(cols.batch_id, "verified_batches", list(expected), text=False)
        query = (
            sa.select(cols.batch_id, cols.row_count, cols.fields, cols.source_digest)
            .where(cols.logical_key == key, predicate)
        )
        if lock:
            query = query.order_by(cols.batch_id).with_for_update(read=True, nowait=True)
        for batch, count, fields, digest in self.connection.execute(query):
            if count != expected[batch] or count < 0:
                raise ValueError("原始批次行数与回执不符")
            layout = None
            header = fields
            if isinstance(fields, dict):
                layout = fields.get("physical")
                if not isinstance(layout, str) or layout not in physical:
                    raise ValueError("原始批次布局无法核对")
                header = fields.get("columns")
            if not isinstance(header, list) or not all(isinstance(c, str) and c.strip() for c in header):
                raise ValueError("回执缺少可核实的表头")
            names = frozenset(c.casefold() for c in header)
            if not names or len(names) != len(header) or not names <= logical:
                raise ValueError("原始批次回执字段不符")
            # 历史迁仓可只建有值的实列，其余空列由 retain_logical_columns 留存。
            if layout and digest is None and not names <= {c.casefold() for c in physical[layout].columns}:
                raise ValueError("回执与实际存放布局不符")
            receipts[batch] = BatchReceipt(layout, names)
        if receipts.keys() != expected.keys():
            raise ValueError("原始批次回执不全")
        return receipts

    def lock_source_layouts(self, tables: Collection[str]) -> None:
        """写前保护点数所覆盖的实表，包括同批其他行和仍为空的布局。"""
        if not self.postgres or not tables:
            return
        # 先固定本空间的布局集合，再按物理表名固定来源。导入可能正按相反顺序
        # 写入，冲突即交由调用方回滚，不能拿着业务锁等待。读台账不进入这里。
        quote = self.connection.dialect.identifier_preparer.format_table
        self.connection.exec_driver_sql(f"LOCK TABLE {quote(self.catalog)} IN SHARE MODE NOWAIT")
        self._layouts = self._read_layouts()
        relations = {
            quote(self._relation(layout))
            for table in tables for layout in self.layouts.get(table.casefold(), ())
        }
        if relations:
            names = ", ".join(sorted(relations))
            self.connection.exec_driver_sql(f"LOCK TABLE {names} IN SHARE MODE NOWAIT")

    def has_batch_rows(self, table: str, batches: Collection[int]) -> bool:
        """登记缺失时只在当前来源找实收证据，不把已退出映射的表算入。"""
        for layout in self.layouts.get(table.casefold(), ()):
            raw = self._relation(layout)
            match = self._members(raw.c.ingest_batch_id, "orphan_batches", list(batches), text=False)
            if self.connection.scalar(sa.select(raw.c.ingest_batch_id).where(match).limit(1)) is not None:
                return True
        return False

    def verify_batch_rows(
        self, table: str, expected: dict[int, int], *, lock: bool = False,
    ) -> dict[int, str]:
        """在调用方的一致快照内，逐布局核实回执、归属和连续物理键。"""
        if not expected:
            return {}
        key = table.casefold()
        layouts = self.layouts.get(key, [])
        self._verify_layouts(layouts)
        receipts = self.batch_receipts(table, expected, lock=lock)
        confirmed: dict[int, str] = {}
        # 不只检查回执指向的布局。其他布局中的错放副本也必须被发现。
        for layout in layouts:
            raw = self._relation(layout)
            columns = {name.casefold(): name for name in layout.columns}
            narrow: list[int] = []
            batch_id, pos = raw.c.ingest_batch_id, raw.c[ROW_NUMBER.value]
            statement = sa.select(
                batch_id, sa.func.count(), sa.func.count(sa.distinct(pos)), sa.func.min(pos), sa.func.max(pos),
            ).where(
                self._members(batch_id, "verified_batches", list(expected), text=False)
            ).group_by(batch_id)
            for batch, count, unique, low, high in self.connection.execute(statement):
                receipt = receipts[batch]
                if (batch in confirmed or receipt.physical not in (None, layout.physical)
                        or (count, unique, low, high) != (expected[batch], expected[batch], 1, expected[batch])):
                    raise ValueError("原始批次物理键、布局或行数不符")
                if receipt.physical is None and not receipt.columns <= columns.keys():
                    raise ValueError("历史回执表头与实际存放布局不符")
                if not columns.keys() <= receipt.columns:
                    narrow.append(batch)
                confirmed[batch] = layout.physical
            if narrow:
                # 原仓允许把窄表头落入宽布局，但额外列必须为空。分列批量核对，
                # 不提取字段值，也不对每个历史批次或每一行分别查询。
                for names in batched(columns, _SQLITE_COMPOUND_TERMS):
                    counts = [sa.func.count(raw.c[_physical_column(columns[name])]) for name in names]
                    populated = sa.select(batch_id, *counts).where(
                        self._members(batch_id, "narrow_batches", narrow, text=False)
                    ).group_by(batch_id)
                    for row in self.connection.execute(populated):
                        if any(n and key not in receipts[row[0]].columns for key, n in zip(names, row[1:], strict=True)):
                            raise ValueError("回执表头与实际存放列不符")
        if confirmed.keys() != {batch for batch, count in expected.items() if count}:
            raise ValueError("原始批次缺行")
        for batch, count in expected.items():
            if count == 0:
                receipt = receipts[batch]
                compatible = [layout.physical for layout in layouts
                              if receipt.columns <= {c.casefold() for c in layout.columns}]
                if not receipt.physical and not compatible:
                    raise ValueError("历史空批次没有兼容布局")
                confirmed[batch] = receipt.physical or compatible[0]
        return confirmed

    def lock_verified_row(
        self, table: str, physical: str, batch: int, position: int, count: int,
        columns: Sequence[str], expected: Sequence[object],
    ) -> None:
        """只锁写入正在引用的实收行与回执。批次登记由调用方先锁定。"""
        layout = next(item for item in self.layouts[table.casefold()] if item.physical == physical)
        raw = self._relation(layout)
        actual = {name.casefold(): raw.c[_physical_column(name)] for name in layout.columns}
        row = self.connection.execute(sa.select(
            raw.c[FINGERPRINT.value], *(self._field(raw, actual, name) for name in columns),
        ).select_from(raw).where(
            raw.c.ingest_batch_id == batch, raw.c[ROW_NUMBER.value] == position,
        ).with_for_update(read=True)).one_or_none()
        if row is None or tuple(_decode(value) for value in row) != tuple(expected):
            raise ValueError("原仓记录已变化")
        receipt = self.batch_receipts(table, {batch: count}, lock=True)[batch]
        if receipt.physical not in (None, physical):
            raise ValueError("原仓回执已换布局")

    def _relation(self, layout: RawLayout) -> sa.Table:
        return _read_table_definition(
            self._dialect, self.schema, self._table_name(layout.physical), layout.columns,
        )

    def lock_writes(self, key: int) -> None:
        if self.postgres:
            self.connection.execute(
                sa.select(sa.func.pg_advisory_xact_lock(key, self.workspace_id))
            ).close()

    def _layout(self, logical: str, columns: Sequence[str]) -> RawLayout:
        if not logical.isidentifier() or not logical.startswith(("raw_", "supplement_")):
            raise ValueError("无效的原始层表名")
        key = logical.casefold()
        normalized = {name.casefold() for name in columns}
        if len(normalized) != len(columns) or normalized.intersection(TRACE):
            raise ValueError("原始层列名重复或与追溯字段冲突")

        def find(entries: Sequence[RawLayout]) -> RawLayout | None:
            return next(
                (
                    layout
                    for layout in entries
                    if normalized <= {name.casefold() for name in layout.columns}
                ),
                None,
            )

        entries = self.layouts.get(key, [])
        if existing := find(entries):
            return existing
        # 仅首次建目录或增加列布局时串行；不对已有原始表执行 ALTER。
        self.lock_writes(73572011)
        self._layouts = self._read_layouts()
        entries = self.layouts.get(key, [])
        if existing := find(entries):
            return existing
        if self.schema:
            self.connection.execute(sa.schema.CreateSchema(self.schema, if_not_exists=True))
        self.catalog.create(self.connection, checkfirst=True)
        self.receipts.create(self.connection, checkfirst=True)
        canonical = {name.casefold(): name for name in self.columns(logical)}
        fields = tuple(canonical.get(name.casefold(), name) for name in columns)
        signature = _digest(sorted(normalized))
        physical = logical
        if (
            entries
            or len(logical.encode("utf-8")) > 63
            or logical.lower().startswith("raw__layout_")
        ):
            physical = "raw__layout_" + _digest([key, signature])[:51]
        official = entries[0].logical if entries else logical
        layout = RawLayout(official, physical, fields)
        _raw_table_definition(self.schema, self._table_name(physical), fields).create(self.connection)
        self.connection.execute(
            self.catalog.insert().values(
                logical=official,
                logical_key=key,
                physical=physical,
                signature=signature,
                fields=list(fields),
            )
        )
        self.layouts.setdefault(key, []).append(layout)
        return layout

    def land(
        self,
        table: str,
        columns: Sequence[str],
        batch_id: int,
        source_system: str,
        ingested_at: datetime,
        rows: Iterable[tuple[tuple[str | None, ...], str]],
        *,
        archive_attempt: str | None = None,
    ) -> None:
        self.land_records(
            table,
            columns,
            batch_id,
            ((source_system, number, ingested_at, values) for values, number in rows),
            archive_attempt=archive_attempt,
        )

    def land_records(
        self,
        table: str,
        columns: Sequence[str],
        batch_id: int,
        records: Iterable[RawRecord],
        *,
        source_digest: str | None = None,
        batch_fields: Sequence[str] | None = None,
        archive_attempt: str | None = None,
    ) -> int:
        layout = self._layout(table, columns)
        relation = self._relation(layout)
        positions = {name.casefold(): index for index, name in enumerate(columns)}
        indices = [positions.get(name.casefold()) for name in layout.columns]
        same_layout = indices == list(range(len(columns)))
        digest_fields = fingerprint_fields(layout.columns)
        target = [
            *TRACE,
            ROW_NUMBER.value,
            FINGERPRINT.value,
            *(_physical_column(name) for name in layout.columns),
        ]
        row_count = 0

        def prepared() -> Iterator[tuple[object, ...]]:
            nonlocal row_count
            for row_id, (source, doc_no, stamp, data) in enumerate(records, start=1):
                row_count = row_id
                values = (
                    data
                    if same_layout
                    else tuple(data[index] if index is not None else None for index in indices)
                )
                yield (
                    _encode(source),
                    _encode(doc_no),
                    batch_id,
                    stamp,
                    row_id,
                    fingerprint(values, digest_fields),
                    *(_encode(value) if value is not None else None for value in values),
                )

        self.copy(relation, target, prepared())
        fields: dict[str, str | list[str]] = {
            "columns": list(columns if batch_fields is None else batch_fields),
            "physical": layout.physical,
        }
        if archive_attempt is not None:
            fields["archive_attempt"] = archive_attempt
        self.connection.execute(
            self.receipts.insert().values(
                logical_key=table.casefold(),
                batch_id=batch_id,
                row_count=row_count,
                source_digest=source_digest,
                fields=fields,
            )
        )
        return row_count

    def receipt(self, table: str, batch_id: int) -> tuple[int, str | None] | None:
        if not self.layouts.get(table.casefold()):
            return None
        cols = self.receipts.c
        result = self.connection.execute(
            sa.select(cols.row_count, cols.source_digest).where(
                cols.logical_key == table.casefold(),
                cols.batch_id == batch_id,
            )
        ).one_or_none()
        return (result.row_count, result.source_digest) if result is not None else None

    def _receipt_fields(self, table: str, batch_id: int) -> Any:
        cols = self.receipts.c
        return self.connection.scalar(
            sa.select(cols.fields).where(
                cols.logical_key == table.casefold(), cols.batch_id == batch_id
            )
        )

    def archive_attempt(self, table: str, batch_id: int) -> str | None:
        if not self.layouts.get(table.casefold()):
            return None
        fields = self._receipt_fields(table, batch_id)
        attempt = fields.get("archive_attempt") if isinstance(fields, dict) else None
        if attempt is not None and (not isinstance(attempt, str) or UUID(attempt).hex != attempt):
            raise ValueError("落仓回执的归档标识不正确")
        return attempt

    def batch_columns(self, table: str, batch_id: int) -> set[str]:
        fields = self._receipt_fields(table, batch_id)
        if fields is None:
            raise ValueError("未找到落仓批次的原始表头")
        if isinstance(fields, dict):
            fields = fields["columns"]
        return {name.casefold() for name in fields}

    def _field(
        self,
        raw: sa.Table,
        actual: dict[str, sa.Column[Any]],
        name: RawColumn,
    ) -> ColumnElement[Any]:
        if isinstance(name, RowWitness):
            return raw.c[name.value]
        if name in TRACE:
            return raw.c[name]
        if (known := actual.get(name.casefold())) is not None:
            return known
        return sa.cast(sa.null(), sa.Text())

    def copy(
        self,
        table: sa.Table,
        names: Sequence[str],
        rows: Iterable[tuple[object, ...]],
    ) -> None:
        if self.postgres:
            driver = cast(psycopg.Connection[Any], self.connection.connection.driver_connection)
            target = sql.Identifier(self.namespace, table.name)
            columns = sql.SQL(", ").join(map(sql.Identifier, names))
            statement = sql.SQL("COPY {} ({}) FROM STDIN").format(target, columns)
            with driver.cursor() as cursor, cursor.copy(statement) as copier:
                for row in rows:
                    copier.write_row(row)
        else:
            for page in batched(rows, 1024):
                self.connection.execute(
                    table.insert(),
                    [dict(zip(names, row, strict=True)) for row in page],
                )

    def _members(
        self,
        column: ColumnElement[Any],
        parameter: str,
        values: Sequence[str | int],
        *,
        text: bool,
        unique: bool = False,
    ) -> ColumnElement[bool]:
        if not values:
            return sa.false()
        if self.postgres:
            array = ARRAY(sa.Text()) if text else ARRAY(sa.BigInteger())
            parameter_value = sa.bindparam(parameter, list(values), unique=unique)
            return column == sa.any_(
                sa.cast(parameter_value, cast(sa.types.TypeEngine[Any], array))
            )
        elements = sa.func.json_each(
            sa.bindparam(parameter, dumps(values), unique=unique),
        ).table_valued("value")
        return column.in_(sa.select(elements.c.value))

    def _batch_layouts(self, table: str, batch_ids: Sequence[int]) -> list[RawLayout]:
        key = table.casefold()
        available = self.layouts.get(key, [])
        if not available and not sa.inspect(self.connection).has_table(
            self.receipts.name,
            schema=self.schema,
        ):
            return []
        cols = self.receipts.c
        wanted: set[str] = set()
        legacy = False
        for fields in self.connection.scalars(
            sa.select(cols.fields).where(
                cols.logical_key == key,
                self._members(cols.batch_id, "layout_batches", batch_ids, text=False),
            )
        ):
            # 早期回执只有表头，需兼容批次在任一物理布局的情况。
            if isinstance(fields, list):
                legacy = True
            else:
                name = fields.get("physical") if isinstance(fields, dict) else None
                if not isinstance(name, str) or not name:
                    raise ValueError("原始批次布局无法核对")
                wanted.add(name)
        if legacy or not wanted <= {layout.physical for layout in available}:
            # 已提交的回执可能晚于本次事务第一次读取目录。
            self._layouts = self._read_layouts()
            available = self.layouts.get(key, [])
        selected = [layout for layout in available if layout.physical in wanted]
        if len(selected) != len(wanted) or (legacy and not available):
            raise ValueError("落仓回执引用的物理布局不存在")
        return available if legacy else selected

    def batch_has_values_outside(
        self,
        table: str,
        batch_id: int,
        columns: Collection[str],
    ) -> bool:
        expected = {name.casefold() for name in columns}
        for layout in self._batch_layouts(table, (batch_id,)):
            raw = self._relation(layout)
            other = (name for name in layout.columns if name.casefold() not in expected)
            for group in batched(other, _SQLITE_COMPOUND_TERMS):
                statement = (
                    sa.select(sa.literal(True))
                    .select_from(raw)
                    .where(
                        raw.c.ingest_batch_id == batch_id,
                        sa.or_(*(raw.c[_physical_column(name)].is_not(None) for name in group)),
                    )
                    .limit(1)
                )
                if self.connection.scalar(statement):
                    return True
        return False

    def quality_projection(
        self,
        table: str,
        columns: Sequence[str],
        batch_ids: Sequence[int],
        *,
        include_fingerprint: bool = False,
        verified_layouts: dict[int, str] | None = None,
    ) -> CTE:
        """建只读 SQL 投影，逻辑列在旧物理布局不存在时以 NULL 补齐。"""
        fields = ("ingest_batch_id", "raw_doc_no", *columns)
        branches = []
        witness = (FINGERPRINT.value,) if include_fingerprint else ()
        selected = (self.layouts.get(table.casefold(), []) if verified_layouts is not None
                    else self._batch_layouts(table, batch_ids) if batch_ids else ())
        for layout in selected:
            members = batch_ids if verified_layouts is None else [
                batch for batch in batch_ids if verified_layouts.get(batch) == layout.physical
            ]
            if not members:
                continue
            relation = self._relation(layout)
            actual = {
                name.casefold(): relation.c[_physical_column(name)] for name in layout.columns
            }
            branches.append(
                sa.select(
                    *(
                        self._field(relation, actual, field).label(self.quality_field(field))
                        for field in fields
                    ),
                    relation.c[ROW_NUMBER.value],
                    *(relation.c[name] for name in witness),
                ).where(
                    self._members(
                        relation.c.ingest_batch_id,
                        "quality_batches",
                        members,
                        text=False,
                        unique=True,
                    )
                ),
            )
        if branches:
            return (branches[0] if len(branches) == 1 else sa.union_all(*branches)).cte()
        return (
            sa.select(
                sa.cast(sa.null(), sa.BigInteger).label("ingest_batch_id"),
                *(
                    sa.cast(sa.null(), sa.Text).label(self.quality_field(field))
                    for field in fields[1:]
                ),
                sa.cast(sa.null(), sa.BigInteger).label(ROW_NUMBER.value),
                *(sa.cast(sa.null(), sa.Text).label(name) for name in witness),
            )
            .where(sa.false())
            .cte()
        )

    @staticmethod
    def quality_field(name: str) -> str:
        return _physical_column(name)

    def rows(
        self,
        table: str,
        columns: Sequence[RawColumn],
        batch_ids: Sequence[int],
        *,
        relation: RawFilter | None = None,
        organization: Sequence[RawFilter] | None = None,
        quality_text: bool = False,
    ) -> Iterator[tuple[object, ...]]:
        if not batch_ids or organization == ():
            return
        layouts = self._batch_layouts(table, batch_ids)
        if not layouts:
            return
        filters = (*((relation,) if relation else ()), *(organization or ()))
        known = {name.casefold() for name in (*TRACE, *self.columns(table))}
        if any(item.field.casefold() not in known for item in filters):
            raise ValueError("原始层过滤字段不存在")
        queries = []
        for layout in layouts:
            raw = self._relation(layout)
            actual = {name.casefold(): raw.c[_physical_column(name)] for name in layout.columns}

            def match(
                item: RawFilter,
                parameter: str,
                relation_table: sa.Table = raw,
                available: dict[str, sa.Column[Any]] = actual,
            ) -> ColumnElement[bool]:
                trim = sa.func.btrim if self.postgres else sa.func.trim
                return self._members(
                    trim(
                        self._field(relation_table, available, item.field),
                        QUALITY_SPACE if quality_text else _SPACE,
                    ),
                    parameter,
                    sorted(_encode(value) for value in item.values),
                    text=True,
                )

            where = [self._members(raw.c.ingest_batch_id, "batch_ids", batch_ids, text=False)]
            if relation is not None:
                where.append(match(relation, "related_keys"))
            if organization is not None:
                where.append(
                    sa.or_(
                        sa.false(),
                        *(match(item, f"scope_{index}") for index, item in enumerate(organization)),
                    )
                )
            selected = [
                self._field(raw, actual, name).label(f"f{index}")
                for index, name in enumerate(columns)
            ]
            queries.append(
                sa.select(
                    *selected,
                    raw.c.ingest_batch_id.label("batch"),
                    raw.c[ROW_NUMBER.value].label("position"),
                )
                .select_from(raw)
                .where(*where)
            )
        groups = (tuple(queries),) if self.postgres else batched(queries, _SQLITE_COMPOUND_TERMS)
        with ExitStack() as stack:
            results = []
            for group in groups:
                query = group[0] if len(group) == 1 else sa.union_all(*group)
                results.append(
                    stack.enter_context(
                        self.connection.execute(query.order_by("batch", "position"))
                    )
                )
            if len(results) == 1:
                while page := results[0].fetchmany(2048):
                    for row in page:
                        yield tuple(_decode(value) for value in row[: len(columns)])
            else:
                # SQLite 限制单条复合查询的分支数，合并有序结果保留全局行次序。
                for row in merge(*results, key=lambda row: (row[-2], row[-1])):
                    yield tuple(_decode(value) for value in row[: len(columns)])
