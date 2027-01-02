"""06b 线性升级、旧承诺保真与逐层降级保护。"""

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from tests import test_ontology_06a_migration as ontology
from tests.test_knowledge_audit_migration import (
    TIME,
    history_db,  # noqa: F401 - migration_engine 的 SQLite 隔离依赖
    migrate,
    revisions,
    seed_document,
)

migration_engine = ontology.migration_engine
PREVIOUS = "0028_otc_commitments_and_claims"
RULES = "0029_knowledge_rule_assets"
HARNESS = "0030_harness_outbox"
IDENTITY = "0031_im_identity_and_replay"


def test_previous_revision_still_protects_disabled_receipt(migration_engine: Engine) -> None:
    with migration_engine.begin() as db:
        migrate(db, PREVIOUS)
        seed_document(db)
        db.execute(sa.text("""
            INSERT INTO otc_bank_receipt
              (id, workspace_id, owner_id, bank_transaction_no, payer_name, payer_relationship,
               original_evidence_reference, evidence_reference, status, received_on, created_at,
               received_cents, claimed_cents)
            VALUES (1, 1, 1, 'HX-BANK-1', '华兴', '合同客户', '回单1', '回单1', 'disabled',
                    '2026-12-29', :time, 100, 0)
        """), {"time": TIME})
    with pytest.raises(RuntimeError, match="降级会丢失业务记录"), migration_engine.begin() as db:
        migrate(db, "0027_ontology_metrics_and_objects", downgrade=True)
    with migration_engine.connect() as db:
        assert revisions(db) == {PREVIOUS}
        assert db.scalar(sa.text("SELECT status FROM otc_bank_receipt")) == "disabled"


def test_upgrade_keeps_unknown_priority_and_empty_rollback(migration_engine: Engine) -> None:
    with migration_engine.begin() as db:
        migrate(db, PREVIOUS)
        seed_document(db)
        db.execute(sa.text("""
            INSERT INTO otc_commitment
              (id, workspace_id, contract_id, contract_no, source_batch_id, source_record_no, sales_order_no,
               signing_customer_name, payer_name, order_batch_id, order_source_record_no, order_source_position,
               payer_relationship, status, created_at, customer_promised_receipt_date)
            VALUES (1, 1, 'contract', 'HT-0601', 1, '1', 'SO-0601', '华兴', '华兴', 1, '2', 2,
                    '合同客户', 'active', :time, '2026-12-29')
        """), {"time": TIME})
        # 这里验证 06b 的升级与空回退，后续版本从该节点到 head 的路径由 07 迁移测试覆盖。
        migrate(db, IDENTITY)
        assert revisions(db) == {IDENTITY}
        assert db.execute(sa.text("SELECT sales_order_no, priority FROM otc_commitment")).one() == ("SO-0601", None)
        assert {"rule_asset", "harness_outbox", "im_employee"} <= set(sa.inspect(db).get_table_names())
        migrate(db, PREVIOUS, downgrade=True)
        assert revisions(db) == {PREVIOUS}
        assert "priority" not in {col["name"] for col in sa.inspect(db).get_columns("otc_commitment")}
        assert db.scalar(sa.text("SELECT sales_order_no FROM otc_commitment")) == "SO-0601"
        migrate(db, IDENTITY)
        db.execute(sa.text("UPDATE otc_commitment SET priority = FALSE WHERE id = 1"))

    with pytest.raises(RuntimeError, match="重点标记"), migration_engine.begin() as db:
        migrate(db, RULES, downgrade=True)
    with migration_engine.connect() as db:
        assert db.scalar(sa.text("SELECT COUNT(*) FROM otc_commitment WHERE priority IS FALSE")) == 1


@pytest.mark.parametrize(("target", "previous", "statement", "table"), [
    (RULES, PREVIOUS, """
        INSERT INTO rule_asset
          (workspace_id, kind, object_type, source, title, summary, status, version, created_at, updated_at)
        VALUES (1, 'guide', 'receivable', 'factory', '回款', '核对应收', 'draft', 1, :time, :time)
    """, "rule_asset"),
    (HARNESS, RULES, """
        INSERT INTO harness_publication (workspace_id, revision, cash_epoch, delivery_epoch) VALUES (1, 1, 0, 0)
    """, "harness_publication"),
    (IDENTITY, HARNESS, """
        INSERT INTO im_history (workspace_id, kind, title, status, detail, created_at)
        VALUES (1, 'sync', '组织同步', 'succeeded', '{}', :time)
    """, "im_history"),
])
def test_rollback_preserves_records(
    migration_engine: Engine, target: str, previous: str, statement: str, table: str,
) -> None:
    with migration_engine.begin() as db:
        migrate(db, target)
        seed_document(db)
        db.execute(sa.text(statement), {"time": TIME})
    with pytest.raises(RuntimeError, match="降级"), migration_engine.begin() as db:
        migrate(db, previous, downgrade=True)
    with migration_engine.connect() as db:
        assert revisions(db) == {target}
        assert db.scalar(sa.select(sa.func.count()).select_from(sa.table(table))) == 1
