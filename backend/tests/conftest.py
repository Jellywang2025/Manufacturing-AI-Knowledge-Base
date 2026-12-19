from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from shutil import copyfile
from sqlite3 import Connection as SQLiteConnection
from threading import Event, Thread

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url

from app.core.config import DatabaseSettings
from app.infra.db import make_engine, migrate
from app.infra.worker_queue import Queue
from tests.sqlite_case_template import (
    SQLITE_MEMORY_URL,
    PreparedAdminClient,
    SqliteCaseRestore,
    SqliteCaseTemplates,
    prepared_sqlite_case,
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "mcp_warehouse: 预置已落仓和裁决的 MCP 背景数据")
    config.addinivalue_line("markers", "recognized_review_input: 预置视觉复核用的已识别资料")
    config.addinivalue_line("markers", "case_account_logins(*roles): 恢复业务夹具后在用例前登录指定角色")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # PostgreSQL 问答夹具包含真实资料识别、向量索引和外发回放。
    for item in items:
        if isinstance(item, pytest.Function) and "qa_library" in item.fixturenames:
            item.add_marker(pytest.mark.slow)


def configure_temporary_sqlite(connection: SQLiteConnection, _record: object) -> None:
    # 仅用于用例独占且可丢弃的文件。保留事务回滚和外键约束，省去每次提交刷盘。
    connection.execute("PRAGMA journal_mode=MEMORY").close()
    connection.execute("PRAGMA synchronous=OFF").close()


@pytest.fixture
def sqlite_case_restore() -> SqliteCaseRestore:
    return SqliteCaseRestore()


@pytest.fixture(scope="session")
def sqlite_case_templates() -> SqliteCaseTemplates:
    return {}


@pytest.fixture
def isolated_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_sqlite_schema: Path,
    request: pytest.FixtureRequest, sqlite_case_restore: SqliteCaseRestore,
) -> dict[str, str]:
    target = tmp_path / "test.db"
    environment = {
        "DATABASE_URL": f"sqlite+pysqlite:///{target.as_posix()}",
        "STORAGE_BACKEND": "local",
        "STORAGE_LOCAL_ROOT": str(tmp_path / "storage"),
        "DUCKDB_DATA_DIR": str(tmp_path / "duckdb"),
        "LLM_MOCK_MODE": "true",
        "SQLITE_INLINE_WORKER": "true",
        "APP_SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
        "BOOTSTRAP_FDE_ADMIN_USERNAME": "fde_admin",
        "BOOTSTRAP_FDE_ADMIN_PASSWORD": "TestOnly-InitPass!2026",
        "DEFAULT_LLM_BASE_URL": "https://llm-default.invalid/v1",
        "DEFAULT_LLM_API_KEY": "sk-env-default-4321",
        "DEFAULT_LLM_MODEL": "default-fixture-model",
    }
    monkeypatch.chdir(tmp_path)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    fast = request.node.get_closest_marker("slow") is None

    def prepare(engine: Engine) -> None:
        memory_files = sqlite_case_restore.memory_files
        if fast and memory_files is not None and engine.url == make_url(SQLITE_MEMORY_URL):
            # 生产连接仍在下一个监听器启用外键和事务模式。
            def seed_first_connection(connection: SQLiteConnection, _record: object) -> None:
                memory_files.materialize_memory(connection, tmp_path / "storage")

            event.listen(engine, "connect", seed_first_connection, insert=True, once=True)
            sqlite_case_restore.memory_files = None
            return
        path = engine.url.database
        if engine.dialect.name == "sqlite" and path and Path(path) == target:
            if fast:
                # 在应用将连接切换到事务模式前设定仅对当前连接有效的选项。
                event.listen(engine, "connect", configure_temporary_sqlite, insert=True)
            if not target.exists():
                # 每用例使用独立文件，真实应用仍初始化权限目录和首位账号。
                if sqlite_case_restore.files is None:
                    copyfile(empty_sqlite_schema, target)
                else:
                    sqlite_case_restore.files.materialize(target, tmp_path / "storage")
                    sqlite_case_restore.files = None
                return
        migrate(engine)

    monkeypatch.setattr("app.main.migrate", prepare)
    return environment


@pytest.fixture(scope="session")
def empty_sqlite_schema(tmp_path_factory: pytest.TempPathFactory) -> Path:
    template = tmp_path_factory.mktemp("blank-schema") / "schema.db"
    engine = make_engine(DatabaseSettings(
        database_url=SecretStr(f"sqlite+pysqlite:///{template.as_posix()}"),
    ))
    try:
        migrate(engine)
    finally:
        engine.dispose()
    return template


@pytest.fixture
def open_client(
    isolated_env: dict[str, str],
) -> Callable[[], AbstractContextManager[TestClient]]:
    @contextmanager
    def start_app() -> Iterator[TestClient]:
        # 在用例执行阶段启动应用，保持未实现基线也能收集全部用例。
        if find_spec("app") is None or find_spec("app.main") is None:
            pytest.fail("S1 尚未提供 app.main:create_app", pytrace=False)
        module = import_module("app.main")
        create_app = getattr(module, "create_app", None)
        if not callable(create_app):
            pytest.fail("S1 尚未提供 app.main:create_app", pytrace=False)
        app = create_app()
        assert isinstance(app, FastAPI), "app.main:create_app 必须返回 FastAPI 应用"
        with TestClient(app) as client:
            if not app.state.worker_uses_postgres or not app.state.settings.sqlite_inline_worker:
                yield client
                return
            from app.worker import execute

            # 测试向 app 注入识别/模型替身，消费端直接使用同一生产队列与处理函数。
            queue = Queue(app.state.session_factory, lease_seconds=120)
            stop = Event()

            def consume() -> None:
                while not stop.is_set():
                    job = queue.claim(kinds=("recognize", "index_recognition"))
                    if job is None:
                        stop.wait(0.25)
                    else:
                        execute(app, queue, job)

            worker = Thread(target=consume, daemon=True)
            worker.start()
            try:
                yield client
            finally:
                stop.set()
                worker.join(timeout=30)
                assert not worker.is_alive(), "PostgreSQL 测试 Worker 未退出"

    return start_app


def admin_database_seed(_: tuple[TestClient, str]) -> None:
    # 管理员账号在 SQLite 状态中，应用及会话不属于模板。
    return None


@pytest.fixture
def prepared_admin_client(
    request: pytest.FixtureRequest, open_client: Callable[[], AbstractContextManager[TestClient]],
    isolated_env: dict[str, str], sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> PreparedAdminClient:
    """供不验收认证生命周期的业务用例复用首次引导状态。"""
    from tests.test_system_contract import CHANGED_PASSWORD, admin_token, login

    username = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
    bootstrap = SecretStr(isolated_env["BOOTSTRAP_FDE_ADMIN_PASSWORD"])

    def resume(client: TestClient, _seed: None) -> tuple[TestClient, str]:
        session = login(client, username, CHANGED_PASSWORD)
        return client, session["access_token"]

    @contextmanager
    def start_authenticated() -> Iterator[tuple[TestClient, str]]:
        with prepared_sqlite_case(
            request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates,
            (username, bootstrap), lambda client: (client, admin_token(client, isolated_env)),
            admin_database_seed, resume,
        ) as authenticated:
            yield authenticated

    return start_authenticated
