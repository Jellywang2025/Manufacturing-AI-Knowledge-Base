import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests.test_knowledge_audit_migration import history_db as shared_history_db  # noqa: F401
from tests.test_knowledge_audit_migration import migrate, revisions

BEFORE = "0028_otc_commitments_and_claims"
RULE_ASSETS = "0029_knowledge_rule_assets"
TABLES = {"rule_asset", "rule_asset_event", "rule_asset_version", "rule_order_exception"}


def test_rule_assets_migration_preserves_existing_workspace_and_blocks_data_loss(
    request: pytest.FixtureRequest,
):
    engine: Engine = request.getfixturevalue("shared_history_db")
    with engine.begin() as db:
        migrate(db, BEFORE)
        db.execute(text("INSERT INTO sys_workspace (id, code, name) VALUES (99, 'ac01', '存量样例')"))
        migrate(db, RULE_ASSETS)
        assert revisions(db) == {RULE_ASSETS}
        assert set(inspect(db).get_table_names()) >= TABLES
        assert db.scalar(text("SELECT name FROM sys_workspace WHERE id = 99")) == "存量样例"
        migrate(db, BEFORE, downgrade=True)
        assert not (TABLES & set(inspect(db).get_table_names()))
        assert db.scalar(text("SELECT name FROM sys_workspace WHERE id = 99")) == "存量样例"
        migrate(db, RULE_ASSETS)
        db.execute(text("""
            INSERT INTO rule_asset
                (id, workspace_id, kind, object_type, source, title, summary, status, version, created_at, updated_at)
            VALUES
                (11, 99, 'rule', 'receivable', 'factory', '存量规则', '合成样例', 'draft', 1,
                 CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """))
    with pytest.raises(RuntimeError, match="降级会丢失业务数据"), engine.begin() as db:
        migrate(db, BEFORE, downgrade=True)
    with engine.begin() as db:
        assert revisions(db) == {RULE_ASSETS}
        assert set(inspect(db).get_table_names()) >= TABLES
        assert db.scalar(text("SELECT title FROM rule_asset WHERE id = 11")) == "存量规则"
