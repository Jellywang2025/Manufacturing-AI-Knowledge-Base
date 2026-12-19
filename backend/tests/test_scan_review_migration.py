"""验证扫描历史保护在 SQLite 与 PostgreSQL 上连同修订号一起生效。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.sql.elements import ClauseElement

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from tests.test_knowledge_audit_migration import (
    TIME,
    assert_current_head,
    history_db,  # noqa: F401 - 复用隔离的文件 SQLite 或 PostgreSQL schema
    migrate,
    revisions,
    seed_document,
)

SCAN_TABLES = (
    "kb_recognition_job",
    "kb_formal_evidence",
    "kb_review_fact",
    "kb_calibration_log",
)
JOB, EVIDENCE, FACT, LOG = SCAN_TABLES


def scan_rows(db: Connection) -> dict[str, list[dict[str, Any]]]:
    result = {}
    for name in SCAN_TABLES:
        table = sa.Table(name, sa.MetaData(), autoload_with=db)
        result[name] = [
            dict(row)
            for row in db.execute(sa.select(table).order_by(*table.primary_key.columns)).mappings()
        ]
    return result


def insert(db: Connection, name: str, **values: Any) -> None:
    table = sa.Table(name, sa.MetaData(), autoload_with=db)
    db.execute(table.insert().values(document_id=1, **values))


def seed_scan(db: Connection, tables: tuple[str, ...]) -> None:
    if JOB in tables:
        insert(db, JOB, status="READY", force_ocr=False, pages=[{"page_no": 1}])
    if EVIDENCE in tables:
        insert(db, EVIDENCE, id=1, field="contract_total", data={"value": "780000"})
        insert(db, EVIDENCE, id=2, field="contract_total", data={"value": "180000"})
    if FACT in tables:
        insert(
            db,
            FACT,
            id=1,
            field="contract_total",
            data={"value": "180000"},
            revision=2,
            manual=True,
            active=True,
            current_evidence_id=2 if EVIDENCE in tables else None,
        )
    if LOG in tables:
        insert(
            db,
            LOG,
            id=1,
            operation_id="fixture-review",
            actor_id=1,
            field="contract_total",
            created_at=TIME,
            data={
                "old_value": "780000",
                "new_value": "180000",
                "old_evidence_id": 1,
                "new_evidence_id": 2,
            },
        )


@pytest.mark.parametrize(
    "tables",
    [(name,) for name in SCAN_TABLES] + [SCAN_TABLES],
    ids=[*SCAN_TABLES, "whole-history"],
)
def test_scan_history_refuses_destructive_downgrade(
    request: pytest.FixtureRequest, tables: tuple[str, ...]
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "head")
        seed_document(db)
        seed_scan(db, tables)
        before = scan_rows(db)
        assert_current_head(db)
        assert not db.execute(sa.text("SELECT 1 FROM ontology_ruling_card")).first()

    with pytest.raises(RuntimeError, match="扫描复核历史"), engine.begin() as db:
        migrate(db, "0008", downgrade=True)

    with engine.begin() as db:
        assert_current_head(db)
        assert scan_rows(db) == before
        if tables == SCAN_TABLES:
            assert [row["data"]["value"] for row in before[EVIDENCE]] == ["780000", "180000"]
            assert before[FACT][0]["current_evidence_id"] == 2
            assert before[LOG][0]["data"] == {
                "old_value": "780000",
                "new_value": "180000",
                "old_evidence_id": 1,
                "new_evidence_id": 2,
            }


def test_empty_scan_tables_downgrade_and_upgrade(request: pytest.FixtureRequest) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "head")
        migrate(db, "0008", downgrade=True)
        assert revisions(db) == {"0008"}
        assert not set(SCAN_TABLES).intersection(sa.inspect(db).get_table_names())
        migrate(db, "head")
        assert_current_head(db)
        assert scan_rows(db) == {name: [] for name in SCAN_TABLES}


def test_scan_downgrade_excludes_writers_between_check_and_drop(
    request: pytest.FixtureRequest,
) -> None:
    # 从单支线开始，避免合流版本记录先写入 SQLite 后替扫描支线取得写锁。
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "0009_scan_review")
        seed_document(db)

    dropping, release = Event(), Event()

    def pause_drop(_conn: Connection, clause: ClauseElement, *_args: object) -> None:
        if isinstance(clause, sa.schema.DropTable) and clause.element.name == LOG:
            dropping.set()
            assert release.wait(15)

    def rollback() -> None:
        with engine.begin() as db:
            migrate(db, "0008", downgrade=True)

    contender = make_engine(
        DatabaseSettings(database_url=SecretStr(engine.url.render_as_string(hide_password=False)))
    )
    event.listen(engine, "before_execute", pause_drop)
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            migration = workers.submit(rollback)
            try:
                assert dropping.wait(10)
                with pytest.raises(OperationalError) as blocked, contender.begin() as db:
                    if db.dialect.name == "sqlite":
                        db.exec_driver_sql("PRAGMA busy_timeout = 100")
                    else:
                        db.exec_driver_sql("SET LOCAL lock_timeout = '150ms'")
                    seed_scan(db, (JOB,))
                if contender.dialect.name == "sqlite":
                    assert "locked" in str(blocked.value.orig)
                else:
                    assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"
            finally:
                release.set()
            migration.result(10)
    finally:
        event.remove(engine, "before_execute", pause_drop)
        contender.dispose()
    with engine.begin() as db:
        assert revisions(db) == {"0008"}


@pytest.mark.slow
def test_postgres_downgrade_refuses_snapshot_older_than_committed_scan_history(
    request: pytest.FixtureRequest,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    if engine.dialect.name != "postgresql":
        pytest.skip("需 PostgreSQL 的可重复读旧快照")
    with engine.begin() as db:
        # 固定扫描分支行为，避免下游迁移自己的隔离检查掩盖这一条断言。
        migrate(db, "0010")
        seed_document(db)

    with (
        pytest.raises(RuntimeError, match="读已提交"),
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale,
        stale.begin(),
    ):
        assert scan_rows(stale)[JOB] == []
        with engine.begin() as writer:
            seed_scan(writer, (JOB,))
        migrate(stale, "0008", downgrade=True)

    with engine.begin() as db:
        assert revisions(db) == {"0010"}
        assert scan_rows(db)[JOB][0]["pages"] == [{"page_no": 1}]
