"""0032 空库可降级，存在配置时在删除任何表前停住。"""

from pathlib import Path
from shutil import copyfile

import pytest
from sqlalchemy import create_engine, inspect, text

from tests.test_knowledge_audit_migration import migrate, revisions

CURRENT = "0032_external_actions"
PREVIOUS = "0031_im_identity_and_replay"


def test_ac01_migration_downgrade_guard(tmp_path: Path, empty_sqlite_schema: Path) -> None:
    path = tmp_path / "external-migration.db"
    copyfile(empty_sqlite_schema, path)
    engine = create_engine(f"sqlite+pysqlite:///{path.as_posix()}")
    try:
        with engine.begin() as db:
            # 集成后头可能已经前移，测试从 0032 的实际依赖链单独建空库。
            if revisions(db) != {CURRENT}:
                migrate(db, CURRENT, downgrade=True)
            migrate(db, PREVIOUS, downgrade=True)
            assert revisions(db) == {PREVIOUS}
            assert "external_step" not in inspect(db).get_table_names()
            migrate(db, CURRENT)
            assert revisions(db) == {CURRENT}
            db.execute(
                text(
                    "INSERT INTO sys_workspace (id, code, name) VALUES (871, 's1-guard', '测试空间')"
                )
            )
            db.execute(
                text(
                    "INSERT INTO external_control (workspace_id, version, mode, halted) VALUES (871, 1, 'replay', false)"
                )
            )
        with pytest.raises(RuntimeError, match="禁止破坏性降级"), engine.begin() as db:
            migrate(db, PREVIOUS, downgrade=True)
        with engine.connect() as db:
            assert revisions(db) == {CURRENT}
            assert (
                db.scalar(text("SELECT count(*) FROM external_control WHERE workspace_id=871")) == 1
            )
            assert {"external_step", "external_run_event", "external_control_history"} <= set(
                inspect(db).get_table_names()
            )
    finally:
        engine.dispose()
