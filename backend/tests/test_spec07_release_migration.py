"""从已使用的 06b 升级，验证业务快照、授权与逐层拒绝破坏性降级。"""

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from app.modules.harness.models import Proposal
from app.modules.im.models import ImConfig, ImEmployee
from app.modules.rule_assets.models import Asset
from app.modules.system.models import Permission, Role, RolePermission, UserRole
from tests import test_ontology_06a_migration as ontology
from tests.test_knowledge_audit_migration import (
    TIME,
    history_db,  # noqa: F401 - migration_engine 的 SQLite 隔离依赖
    migrate,
    revisions,
    seed_document,
)

migration_engine = ontology.migration_engine
IDENTITY = "0031_im_identity_and_replay"
ACTIONS = "0032_external_actions"
MARGIN = "0033_margin_and_transfer"
EXPLORATION = "0034_exploration_assets"


def previous_data(db: Connection) -> None:
    seed_document(db)
    db.execute(sa.insert(Role).values(id=5, workspace_id=1, code="finance", name="财务", data_scope="DEPT_ONLY"))
    db.execute(sa.insert(Permission).values(code="harness:decide", name="处置提案"))
    db.execute(sa.insert(RolePermission).values(role_id=5, permission_code="harness:decide"))
    db.execute(sa.insert(UserRole).values(user_id=1, role_id=5))
    db.execute(sa.insert(Asset).values(
        workspace_id=1, kind="rule", object_type="receivable", source="factory", title="回款",
        summary="核对应收", status="active", version=4, active_version=3, created_at=TIME, updated_at=TIME,
    ))
    db.execute(sa.insert(Proposal).values(
        workspace_id=1, risk="receivable", object_id="old-03", source_label="原合同", assignee_id=1,
        source_epoch=17, source_scope="dept", source_needs_claim=True, version=8, fact_version="f7",
        rule=["factory", 1, 3, "high"], status="pending", level="high", facts={"原单": "old-03"},
        impact={"未收": "230.50"}, options=[], created_at=TIME, updated_at=TIME, reminder_cycle=4,
    ))
    db.execute(sa.insert(ImConfig).values(
        id=1, workspace_id=1, provider="feishu", tenant_id="fixture", app_id="fixture",
        redirect_uri="https://fixture.invalid/oauth", secrets="", enabled=False, revision=7, directory_revision=9,
    ))
    db.execute(sa.insert(ImEmployee).values(
        config_id=1, directory_revision=9, external_id="fixture-member", name="财务负责人",
        department_ids=["D1"], available=True, status="active", user_id=1, dept_id=1,
        role_ids=[5], data_scope="DEPT_ONLY", revision=3, updated_at=TIME,
    ))


def snapshot(db: Connection) -> list[tuple]:
    return [
        tuple(db.execute(sa.select(model.__table__)).one())
        for model in (Asset, Proposal, ImConfig, ImEmployee, Role, RolePermission, UserRole)
    ]


def test_upgrade_06b_then_empty_reverse(migration_engine: Engine) -> None:
    with migration_engine.begin() as db:
        migrate(db, IDENTITY)
        previous_data(db)
        original = snapshot(db)
        for revision in (ACTIONS, MARGIN, EXPLORATION, "head"):
            migrate(db, revision)
            assert revisions(db) == {EXPLORATION if revision == "head" else revision}
            assert snapshot(db) == original
        tables = set(sa.inspect(db).get_table_names())
        assert tables.isdisjoint({"ledger_order_batch", "ledger_order_field", "ledger_order_state"})
        if db.dialect.name == "postgresql":
            assert not db.scalar(sa.text("""
                SELECT count(*) FROM pg_trigger t JOIN pg_proc p ON t.tgfoid=p.oid
                WHERE p.pronamespace='public'::regnamespace AND p.proname LIKE 'ledger%'
            """))
        for target, removed in ((MARGIN, "exploration_asset"), (ACTIONS, "margin_policy"), (IDENTITY, "external_run")):
            migrate(db, target, downgrade=True)
            assert revisions(db) == {target}
            assert not sa.inspect(db).has_table(removed)
            assert snapshot(db) == original


@pytest.mark.parametrize(("target", "previous", "table", "fields"), [
    (ACTIONS, IDENTITY, "external_control", {"version": 2, "mode": "shadow", "halted": True}),
    (MARGIN, ACTIONS, "margin_policy", {
        "version": 5, "basis": "invoice", "include_expedite": True, "redline": "0.12",
    }),
    (EXPLORATION, MARGIN, "exploration_asset", {
        "actor_id": 1, "kind": "monitor", "title": "在途订单", "status": "active", "version": 2,
        "path": {"region": "华东"}, "created_at": TIME, "updated_at": TIME,
    }),
])
def test_nonempty_reverse_preserves_all_tables(
    migration_engine: Engine, target: str, previous: str, table: str, fields: dict,
) -> None:
    with migration_engine.begin() as db:
        migrate(db, target)
        previous_data(db)
        original = snapshot(db)
        tables = sa.inspect(db).get_table_names()
        business = sa.Table(table, sa.MetaData(), autoload_with=db)
        db.execute(business.insert().values(workspace_id=1, **fields))
        saved = db.execute(sa.select(business)).one()
    with pytest.raises(RuntimeError, match="降级"), migration_engine.begin() as db:
        migrate(db, previous, downgrade=True)
    with migration_engine.connect() as db:
        assert revisions(db) == {target}
        assert sa.inspect(db).get_table_names() == tables
        assert db.execute(sa.select(business)).one() == saved
        assert snapshot(db) == original
