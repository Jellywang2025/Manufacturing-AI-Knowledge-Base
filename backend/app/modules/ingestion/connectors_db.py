import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic

import psycopg
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from app.core.config import Settings
from app.modules.ingestion.schemas import DbType

MAX_ROWS = 100_000
_TOKEN = re.compile(
    r"\s+|--|/\*|\*/|'(?:''|[^'\\])*'|\"(?:\"\"|[^\"\\])*\"|\w+|[(),.;+*/%<>=!~|&#^:@?-]"
)
_BLOCKED_WORDS = frozenset(
    [
        "alter",
        "analyze",
        "attach",
        "begin",
        "call",
        "checkpoint",
        "cluster",
        "comment",
        "commit",
        "copy",
        "create",
        "delete",
        "detach",
        "do",
        "drop",
        "execute",
        "grant",
        "insert",
        "into",
        "load",
        "lock",
        "merge",
        "notify",
        "pragma",
        "prepare",
        "reindex",
        "release",
        "replace",
        "reset",
        "revoke",
        "rollback",
        "savepoint",
        "set",
        "truncate",
        "update",
        "vacuum",
    ]
)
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
        "to_char",
        "total",
        "trim",
        "typeof",
        "upper",
    ]
)
_PAREN_SYNTAX = frozenset(
    [
        "all",
        "and",
        "any",
        "as",
        "by",
        "case",
        "distinct",
        "else",
        "except",
        "exists",
        "filter",
        "from",
        "group",
        "having",
        "in",
        "intersect",
        "join",
        "not",
        "on",
        "or",
        "order",
        "over",
        "partition",
        "recursive",
        "select",
        "some",
        "then",
        "union",
        "values",
        "when",
        "where",
        "with",
    ]
)
_TYPE_NAMES = frozenset({"char", "decimal", "numeric", "timestamp", "varchar"})
_QUERY_ERROR = "请输入一条 SELECT 或 WITH … SELECT 只读查询，不含注释和写入操作"


class SourceInputError(ValueError):
    pass


def _query_tokens(sql: str) -> list[str]:
    symbols: list[str] = []
    pos = 0
    while pos < len(sql):
        match = _TOKEN.match(sql, pos)
        if not match or match[0] in {"--", "/*", "*/"}:
            raise SourceInputError(_QUERY_ERROR)
        word = match[0]
        pos = match.end()
        if not word.isspace():
            symbols.append(word if word[0] in {"'", '"'} else word.lower())
    return symbols


def readonly_query(value: str) -> str:
    sql = value.strip()
    tokens = _query_tokens(sql)
    if tokens and tokens[-1] == ";":
        tokens.pop()
        sql = sql[:-1].rstrip()
    if not tokens or tokens[0] not in {"select", "with"}:
        raise SourceInputError(_QUERY_ERROR)
    if ";" in tokens:
        raise SourceInputError(_QUERY_ERROR)

    depth = 0
    outer_select = False
    cte_headers: set[int] = set()
    for index, token in enumerate(tokens):
        if token in _BLOCKED_WORDS and (
            token != "replace" or tokens[index + 1 : index + 2] != ["("]
        ):
            raise SourceInputError(_QUERY_ERROR)
        if token == "(":
            _check_parenthesis(tokens, index, cte_header=depth in cte_headers)
            depth += 1
        elif token == ")":
            cte_headers.discard(depth)
            depth -= 1
            if depth < 0:
                raise SourceInputError(_QUERY_ERROR)
        elif token == "with" and (index == 0 or tokens[index - 1] == "("):
            # 每层 WITH 只允许在该层主查询开始前声明 CTE 列。
            cte_headers.add(depth)
        elif token == "select":
            cte_headers.discard(depth)
            outer_select |= depth == 0
    if depth or not outer_select:
        raise SourceInputError(_QUERY_ERROR)
    return sql


def _check_parenthesis(tokens: list[str], index: int, *, cte_header: bool) -> None:
    previous = tokens[index - 1]
    qualified = index >= 2 and tokens[index - 2] == "."
    if qualified and tokens[index - 3 : index - 2] != ["pg_catalog"]:
        raise SourceInputError(_QUERY_ERROR)
    if not qualified and (
        previous in _PAREN_SYNTAX or (not previous.isidentifier() and not previous.startswith('"'))
    ):
        return
    name = previous.strip('"').lower()
    if name in _READ_FUNCTIONS | _TYPE_NAMES:
        return
    if cte_header and index >= 2 and tokens[index - 2] in {"with", "recursive", ","}:
        # WITH orders(id) AS (...) 中的括号声明列名。
        end = next((i for i in range(index + 1, len(tokens)) if tokens[i] in {"(", ")"}), -1)
        if (
            end > index + 1
            and tokens[end : end + 3] == [")", "as", "("]
            and all(
                part == "," or part.isidentifier() or part.startswith('"')
                for part in tokens[index + 1 : end]
            )
        ):
            return
    raise SourceInputError(_QUERY_ERROR)


def connection_url(db_type: DbType, uri: str, supplied_password: str = "") -> tuple[URL, str]:
    try:
        url = make_url(uri.strip())
        password = supplied_password or url.password or ""
        if db_type == "sqlite":
            if not (
                url.drivername in {"sqlite", "sqlite+pysqlite"}
                and url.database
                and Path(url.database).is_absolute()
                and not (url.host or url.username or url.password or url.port or url.query)
            ):
                raise ValueError
        elif not (
            url.drivername in {"postgresql", "postgresql+psycopg"}
            and url.username
            and url.database
            and url.host
            and re.fullmatch(r"[\w.:%-]+", url.host)
            and (url.port is None or 1 <= url.port <= 65_535)
            and set(url.query) <= {"sslmode"}
            and url.query.get("sslmode", "prefer")
            in {"disable", "prefer", "require", "verify-ca", "verify-full"}
        ):
            raise ValueError
        if len(password) > 256 or "\x00" in uri or "\x00" in password:
            raise ValueError
    except (ArgumentError, ValueError):
        raise SourceInputError(
            "请检查数据库类型和连接地址，SQLite 须使用源库文件的绝对路径"
        ) from None
    return url._replace(password=None), password


def sqlite_source_path(
    settings: Settings, url: URL, workspace_id: int, *, allow_local_fixture: bool = False
) -> Path:
    assert url.database is not None
    try:
        path = Path(url.database).resolve(strict=True)
        source_root = settings.duckdb_data_dir.resolve().parent / "sources" / str(workspace_id)
        metadata = make_url(settings.database_url.get_secret_value())
        if metadata.get_backend_name() == "sqlite" and metadata.database not in {
            None,
            "",
            ":memory:",
        }:
            system_db = Path(str(metadata.database)).resolve()
            if system_db.exists() and os.path.samefile(path, system_db):
                raise ValueError
            if allow_local_fixture and path.parent == system_db.parent and path.is_file():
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


def sqlite_rows(path: Path, query: str) -> tuple[list[str], list[tuple[object, ...]]]:
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA trusted_schema = OFF")
            db.set_authorizer(_sqlite_authorizer)
            deadline = monotonic() + 30
            db.set_progress_handler(lambda: int(monotonic() > deadline), 10_000)
            cursor = db.execute(query)
            columns = [entry[0] for entry in cursor.description or ()]
            rows = cursor.fetchmany(MAX_ROWS + 1)
            return columns, rows
    except sqlite3.Error:
        raise SourceInputError("无法执行只读查询，请检查源库、表名和字段") from None


def fetch_rows(
    settings: Settings,
    workspace_id: int,
    db_type: DbType,
    uri: str,
    password: str,
    sql: str,
    *,
    allow_local_fixture: bool = False,
) -> tuple[list[str], list[tuple[object, ...]]]:
    query = readonly_query(sql)
    url, password = connection_url(db_type, uri, password)
    if db_type == "sqlite":
        path = sqlite_source_path(
            settings, url, workspace_id, allow_local_fixture=allow_local_fixture
        )
        return sqlite_rows(path, query)
    sslmode = url.query.get("sslmode", "prefer")
    assert isinstance(sslmode, str)
    try:
        with (
            psycopg.connect(
                host=url.host,
                port=url.port or 5432,
                dbname=url.database,
                user=url.username,
                password=password,
                sslmode=sslmode,
                connect_timeout=10,
                client_encoding="UTF8",
                options="-c default_transaction_read_only=on -c statement_timeout=30000 -c standard_conforming_strings=on",
            ) as db,
            db.cursor(name="ingestion_readonly") as cursor,
        ):
            cursor.execute(query.encode("utf-8"))
            rows = cursor.fetchmany(MAX_ROWS + 1)
            columns = [entry.name for entry in cursor.description or ()]
            return columns, rows
    except (psycopg.Error, ValueError):
        raise SourceInputError("无法执行只读查询，请检查连接、只读权限、表名和字段") from None
