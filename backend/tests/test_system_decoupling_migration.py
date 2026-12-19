"""验证移除系统反向依赖时保留历史审计，并保护存量字典。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from tests.test_knowledge_audit_migration import (
    TIME,
    assert_current_head,
    history_db,  # noqa: F401 - 复用独立 SQLite/PG 迁移夹具
    migrate,
    revisions,
)

OLD_HEAD = "0015_mcp_fde"


def seed_workspace(db: Connection) -> None:
    db.execute(sa.text("INSERT INTO sys_workspace (id, code, name) VALUES (1, 'sample', '工厂')"))
    db.execute(
        sa.text("""
        INSERT INTO sys_user
        (id, workspace_id, username, password_hash, is_fde_admin, must_change_password, auth_version)
        VALUES (1, 1, 'actor', 'fixture-hash', TRUE, FALSE, 0)
    """)
    )


def assert_system_schema(db: Connection) -> None:
    schema = sa.inspect(db)
    assert not schema.has_table("sys_dict_data")
    assert not schema.has_table("sys_dict_type")
    foreign_keys = schema.get_foreign_keys("sys_audit_log")
    assert {fk["referred_table"] for fk in foreign_keys} == {
        "sys_workspace",
        "sys_user",
        "sys_mcp_token",
    }
    assert_current_head(db)


def test_empty_install_has_single_head_without_dead_system_tables(
    request: pytest.FixtureRequest,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "head")
        assert_system_schema(db)
    with engine.begin() as db:
        migrate(db, OLD_HEAD, downgrade=True)
        assert revisions(db) == {OLD_HEAD}
    with engine.begin() as db:
        migrate(db, "head")
        assert_system_schema(db)


def test_upload_reservation_upgrade_keeps_old_unsettled_upload(request: pytest.FixtureRequest) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "0017_audit_compliance")
        seed_workspace(db)
        db.execute(sa.text(
            "INSERT INTO kb_space (id, workspace_id, name) VALUES (1, 1, '旧资料')"
        ))
        db.execute(sa.text(
            "INSERT INTO kb_pending_upload (object_key, space_id, created_at) "
            "VALUES ('legacy-upload', 1, CURRENT_TIMESTAMP)"
        ))
        migrate(db, "head")
        assert_current_head(db)
        pending = db.execute(sa.text(
            "SELECT object_key, space_id, state, expires_at, reclaim_token, writer_settled "
            "FROM kb_pending_upload"
        )).one()
        assert tuple(pending) == ("legacy-upload", 1, "reserved", None, None, True)
    with engine.begin() as db:
        migrate(db, "0017_audit_compliance", downgrade=True)
        assert db.execute(sa.text("SELECT object_key, space_id FROM kb_pending_upload")).one() == (
            "legacy-upload", 1,
        )
        migrate(db, "head")
        assert_current_head(db)


@pytest.mark.parametrize("state,settled", [("reserved", False), ("writing", True), ("reclaiming", True)])
def test_upload_reservation_refuses_to_discard_live_state(
    request: pytest.FixtureRequest, state: str, settled: bool,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, "0018_upload_reservation")
        seed_workspace(db)
        db.execute(sa.text("INSERT INTO kb_space (id, workspace_id, name) VALUES (1, 1, '资料')"))
        db.execute(sa.text("""
            INSERT INTO kb_pending_upload (object_key, space_id, created_at, state, writer_settled)
            VALUES ('live-upload', 1, CURRENT_TIMESTAMP, :state, :settled)
        """), {"state": state, "settled": settled})
    with pytest.raises(RuntimeError, match="尚有未安全结束的资料上传"), engine.begin() as db:
        migrate(db, "0017_audit_compliance", downgrade=True)
    with engine.begin() as db:
        assert revisions(db) == {"0018_upload_reservation"}
        assert db.execute(sa.text("SELECT state, writer_settled FROM kb_pending_upload")).one() == (
            state, settled,
        )


@pytest.mark.parametrize("kind", ["archive", "upload"])
@pytest.mark.slow
def test_downgrade_waits_for_concurrent_registration(
    request: pytest.FixtureRequest, kind: str,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    if engine.dialect.name != "postgresql":
        pytest.skip("需要 PostgreSQL 的 DDL 和登记锁队列")
    archive = kind == "archive"
    head = "0019_fde_archive_attempt" if archive else "0018_upload_reservation"
    previous = "0018_upload_reservation" if archive else "0017_audit_compliance"
    ready = Event()
    migrating_pids: list[int] = []

    with engine.begin() as setup:
        migrate(setup, head)
        seed_workspace(setup)
        setup.execute(sa.text("INSERT INTO kb_space (id, workspace_id, name) VALUES (1, 1, '资料')"))
        setup.execute(sa.text("""
            INSERT INTO ingestion_batch
            (id, workspace_id, source_system, target_table, row_count, status, fde_request_key, created_at)
            VALUES (1, 1, 'fixture', 'raw_sample', 0, 'processing', 'request', :time)
        """), {"time": TIME})

    def downgrade() -> None:
        with engine.begin() as db:
            migrating_pids.append(db.execute(sa.text("SELECT pg_backend_pid()")).scalar_one())
            ready.set()
            migrate(db, previous, downgrade=True)

    with ThreadPoolExecutor(max_workers=1) as pool, engine.begin() as writer:
        blocker = writer.execute(sa.text("SELECT pg_backend_pid()")).scalar_one()
        if archive:
            writer.execute(sa.text("""
                INSERT INTO ingestion_fde_archive_attempt
                (id, workspace_id, batch_id, fde_request_key, relative_key, retry_after)
                VALUES ('attempt', 1, 1, 'request', '1/attempt/original.csv', :time)
            """), {"time": TIME})
        else:
            writer.execute(sa.text("""
                INSERT INTO kb_pending_upload (object_key, space_id, created_at, state, writer_settled)
                VALUES ('late-upload', 1, CURRENT_TIMESTAMP, 'writing', FALSE)
            """))
        pending = pool.submit(downgrade)
        try:
            assert ready.wait(7)
            with engine.connect() as observer:
                blocked = False
                for _ in range(100):
                    blocked = observer.execute(sa.text(
                        "SELECT :blocker = ANY(pg_blocking_pids(:migration))",
                    ), {"blocker": blocker, "migration": migrating_pids[0]}).scalar_one()
                    if blocked:
                        break
                    Event().wait(0.05)
                assert blocked
        finally:
            writer.commit()
        with pytest.raises(RuntimeError, match="未核实的归档尝试|尚有未安全结束的资料上传"):
            pending.result(timeout=8)
    with engine.begin() as db:
        assert revisions(db) == {head}
        if archive:
            assert db.execute(sa.text("SELECT id, writer_settled FROM ingestion_fde_archive_attempt")).one() == (
                "attempt", False,
            )
        else:
            assert db.execute(sa.text("SELECT state, writer_settled FROM kb_pending_upload")).one() == (
                "writing", False,
            )


def test_fde_archive_registration_upgrade_and_protected_downgrade(
    request: pytest.FixtureRequest,
) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    head = "0019_fde_archive_attempt"
    previous = "0018_upload_reservation"
    with engine.begin() as db:
        migrate(db, previous)
        seed_workspace(db)
        db.execute(sa.text("""
            INSERT INTO ingestion_batch
            (id, workspace_id, source_system, target_table, row_count, status, storage_key, fde_request_key, created_at)
            VALUES (1, 1, '旧系统', 'raw_legacy', 1, 'completed', 'raw-uploads/1/1/original.csv', 'request', :time)
        """), {"time": TIME})
        migrate(db, head)
        assert revisions(db) == {head}
        db.execute(sa.text("""
            INSERT INTO ingestion_fde_archive_attempt
            (id, workspace_id, batch_id, fde_request_key, relative_key, retry_after)
            VALUES ('fixture-attempt', 1, 1, 'request', '1/fixture-attempt/original.csv', :time)
        """), {"time": TIME})
    with pytest.raises(RuntimeError, match="未核实的归档尝试"), engine.begin() as db:
        migrate(db, previous, downgrade=True)
    with engine.begin() as db:
        assert revisions(db) == {head}
        assert db.execute(sa.text("SELECT COUNT(*) FROM ingestion_fde_archive_attempt")).scalar() == 1
        db.execute(sa.text("DELETE FROM ingestion_fde_archive_attempt WHERE id = 'fixture-attempt'"))
        migrate(db, previous, downgrade=True)
        assert revisions(db) == {previous}
        assert not sa.inspect(db).has_table("ingestion_fde_archive_attempt")
        assert db.execute(sa.text("SELECT status, storage_key FROM ingestion_batch WHERE id = 1")).one() == (
            "completed", "raw-uploads/1/1/original.csv",
        )


def test_upgrade_preserves_fde_audit_after_token_is_removed(request: pytest.FixtureRequest) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, OLD_HEAD)
        seed_workspace(db)
        db.execute(
            sa.text("""
            INSERT INTO mcp_fde_token
            (id, workspace_id, user_id, auth_version, name, token_hash, token_mask, expires_at)
            VALUES (23, 1, 1, 0, '治理历史', 'fixture-hash', 'fixture-mask', :time)
        """),
            {"time": TIME},
        )
        db.execute(
            sa.text("""
            INSERT INTO sys_audit_log
            (id, workspace_id, user_id, fde_mcp_token_id, action, created_at)
            VALUES (12, 1, 1, 23, 'mcp.fde.audit', :time)
        """),
            {"time": TIME},
        )
    with engine.begin() as db:
        migrate(db, "head")
        assert_system_schema(db)
        db.execute(sa.text("DELETE FROM mcp_fde_token WHERE id = 23"))
        assert db.execute(
            sa.text("""
            SELECT user_id, workspace_id, fde_mcp_token_id, action FROM sys_audit_log WHERE id = 12
        """)
        ).one() == (1, 1, 23, "mcp.fde.audit")
    with pytest.raises(RuntimeError, match="历史治理令牌"), engine.begin() as db:
        migrate(db, OLD_HEAD, downgrade=True)
    with engine.begin() as db:
        assert_system_schema(db)


def test_upgrade_refuses_nonempty_legacy_dictionary(request: pytest.FixtureRequest) -> None:
    engine: Engine = request.getfixturevalue("history_db")
    with engine.begin() as db:
        migrate(db, OLD_HEAD)
        seed_workspace(db)
        db.execute(
            sa.text("""
            INSERT INTO sys_dict_type (id, workspace_id, code, name)
            VALUES (1, 1, 'fixture', '保留字典')
        """)
        )
        db.execute(
            sa.text("""
            INSERT INTO sys_dict_data (id, dict_type_id, label, value, sort_order)
            VALUES (1, 1, '保留条目', 'fixture', 0)
        """)
        )
    with pytest.raises(RuntimeError, match="sys_dict"), engine.begin() as db:
        migrate(db, "head")
    with engine.begin() as db:
        assert revisions(db) == {OLD_HEAD}
        assert db.scalar(sa.text("SELECT name FROM sys_dict_type")) == "保留字典"
        assert db.scalar(sa.text("SELECT label FROM sys_dict_data")) == "保留条目"
