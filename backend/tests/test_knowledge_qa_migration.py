"""确认从固定旧头升级会保留扫描校准及旧原件元数据。"""

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from tests.test_knowledge_audit_migration import (
    TIME,
    history_db,  # noqa: F401 - 复用隔离的 SQLite 或 PostgreSQL schema
    migrate,
    revisions,
    seed_document,
)
from tests.test_scan_review_migration import SCAN_TABLES, scan_rows, seed_scan


def test_0010_upgrade_preserves_documents_and_evidence_and_guards_new_history(
    request: pytest.FixtureRequest,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "0010")
        if db.dialect.name == "postgresql":
            # DBA 可预先安装扩展，旧应用 schema 的默认搜索路径仍只包含自身。
            db.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            assert db.scalar(sa.text("SELECT to_regtype('vector')")) is None
        seed_document(db)
        seed_scan(db, SCAN_TABLES)
        originals = db.execute(sa.text("SELECT * FROM kb_document")).all()
        review = scan_rows(db)
        migrate(db, "head")
        assert revisions(db) == {"0011"}
        assert db.execute(sa.text("SELECT * FROM kb_document")).all() == originals
        assert scan_rows(db) == review
        if db.dialect.name == "postgresql":
            assert db.scalar(sa.text("SELECT to_regtype('vector')")) is None
            assert (
                db.scalar(
                    sa.text(
                        "SELECT '[1,0]'::public.vector OPERATOR(public.<=>) '[1,0]'::public.vector"
                    )
                )
                == 0
            )
        history = sa.Table("kb_qa_question", sa.MetaData(), autoload_with=db)
        db.execute(
            history.insert().values(
                space_id=1, asked_by=1, question="问题", answer="历史答复", created_at=TIME
            )
        )

    with pytest.raises(RuntimeError, match="已有问答"), engine.begin() as db:
        migrate(db, "0010", downgrade=True)
    with engine.begin() as db:
        assert revisions(db) == {"0011"}
        assert db.scalar(sa.text("SELECT answer FROM kb_qa_question")) == "历史答复"
        assert scan_rows(db) == review
