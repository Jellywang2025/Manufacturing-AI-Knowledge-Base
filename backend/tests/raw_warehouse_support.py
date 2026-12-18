import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.infra.raw_warehouse import RawFilter, RawWorkspace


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
