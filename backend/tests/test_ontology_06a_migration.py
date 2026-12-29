"""AC-02：新对象与指标的迁移不改写存量裁决记录。"""

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from tests.test_knowledge_audit_migration import (
    TIME,
    history_db,  # noqa: F401 - 隔离 SQLite 文件或 PostgreSQL schema
    migrate,
    revisions,
    seed_document,
)

PREVIOUS = "0026_history_panorama_indexes"
REVISION = "0027_ontology_metrics_and_objects"


def test_ontology_migration_preserves_previous_ruling(request: pytest.FixtureRequest) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, PREVIOUS)
        seed_document(db)
        db.execute(sa.text("""
            INSERT INTO ontology_mapping_version (id, workspace_id, created_by, created_at, draft, yaml)
            VALUES (1, 1, 1, :time, '{}', '{}')
        """), {"time": TIME})
        db.execute(sa.text("""
            INSERT INTO ingestion_batch (id, workspace_id, source_system, target_table, row_count, status, created_at)
            VALUES (1, 1, 'ERP', 'raw_shipments', 1, 'completed', :time)
        """), {"time": TIME})
        db.execute(sa.text("""
            INSERT INTO ontology_ruling_card (id, workspace_id, owner_user_id, owner_name, mapping_version_id,
                batch_id, name, request_fingerprint, provenance, comparison)
            VALUES (1, 1, 1, 'actor', 1, 1, '旧发货', 'original', '{}', '[]')
        """))
        db.execute(sa.text("""
            INSERT INTO ontology_ruling_version (id, card_id, version, method, definition, effective_on,
                confirmed_by, confirmed_by_name, confirmed_at)
            VALUES (1, 1, 1, 'shipped_quantity', '发货数量', '2026-12-04', 1, 'actor', :time)
        """), {"time": TIME})
        db.execute(sa.text("""
            INSERT INTO ontology_ruling_snapshot (id, card_id, version_id, business_date, mode, result_key,
                method, definition, value)
            VALUES (1, 1, 1, '2026-12-04', 'published', 'published', 'shipped_quantity', '发货数量', '12')
        """))

    with engine.begin() as db:
        migrate(db, REVISION)
        assert revisions(db) == {REVISION}
        assert {
            "ontology_object", "ontology_object_version", "ontology_form_entry", "ontology_metric_spec",
            "ontology_metric_card", "ontology_metric_version", "ontology_metric_snapshot",
        } <= set(sa.inspect(db).get_table_names())
        assert db.execute(sa.text("SELECT version_id, value FROM ontology_ruling_snapshot")).one() == (1, "12")
        migrate(db, PREVIOUS, downgrade=True)
        assert revisions(db) == {PREVIOUS}
        assert db.scalar(sa.text("SELECT value FROM ontology_ruling_snapshot")) == "12"


def test_ontology_migration_refuses_losing_object_history(request: pytest.FixtureRequest) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, REVISION)
        db.execute(sa.text("INSERT INTO sys_workspace (id, code, name) VALUES (1, 'ac02', '本体验收')"))
        db.execute(sa.text("""
            INSERT INTO ontology_object (workspace_id, code, name, active, version, created_at)
            VALUES (1, 'calibration', '校准记录', TRUE, 1, :time)
        """), {"time": TIME})

    with pytest.raises(RuntimeError, match="本体对象或指标历史"), engine.begin() as db:
        migrate(db, PREVIOUS, downgrade=True)

    with engine.begin() as db:
        assert revisions(db) == {REVISION}
        assert db.scalar(sa.text("SELECT name FROM ontology_object")) == "校准记录"
