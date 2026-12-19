"""确认从固定旧头升级会保留扫描校准及旧原件元数据。"""

import pytest
import sqlalchemy as sa
from sqlalchemy import Engine

from tests.test_knowledge_audit_migration import (
    TIME,
    assert_current_head,
    history_db,  # noqa: F401 - 复用隔离的 SQLite 或 PostgreSQL schema
    migrate,
    seed_document,
)
from tests.test_scan_review_migration import JOB, SCAN_TABLES, scan_rows, seed_scan


def test_0010_upgrade_preserves_documents_and_evidence_and_guards_new_history(
    request: pytest.FixtureRequest,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        if db.dialect.name == "postgresql":
            # 0001 会在缺扩展时就地安装。先复现 DBA 在 public 预装扩展的部署。
            db.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        migrate(db, "0010")
        if db.dialect.name == "postgresql":
            assert db.scalar(sa.text("SELECT to_regtype('vector')")) is None
        seed_document(db)
        seed_scan(db, SCAN_TABLES)
        originals = db.execute(sa.text("SELECT * FROM kb_document")).mappings().all()
        review = scan_rows(db)
        migrate(db, "head")
        assert_current_head(db)
        assert db.execute(sa.text("SELECT * FROM kb_document")).mappings().all() == [
            dict(row) | {"deleted_at": None, "superseded_by_id": None, "superseded_from_status": None}
            for row in originals
        ]
        # 已完成的识别属于历史记录，不应在升级时重新入队。
        review[JOB][0].update(
            worker_task_id=None, progress_attempt=0, current_page=0, total_pages=0,
            critical_pending=0, noncritical_released=0,
        )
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
        assert_current_head(db)
        assert db.scalar(sa.text("SELECT answer FROM kb_qa_question")) == "历史答复"
        assert scan_rows(db) == review


@pytest.mark.parametrize("legacy_status", ["QUEUED", "PROCESSING"])
def test_worker_upgrade_requeues_unfinished_recognition_and_preserves_pages(
    request: pytest.FixtureRequest, legacy_status: str,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "0020_merge_org_upload")
        seed_document(db)
        seed_scan(db, (JOB,))
        db.execute(sa.text("UPDATE kb_recognition_job SET status=:status, force_ocr=true"),
                   {"status": legacy_status})
        migrate(db, "head")
        job = scan_rows(db)[JOB][0]
        assert job["status"] == "QUEUED"
        assert job["force_ocr"] is True and job["pages"] == [{"page_no": 1}]
        table = sa.Table("worker_task", sa.MetaData(), autoload_with=db)
        task = db.execute(sa.select(table)).mappings().one()
        assert task["id"] == job["worker_task_id"]
        assert (task["kind"], task["workspace_id"], task["attempt"]) == ("recognize", 1, 0)
        assert task["payload"] == {"document_id": 1}
    with pytest.raises(RuntimeError, match="Worker 队列"), engine.begin() as db:
        migrate(db, "0020_merge_org_upload", downgrade=True)
