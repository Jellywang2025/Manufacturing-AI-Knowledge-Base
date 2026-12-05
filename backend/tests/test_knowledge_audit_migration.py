"""AC-09 权限日志跨 0006 与汇合修订的迁移回归。"""

import os
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy.engine import Connection, Engine, make_url

from alembic import command
from app.core.config import DatabaseSettings
from app.infra.db import make_engine

BACKEND = Path(__file__).resolve().parents[1]
TIME = datetime(2026, 12, 4, 12, tzinfo=UTC)
ARCHIVE = "kb_department_log_archive"


@contextmanager
def isolated_postgres_url(url: str) -> Iterator[SecretStr]:
    schema = "acl_audit_" + uuid4().hex
    control = make_engine(DatabaseSettings(database_url=SecretStr(url)))
    try:
        with control.begin() as db:
            db.execute(sa.schema.CreateSchema(schema))
        try:
            isolated = make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
            yield SecretStr(isolated.render_as_string(hide_password=False))
        finally:
            with control.begin() as db:
                db.execute(sa.schema.DropSchema(schema, cascade=True))
    finally:
        control.dispose()


@pytest.fixture
def history_db(tmp_path: Path) -> Iterator[Engine]:
    postgres_url = os.environ.get("MAKB_ACL_TEST_POSTGRES_URL")
    sqlite_url = SecretStr(f"sqlite+pysqlite:///{(tmp_path / 'audit-history.sqlite').as_posix()}")
    isolated = isolated_postgres_url(postgres_url) if postgres_url else nullcontext(sqlite_url)
    with isolated as url:
        engine = make_engine(DatabaseSettings(database_url=url))
        try:
            yield engine
        finally:
            engine.dispose()


def migration_config(db: Connection) -> Config:
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    config.attributes["connection"] = db
    return config


def migrate(db: Connection, target: str, *, downgrade: bool = False) -> None:
    operation = command.downgrade if downgrade else command.upgrade
    operation(migration_config(db), target)


def revisions(db: Connection) -> set[str]:
    return set(db.scalars(sa.text("SELECT version_num FROM alembic_version")))


def assert_current_head(db: Connection) -> None:
    head = ScriptDirectory.from_config(migration_config(db)).get_current_head()
    assert head is not None
    assert revisions(db) == {head}


def seed_document(db: Connection) -> None:
    db.execute(
        sa.text("INSERT INTO sys_workspace (id, code, name) VALUES (1, 'audit', '资料工厂')")
    )
    db.execute(
        sa.text("""
        INSERT INTO sys_dept (id, workspace_id, name, ancestors)
        VALUES (1, 1, '生产部', '0'), (2, 1, '筹备组', '0')
    """)
    )
    db.execute(
        sa.text("""
        INSERT INTO sys_user
        (id, workspace_id, username, password_hash, is_fde_admin, must_change_password, auth_version)
        VALUES (1, 1, 'actor', 'fixture-hash', FALSE, FALSE, 0),
               (2, 1, 'subject', 'fixture-hash', FALSE, FALSE, 0)
    """)
    )
    db.execute(sa.text("INSERT INTO kb_space (id, workspace_id, name) VALUES (1, 1, '资料空间')"))
    db.execute(
        sa.text("""
        INSERT INTO kb_document
        (id, space_id, filename, object_key, media_type, uploaded_by, created_at,
         status, scope_type, allow_download)
        VALUES (1, 1, '验收.pdf', 'fixture-object', 'application/pdf', 1, :time,
                'ACTIVE', 'COMBINED', TRUE)
    """),
        {"time": TIME},
    )


def add_legacy_events(db: Connection, time: datetime) -> set[int]:
    return set(
        db.scalars(
            sa.text("""
        INSERT INTO kb_permission_log
        (document_id, actor_id, subject_user_id, field, old_access, new_access, created_at)
        VALUES (1, 1, 2, 'access', 'READ', 'DISCOVER', :time),
               (1, 1, NULL, 'download', 'ALLOW', 'BLOCK', :time)
        RETURNING id
    """),
            {"time": time},
        )
    )


def add_department_events(db: Connection) -> set[int]:
    # 两次变化共用同一时刻，身份与时序依靠各自原始编号保留。
    return set(
        db.scalars(
            sa.text("""
        INSERT INTO kb_permission_log
        (document_id, actor_id, subject_dept_id, field, old_access, new_access, created_at)
        VALUES (1, 1, 1, 'department', 'UNGRANTED', 'DEPT_AND_CHILD', :time),
               (1, 1, 2, 'department', 'DEPT_ONLY', 'DEPT_AND_CHILD', :time)
        RETURNING id
    """),
            {"time": TIME},
        )
    )


def add_personal_events(db: Connection) -> set[int]:
    return set(
        db.scalars(
            sa.text("""
        INSERT INTO kb_permission_log
        (document_id, actor_id, subject_user_id, field, old_access, new_access, created_at)
        VALUES (1, 1, 2, 'personal:UNSET:READ', NULL, NULL, :time),
               (1, 1, 2, 'personal:READ:DISCOVER', 'READ', 'DISCOVER', :time)
        RETURNING id
    """),
            {"time": TIME},
        )
    )


def history(db: Connection) -> list[dict[str, Any]]:
    log = sa.Table("kb_permission_log", sa.MetaData(), autoload_with=db)
    return [dict(row) for row in db.execute(sa.select(log).order_by(log.c.id.desc())).mappings()]


@pytest.mark.parametrize(
    "with_departments,with_personal",
    [(True, False), (False, False), (False, True), (True, True)],
    ids=["部门事件", "只有旧版事件", "个人配置事件", "部门和个人配置事件"],
)
def test_ac09_history_roundtrips_without_reusing_ids(
    history_db: Engine, with_departments: bool, with_personal: bool
) -> None:
    with history_db.begin() as db:
        migrate(db, "head")
        seed_document(db)
        add_legacy_events(db, TIME)
        archived = add_department_events(db) if with_departments else set()
        if with_personal:
            archived.update(add_personal_events(db))
        db.execute(
            sa.text("""
            INSERT INTO ontology_mapping_version (workspace_id, created_by, created_at, draft, yaml)
            VALUES (1, 1, :time, '{}', 'enabled_paths: []')
        """),
            {"time": TIME},
        )
        mappings = db.execute(sa.text("SELECT * FROM ontology_mapping_version")).all()
        assert len(mappings) == 1
        expected = history(db)

    for turn in (1, 2):
        with history_db.begin() as db:
            migrate(db, "0006", downgrade=True)
            # 汇合点解开后，映射支线的版本和数据仍然在库中。
            assert revisions(db) == {"0005", "0006"}
            assert db.execute(sa.text("SELECT * FROM ontology_mapping_version")).all() == mappings
            visible = history(db)
            assert visible == [
                {
                    name: "access" if name == "field" and row["id"] in archived else value
                    for name, value in row.items()
                    if name != "subject_dept_id"
                }
                for row in expected
                if row["id"] not in archived or row["field"] == "personal:READ:DISCOVER"
            ]
            newer = add_legacy_events(db, TIME + timedelta(minutes=turn))
            written = [
                {**row, "subject_dept_id": None} for row in history(db) if row["id"] in newer
            ]
        with history_db.begin() as db:
            migrate(db, "head")
            assert_current_head(db)
            assert db.execute(sa.text("SELECT * FROM ontology_mapping_version")).all() == mappings
            before = expected
            expected = written + expected
            assert history(db) == expected
            assert min(newer) > max(row["id"] for row in before)
            assert not sa.inspect(db).has_table(ARCHIVE)


def test_ac09_fresh_database_roundtrip_keeps_empty_history(history_db: Engine) -> None:
    with history_db.begin() as db:
        migrate(db, "head")
        assert history(db) == []
        migrate(db, "0006", downgrade=True)
        assert revisions(db) == {"0005", "0006"}
        assert history(db) == []
        assert not sa.inspect(db).has_table(ARCHIVE)
        migrate(db, "head")
        assert history(db) == []
        assert_current_head(db)


@pytest.mark.parametrize("problem", ["编号", "部门工作空间", "个人工作空间", "实际权限冲突"])
def test_ac09_invalid_restore_preserves_both_log_sets(history_db: Engine, problem: str) -> None:
    with history_db.begin() as db:
        migrate(db, "head")
        seed_document(db)
        add_legacy_events(db, TIME)
        archived = (
            add_personal_events(db)
            if problem in {"个人工作空间", "实际权限冲突"}
            else add_department_events(db)
        )
        original = history(db)
        migrate(db, "0006", downgrade=True)
        if problem == "编号":
            # 模拟外部导入显式占用了已留存的编号。
            db.execute(
                sa.text("""
                    INSERT INTO kb_permission_log
                    (id, document_id, actor_id, field, old_access, new_access, created_at)
                    VALUES (:id, 1, 1, 'download', 'BLOCK', 'ALLOW', :time)
                """),
                {"id": min(archived), "time": TIME + timedelta(minutes=1)},
            )
        elif problem == "实际权限冲突":
            db.execute(
                sa.text("UPDATE kb_permission_log SET old_access = 'DENY' WHERE id = :id"),
                {"id": max(archived)},
            )
        else:
            db.execute(
                sa.text(
                    "INSERT INTO sys_workspace (id, code, name) VALUES (2, 'other', '其他工厂')"
                )
            )
            if problem == "个人工作空间":
                db.execute(sa.text("UPDATE sys_user SET workspace_id = 2 WHERE id = 2"))
            else:
                db.execute(sa.text("UPDATE sys_dept SET workspace_id = 2 WHERE id = 1"))
        visible = history(db)

    with (
        pytest.raises(
            RuntimeError, match="编号" if problem in {"编号", "实际权限冲突"} else "工作空间"
        ),
        history_db.begin() as db,
    ):
        migrate(db, "head")
    with history_db.begin() as db:
        assert revisions(db) == {"0005", "0006"}
        assert history(db) == visible
        retained = db.execute(sa.text(f"SELECT id FROM {ARCHIVE} ORDER BY id")).scalars().all()
        assert retained == sorted(archived)
        if problem == "编号":
            db.execute(
                sa.text("DELETE FROM kb_permission_log WHERE id = :id"), {"id": min(archived)}
            )
        elif problem == "实际权限冲突":
            db.execute(
                sa.text("UPDATE kb_permission_log SET old_access = 'READ' WHERE id = :id"),
                {"id": max(archived)},
            )
        elif problem == "个人工作空间":
            db.execute(sa.text("UPDATE sys_user SET workspace_id = 1 WHERE id = 2"))
        else:
            db.execute(sa.text("UPDATE sys_dept SET workspace_id = 1 WHERE id = 1"))
        migrate(db, "head")
        assert history(db) == original
