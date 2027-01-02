"""用真实原仓读取作为同步点，记录两个 PostgreSQL 事务的锁与快照。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from sqlalchemy import event, text
from sqlalchemy.engine import Connection, Engine


@contextmanager
def during_read(
    engine: Engine,
    schema: str,
    write: Callable[[Connection], int],
    *,
    physical: str = "raw_sales_orders",
    before_page: bool = False,
) -> Iterator[None]:
    # 原仓 _raw_table_definition 对实表名显式 quote=True，按真实 PG 方言构造同一标识。
    names = engine.dialect.identifier_preparer
    relation = f"{names.quote_schema(schema)}.{names.quote_identifier(physical)}"
    verified: Connection | None = None
    committed = False

    def commit_change(reader: Connection) -> None:
        nonlocal committed
        pid, isolation, snapshot = reader.exec_driver_sql(
            "SELECT pg_backend_pid(),current_setting('transaction_isolation'),pg_current_snapshot()"
        ).one()
        with engine.begin() as writer:
            writer.exec_driver_sql("SET LOCAL lock_timeout='750ms'")
            other = writer.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            assert other != pid and isolation == "repeatable read"
            assert write(writer) == 1
            locks = writer.execute(text("""
                SELECT pid, mode FROM pg_locks WHERE pid IN (:reader, :writer)
                AND relation=to_regclass(:physical) AND granted ORDER BY pid, mode
            """), {"reader": pid, "writer": other, "physical": relation}).all()
            print(f"reader={pid} writer={other} snapshot={snapshot} isolation={isolation} "
                  f"relation={relation} locks={locks}")
            assert (pid, "AccessShareLock") in locks
        committed = True

    def after(reader: Connection, _cursor, sql: str, *_args) -> None:
        nonlocal verified
        statement = " ".join(sql.lower().split())
        if verified is not None or "count(distinct " not in statement or f"from {relation.lower()} " not in statement:
            return
        verified = reader
        if not before_page:
            commit_change(reader)

    def before(reader: Connection, _cursor, sql: str, *_args) -> None:
        statement = " ".join(sql.lower().split())
        if "join external_step " not in statement or "external_run" not in statement:
            return
        # 取页语句已组装完毕。先提交另一连接的更正，再把本页 SQL 发给 PG。
        assert verified is reader and not committed
        commit_change(reader)

    event.listen(engine, "after_cursor_execute", after)
    if before_page:
        event.listen(engine, "before_cursor_execute", before)
    try:
        yield
    finally:
        if before_page:
            event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    assert verified is not None and committed
