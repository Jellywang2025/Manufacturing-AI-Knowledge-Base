import os
import re
import socket
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

import sqlglot
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Connection, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.pool import NullPool
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.expressions.dml import DML

from app.core.config import Settings
from app.modules.ingestion.schemas import DbType

MAX_ROWS = 100_000
_DRIVERS = {
    "postgresql": "postgresql+psycopg",
    "sqlite": "sqlite+pysqlite",
    "mssql": "mssql+pymssql",
    "mysql": "mysql+pymysql",
    "oracle": "oracle+oracledb",
}
_DIALECTS = {
    "postgresql": "postgres",
    "sqlite": "sqlite",
    "mssql": "tsql",
    "mysql": "mysql",
    "oracle": "oracle",
}
_READ_FUNCTIONS = frozenset(
    [
        "abs",
        "array_agg",
        "avg",
        "btrim",
        "cast",
        "ceil",
        "ceiling",
        "char_length",
        "coalesce",
        "concat",
        "count",
        "current_date",
        "current_timestamp",
        "date",
        "date_part",
        "date_trunc",
        "datetime",
        "dense_rank",
        "extract",
        "first_value",
        "floor",
        "format",
        "greatest",
        "group_concat",
        "hex",
        "ifnull",
        "instr",
        "json_array_length",
        "json_extract",
        "julianday",
        "lag",
        "last_value",
        "lead",
        "least",
        "left",
        "length",
        "lower",
        "ltrim",
        "max",
        "min",
        "now",
        "nullif",
        "rank",
        "replace",
        "right",
        "round",
        "row_number",
        "rtrim",
        "strftime",
        "string_agg",
        "substr",
        "substring",
        "sum",
        "time_to_str",
        "timestamp_trunc",
        "total",
        "trim",
        "typeof",
        "upper",
    ]
)
_QUERY_ERROR = "请输入一条 SELECT 或 WITH … SELECT 只读查询，不含注释和写入操作"
_CONNECTION_ERROR = "请检查数据库类型和连接地址，SQLite 须使用源库文件的绝对路径"
_QUERY_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except)
_EFFECTS = (
    DML,
    exp.DDL,
    exp.Command,
    exp.Into,
    exp.Lock,
    exp.Parameter,
    exp.Placeholder,
    exp.WithTableHint,
    exp.SessionParameter,
    exp.PropertyEQ,
    exp.NextValueFor,
)


class SourceInputError(ValueError):
    pass


def readonly_query(value: str, db_type: DbType = "postgresql") -> str:
    dialect = _DIALECTS.get(db_type)
    if dialect is None:
        raise SourceInputError(_QUERY_ERROR)
    try:
        statements = sqlglot.parse(value.strip(), read=dialect)
        if len(statements) != 1 or not isinstance(tree := statements[0], _QUERY_TYPES):
            raise SourceInputError(_QUERY_ERROR)
        for node in tree.walk():
            if node.comments or isinstance(node, _EFFECTS):
                raise SourceInputError(_QUERY_ERROR)
            if isinstance(node, exp.Table) and (
                not isinstance(node.this, exp.Identifier) or node.catalog
            ):
                raise SourceInputError(_QUERY_ERROR)
            if isinstance(node, exp.Func):
                name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
                if name.lower() not in _READ_FUNCTIONS:
                    raise SourceInputError(_QUERY_ERROR)
                if isinstance(node.parent, exp.Dot) and (
                    db_type != "postgresql"
                    or node.parent.this.name != "pg_catalog"
                    or not isinstance(node.parent.this, exp.Identifier)
                ):
                    raise SourceInputError(_QUERY_ERROR)
        return tree.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError):
        raise SourceInputError(_QUERY_ERROR) from None


def connection_url(db_type: DbType, uri: str, supplied_password: str = "") -> tuple[URL, str]:
    try:
        driver = _DRIVERS[db_type]
        url = make_url(uri.strip())
        password = supplied_password or url.password or ""
        if url.drivername not in {db_type, driver}:
            raise ValueError
        if db_type == "sqlite":
            if not (
                url.database
                and Path(url.database).is_absolute()
                and not (url.host or url.username or url.password or url.port or url.query)
            ):
                raise ValueError
        else:
            if not (
                url.username
                and url.host
                and re.fullmatch(r"[\w.:%-]+", url.host)
                and (url.port is None or 1 <= url.port <= 65_535)
            ):
                raise ValueError
            if db_type == "postgresql":
                if set(url.query) - {"sslmode"} or url.query.get("sslmode", "prefer") not in {
                    "disable",
                    "prefer",
                    "require",
                    "verify-ca",
                    "verify-full",
                }:
                    raise ValueError
            elif db_type == "oracle":
                service = url.query.get("service_name", "")
                if set(url.query) - {"service_name"} or bool(url.database) == bool(service):
                    raise ValueError
                if not isinstance(service, str) or (
                    service and not re.fullmatch(r"[\w.-]+", service)
                ):
                    raise ValueError
            elif url.query:
                raise ValueError
            if not url.database and db_type != "oracle":
                raise ValueError
        if len(password) > 256 or any(char in uri + password for char in "\x00\r\n"):
            raise ValueError
    except (ArgumentError, KeyError, ValueError):
        raise SourceInputError(_CONNECTION_ERROR) from None
    return URL.create(
        url.drivername if db_type in {"postgresql", "sqlite"} else driver,
        username=url.username,
        host=url.host,
        port=url.port,
        database=url.database,
        query=url.query,
    ), password


def sqlite_source_path(
    settings: Settings,
    url: URL,
    workspace_id: int,
    *,
    allow_local_fixture: bool = False,
) -> Path:
    assert url.database is not None
    try:
        path = Path(url.database).resolve(strict=True)
        source_dir = settings.ingestion_source_dir or settings.storage_local_root.parent / "sources"
        source_root = source_dir.resolve() / str(workspace_id)
        metadata = make_url(settings.database_url.get_secret_value())
        if metadata.get_backend_name() == "sqlite" and metadata.database not in {
            None,
            "",
            ":memory:",
        }:
            system_db = Path(str(metadata.database)).resolve()
            if system_db.exists() and os.path.samefile(path, system_db):
                raise ValueError
            if (
                allow_local_fixture
                and path.parent == system_db.parent
                and path.suffix.lower() in {".sqlite", ".sqlite3", ".db"}
                and path.is_file()
            ):
                return path
        if not path.is_relative_to(source_root) or not path.is_file():
            raise ValueError
        return path
    except (OSError, ValueError):
        raise SourceInputError("无法打开当前工作空间的 SQLite 源库，请检查文件路径") from None


def _sqlite_authorizer(
    action: int,
    _arg: str | None,
    function: str | None,
    _db: str | None,
    _trigger: str | None,
) -> int:
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE} or (
        action == sqlite3.SQLITE_FUNCTION and function in _READ_FUNCTIONS
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _connect_options(db_type: DbType) -> dict[str, object]:
    match db_type:
        case "postgresql":
            return {
                "connect_timeout": 10,
                "client_encoding": "UTF8",
                "options": "-c default_transaction_read_only=on -c statement_timeout=30000 "
                "-c standard_conforming_strings=on -c search_path=pg_catalog,public",
            }
        case "mssql":
            return {"timeout": 30, "login_timeout": 10, "read_only": True}
        case "mysql":
            return {"connect_timeout": 10, "read_timeout": 30, "write_timeout": 30}
        case "oracle":
            return {"tcp_connect_timeout": 10}
        case _:
            return {}


@contextmanager
def _source_connection(db_type: DbType, url: URL, sqlite_path: Path | None) -> Iterator[Connection]:
    options = _connect_options(db_type)
    if sqlite_path is not None:
        sqlite_uri = f"{sqlite_path.as_uri()}?mode=ro"
        engine = create_engine(
            URL.create(_DRIVERS["sqlite"]),
            poolclass=NullPool,
            creator=lambda: sqlite3.connect(sqlite_uri, uri=True),
        )

        @event.listens_for(engine, "connect")
        def setup_sqlite(db: sqlite3.Connection, _record: object) -> None:
            db.execute("PRAGMA query_only = ON").close()
            db.execute("PRAGMA trusted_schema = OFF").close()
            db.set_authorizer(_sqlite_authorizer)
            deadline = monotonic() + 30
            db.set_progress_handler(lambda: int(monotonic() > deadline), 10_000)
    else:
        engine = create_engine(url, poolclass=NullPool, connect_args=options, hide_parameters=True)
    try:
        with engine.connect() as connection:
            if db_type == "mysql":
                connection.exec_driver_sql("START TRANSACTION READ ONLY").close()
            elif db_type == "oracle":
                driver = connection.connection.driver_connection
                if driver is None:
                    raise SourceInputError(_CONNECTION_ERROR)
                driver.call_timeout = 30_000
                connection.exec_driver_sql("SET TRANSACTION READ ONLY").close()
            elif db_type == "postgresql":
                connection.exec_driver_sql("SET TRANSACTION READ ONLY").close()
            # SQL Server 的账号须在源库授予只读权限，由方言 AST 再做应用侧限制。
            yield connection
    finally:
        engine.dispose()


def _read(
    connection: Connection,
    query: str,
    *,
    streaming: bool = False,
    driver_keys: bool = False,
) -> tuple[list[str], list[tuple[object, ...]]]:
    if streaming:
        connection = connection.execution_options(stream_results=True)
    with connection.exec_driver_sql(query, execution_options={"no_parameters": True}) as result:
        cursor = result.cursor
        if driver_keys:
            if cursor is None or cursor.description is None:
                raise SourceInputError("无法读取源查询的列名")
            columns = [entry[0] for entry in cursor.description]
        else:
            columns = list(result.keys())
        rows = [tuple(row) for row in result.fetchmany(MAX_ROWS + 1)]
    if len(rows) > MAX_ROWS:
        raise SourceInputError("单批最多处理 100,000 行，请分批落仓")
    return columns, rows


def sqlite_rows(path: Path, query: str) -> tuple[list[str], list[tuple[object, ...]]]:
    try:
        checked = readonly_query(query, "sqlite")
        with _source_connection("sqlite", URL.create(_DRIVERS["sqlite"]), path) as db:
            return _read(db, checked)
    except (SQLAlchemyError, ValueError):
        raise SourceInputError("无法执行只读查询，请检查源库、表名和字段") from None


def fetch_rows(
    settings: Settings,
    workspace_id: int,
    db_type: DbType,
    uri: str,
    password: str,
    sql: str | None,
    *,
    allow_local_fixture: bool = False,
) -> tuple[list[str], list[tuple[object, ...]]]:
    if sql is None:
        raise SourceInputError(_QUERY_ERROR)
    return _fetch(
        settings,
        workspace_id,
        db_type,
        uri,
        password,
        readonly_query(sql, db_type),
        allow_local_fixture=allow_local_fixture,
    )


@dataclass(frozen=True)
class IntegerCursor:
    column: str
    watermark: int


def incremental_query(
    value: str,
    db_type: DbType,
    field: str,
    after: IntegerCursor | None,
    through: IntegerCursor | None = None,
    *,
    empty: bool = False,
) -> str:
    query = readonly_query(value, db_type)
    dialect = _DIALECTS[db_type]
    ast = sqlglot.parse_one(query, read=dialect)
    if (
        not isinstance(ast, _QUERY_TYPES)
        or not field.isidentifier()
        or any(ast.args.get(key) is not None for key in ("limit", "offset"))
    ):
        raise SourceInputError("关系库增量须使用不带分页的查询和明确的递增整数列")
    # SQL Server 的 WITH 只能放在查询最外层，提取后再构建只读过滤。
    with_clause = ast.args.get("with_")
    ast.set("with_", None)
    ast.set("order", None)
    wrapper = exp.select("*").from_(
        exp.Subquery(
            this=ast,
            alias=exp.TableAlias(
                this=exp.to_identifier("source_rows"),
            ),
        )
    )
    wrapper.set("with_", with_clause)
    if after is not None:
        wrapper = wrapper.where(
            exp.GT(
                this=exp.Column(
                    this=exp.to_identifier(after.column, quoted=True),
                    table=exp.to_identifier("source_rows"),
                ),
                expression=exp.Literal.number(after.watermark),
            )
        )
    if through is not None:
        wrapper = wrapper.where(
            exp.LTE(
                this=exp.Column(
                    this=exp.to_identifier(through.column, quoted=True),
                    table=exp.to_identifier("source_rows"),
                ),
                expression=exp.Literal.number(through.watermark),
            )
        )
    if empty:
        wrapper = wrapper.where(
            exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(0))
        )
    return wrapper.sql(dialect=dialect, unsupported_level=ErrorLevel.RAISE)


def fetch_increment(
    settings: Settings,
    workspace: int,
    db_type: DbType,
    uri: str,
    password: str,
    query: str,
    field: str,
    after: IntegerCursor | None,
    *,
    allow_local_fixture: bool,
    through: IntegerCursor | None = None,
    empty: bool = False,
) -> tuple[tuple[list[str], list[tuple[object, ...]]], IntegerCursor | None]:
    grid = _fetch(
        settings,
        workspace,
        db_type,
        uri,
        password,
        incremental_query(query, db_type, field, after, through, empty=empty),
        allow_local_fixture=allow_local_fixture,
        driver_keys=db_type == "oracle",
    )
    columns, rows = grid
    slots = [index for index, name in enumerate(columns) if name.casefold() == field.casefold()]
    if len(slots) != 1:
        raise SourceInputError("查询结果须包含一个指定的递增整数列")
    seen: set[int] = set()
    for row in rows:
        key = row[slots[0]]
        if (
            type(key) is not int
            or not -(2**63) <= key < 2**63
            or key in seen
            or (after is not None and key <= after.watermark)
            or (through is not None and key > through.watermark)
        ):
            raise SourceInputError("关系库增量列须为唯一且递增的整数")
        seen.add(key)
    return grid, IntegerCursor(columns[slots[0]], max(seen)) if seen else after


def test_connection(
    settings: Settings,
    workspace_id: int,
    db_type: DbType,
    uri: str,
    password: str,
    *,
    allow_local_fixture: bool = False,
) -> None:
    probe = "SELECT 1 FROM DUAL" if db_type == "oracle" else "SELECT 1"
    _fetch(
        settings,
        workspace_id,
        db_type,
        uri,
        password,
        probe,
        allow_local_fixture=allow_local_fixture,
    )


def _fetch(
    settings: Settings,
    workspace_id: int,
    db_type: DbType,
    uri: str,
    password: str,
    query: str,
    *,
    allow_local_fixture: bool,
    driver_keys: bool = False,
) -> tuple[list[str], list[tuple[object, ...]]]:
    url, password = connection_url(db_type, uri, password)
    path = None
    if db_type == "sqlite":
        path = sqlite_source_path(
            settings, url, workspace_id, allow_local_fixture=allow_local_fixture
        )
    if db_type == "postgresql":
        metadata = make_url(settings.database_url.get_secret_value())
        if metadata.get_backend_name() == "postgresql" and _same_database(url, metadata):
            raise SourceInputError("只读源库须与应用数据库分开")
    try:
        with _source_connection(
            db_type,
            url.set(drivername=_DRIVERS[db_type], password=password),
            path,
        ) as db:
            return _read(
                db, query, streaming=db_type in {"postgresql", "mysql"}, driver_keys=driver_keys
            )
    except (SQLAlchemyError, OSError, ValueError) as exc:
        if isinstance(exc, SourceInputError):
            raise
        message = "无法执行只读查询，请检查连接、只读权限、表名和字段"
        if path is not None:
            message = "无法执行只读查询，请检查源库、表名和字段"
        raise SourceInputError(message) from None


def _same_database(source: URL, metadata: URL) -> bool:
    if source.database != metadata.database or (source.port or 5432) != (metadata.port or 5432):
        return False
    external = source.host or "localhost"
    application = metadata.host or "localhost"
    if external.casefold() == application.casefold():
        return True
    try:
        return bool(
            {item[4][0] for item in socket.getaddrinfo(external, None)}
            & {item[4][0] for item in socket.getaddrinfo(application, None)}
        )
    except OSError:
        return False
