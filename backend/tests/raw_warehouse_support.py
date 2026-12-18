import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from threading import Event
from time import monotonic

from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.infra.raw_warehouse import RawFilter, RawWorkspace


def backend_pid(db: Session) -> int:
    pid = db.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


def wait_for_blocked_session(factory: sessionmaker[Session], blocker: int) -> None:
    deadline = monotonic() + 5
    with factory() as observer:
        while True:
            blocked = observer.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_stat_activity AS activity
                    WHERE activity.datname = current_database()
                        AND :blocker = ANY(pg_blocking_pids(activity.pid))
                )
            """), {"blocker": blocker})
            observer.rollback()
            if blocked:
                return
            assert monotonic() < deadline
            Event().wait(0.05)


@contextmanager
def raw_at(environment: dict[str, str], workspace: int | str) -> Iterator[RawWorkspace]:
    url = os.environ.get("DATABASE_URL", environment["DATABASE_URL"])
    engine = make_engine(DatabaseSettings(database_url=SecretStr(url)))
    try:
        with engine.connect() as connection:
            yield RawWorkspace(connection, int(workspace))
    finally:
        engine.dispose()


def rows_at(
    raw: RawWorkspace,
    table: str,
    columns: Sequence[str],
    *,
    relation: RawFilter | None = None,
) -> list[tuple]:
    if table.casefold() not in raw.layouts:
        return []
    receipts = raw.receipts.c
    batches = tuple(
        raw.connection.scalars(
            select(receipts.batch_id).where(receipts.logical_key == table.casefold())
        )
    )
    return list(raw.rows(table, columns, batches, relation=relation))
