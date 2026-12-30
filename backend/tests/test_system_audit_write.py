"""统一审计写入的字段范围、真实事务回滚与迁移兼容。"""

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.audit_actions import AuditActionRegistry, AuditRequest, audit_request
from app.modules.system.audit import audit
from app.modules.system.models import AuditLog
from tests.test_knowledge_audit_migration import history_db, migrate  # noqa: F401


def test_decision_audit_only_retains_reason_for_rejection() -> None:
    with Session() as db:
        for action in ("harness.decision.reject", "harness.decision.approve", "rule.asset.activate"):
            audit(
                db, 1, 2, action, 3,
                before={"status": "pending", "version": 1},
                after={
                    "status": "processed", "version": 2, "reason": "需要核对收货回单",
                    "amount_due": 120000, "callback": {"body": "private"}, "response_code": "code",
                },
            )
        assert len(db.new) == 3
        for row in db.new:
            assert isinstance(row, AuditLog)
            expected = {"status": "processed", "version": 2}
            if row.action == "harness.decision.reject":
                expected["reason"] = "需要核对收货回单"
            assert row.diff == {"before": {"status": "pending", "version": 1}, "after": expected}


def test_module_audit_labels_do_not_override_system_actions() -> None:
    registry = AuditActionRegistry(
        enterprise_mcp_calls=(),
        module_actions={"harness.decision.reject": "驳回业务提案并重算", "auth.login": "占用"},
    )
    assert registry.label("harness.decision.reject") == "驳回业务提案并重算"
    assert registry.label("auth.login") == "账号登录"
    assert registry.label("unregistered") == "历史业务操作"


def test_compliance_audit_preserves_history_and_shares_the_business_transaction(
    request: pytest.FixtureRequest,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as conn:
        migrate(conn, "0016_system_decouple")
        conn.execute(
            text("INSERT INTO sys_workspace (id, code, name) VALUES (1, 'company', '工厂')")
        )
        conn.execute(
            text("""
            INSERT INTO sys_user (id, workspace_id, username, password_hash,
                is_fde_admin, must_change_password, auth_version)
            VALUES (1, 1, 'operator', 'fixture-hash', FALSE, FALSE, 0)
        """)
        )
        conn.execute(
            text("""
            INSERT INTO sys_audit_log (workspace_id, user_id, action, created_at, fde_mcp_token_id)
            VALUES (1, 1, 'mcp.fde.draft.confirm', CURRENT_TIMESTAMP, 99)
        """)
        )
        migrate(conn, "head")

    before = {"status": "PENDING", "arguments": "synthetic private payload"}
    after = {"status": "CONFIRMED", "password": "synthetic private credential"}
    trace = AuditRequest("e" * 32, "192.0.2.11")
    context = audit_request.set(trace)
    try:
        with Session(engine) as db:
            audit(
                db,
                1,
                1,
                "mcp.fde.draft.confirm",
                12,
                before=before,
                after=after,
                fde_mcp_token_id=99,
            )
            db.flush()
            db.rollback()
            assert len(db.scalars(select(AuditLog)).all()) == 1
            audit(
                db,
                1,
                1,
                "mcp.fde.draft.confirm",
                12,
                before=before,
                after=after,
                fde_mcp_token_id=99,
            )
            db.add(AuditLog(workspace_id=1, user_id=1, action="mcp.authenticate"))
            db.commit()
    finally:
        audit_request.reset(context)

    with Session(engine) as db:
        legacy, written, direct = db.scalars(select(AuditLog).order_by(AuditLog.id)).all()
        assert legacy.diff is None and legacy.request_id is None and legacy.fde_mcp_token_id == 99
        assert written.diff == {"before": {"status": "PENDING"}, "after": {"status": "CONFIRMED"}}
        assert written.fde_mcp_token_id == 99
        assert written.actor_name == direct.actor_name == "operator"
        assert written.request_id == direct.request_id == trace.request_id
        assert written.ip == direct.ip == trace.ip
