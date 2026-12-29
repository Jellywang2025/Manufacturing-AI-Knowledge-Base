from collections.abc import Callable, Hashable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from os import environ
from pathlib import Path
from sqlite3 import Connection, connect
from time import monotonic, sleep
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine, make_url

from app.core.config import Settings
from app.infra.worker_queue import Queue, Task
from app.modules.harness.worker import execute as consume_event

SQLITE_MEMORY_URL = "sqlite+pysqlite:///:memory:"


def wait_for_template_indexes(client: TestClient, document_ids: set[int]) -> None:
    """识别 READY 后，等本模板的每份资料完成异步索引再复制。"""
    app = client.app
    assert isinstance(app, FastAPI)
    document_id = Task.payload["document_id"].as_integer()
    query = select(document_id, Task.state).where(
        Task.kind == "index_recognition", document_id.in_(document_ids),
    )
    deadline = monotonic() + 10
    while True:
        with app.state.session_factory() as db:
            rows = db.execute(query).all()
        if not any(state in {"QUEUED", "RUNNING"} for _, state in rows):
            assert {(doc, state) for doc, state in rows} == {
                (doc, "SUCCEEDED") for doc in document_ids
            }, rows
            return
        assert monotonic() < deadline, f"模板中的资料索引未在 10 秒内完成，任务状态为 {rows}"
        sleep(0.05)


def complete_template_events(client: TestClient) -> None:
    """建模板时同步消费落仓和正式证据事件，快照继续拒绝携带在途任务。"""
    app = client.app
    assert isinstance(app, FastAPI)
    queue = Queue(app.state.session_factory)
    deadline = monotonic() + 30
    while claim := queue.claim(kinds=("harness_event",)):
        consume_event(app, queue, claim)
        with queue.factory() as db:
            assert db.get_one(Task, claim.id).state == "SUCCEEDED"
        assert monotonic() < deadline, "模板事件未收敛"


@dataclass(frozen=True)
class SqliteCaseFiles:
    database: bytes
    objects: tuple[tuple[Path, bytes], ...]

    @classmethod
    def capture(cls, environment: dict[str, str]) -> "SqliteCaseFiles":
        # 基础数据准备完成后，用 SQLite 备份 API 取得只读快照，不复制活动连接或队列。
        name = make_url(environment["DATABASE_URL"]).database
        assert name is not None
        database = Path(name)
        with closing(connect(f"{database.as_uri()}?mode=ro", uri=True)) as original:
            return cls.capture_connection(original, Path(environment["STORAGE_LOCAL_ROOT"]))

    @classmethod
    def capture_connection(cls, original: Connection, storage: Path) -> "SqliteCaseFiles":
        with closing(connect(":memory:")) as snapshot:
            original.backup(snapshot)
            assert snapshot.execute(
                "SELECT 1 FROM worker_task WHERE state IN ('QUEUED', 'RUNNING') LIMIT 1"
            ).fetchone() is None, "基础模板须在无在途任务时生成"
            assert snapshot.execute("""
                SELECT 1 FROM sys_config
                UNION ALL SELECT 1 FROM ingestion_datasource
                UNION ALL SELECT 1 FROM ingestion_datasource_schedule
                UNION ALL SELECT 1 FROM sys_mcp_token
                UNION ALL SELECT 1 FROM mcp_fde_token
                LIMIT 1
            """).fetchone() is None, "基础模板不得携带受每例密钥保护的配置或签发过的令牌"
            data = snapshot.serialize()
        return cls(
            data,
            tuple(
                (path.relative_to(storage), path.read_bytes())
                for path in storage.rglob("*")
                if path.is_file()
            ),
        )

    def materialize_objects(self, storage: Path) -> None:
        for relative, contents in self.objects:
            destination = storage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as target:
                target.write(contents)

    def materialize(self, database: Path, storage: Path) -> None:
        self.materialize_objects(storage)
        with database.open("xb") as target:
            target.write(self.database)

    def materialize_memory(self, connection: Connection, storage: Path) -> None:
        with closing(connect(":memory:")) as source:
            source.deserialize(self.database)
            source.backup(connection)
        self.materialize_objects(storage)


@dataclass
class SqliteCaseRestore:
    files: SqliteCaseFiles | None = None
    use_memory_seed: bool = False
    memory_files: SqliteCaseFiles | None = None


@dataclass(frozen=True)
class SqliteCaseTemplate[Seed]:
    files: SqliteCaseFiles
    seed: Seed


type SqliteCaseTemplates = dict[tuple[Callable[..., object], Hashable], SqliteCaseTemplate[Any]]
type PreparedAdminClient = Callable[[], AbstractContextManager[tuple[TestClient, str]]]


def standard_memory_environment(environment: dict[str, str]) -> bool:
    # 只接受本例明确选择的内存库和标准测试配置。
    expected = {**environment, "DATABASE_URL": SQLITE_MEMORY_URL}
    return (
        environ.get("DATABASE_URL") == SQLITE_MEMORY_URL
        and not Path(".env").exists()
        and all(
            name.casefold() not in Settings.model_fields or value == expected.get(name.upper())
            for name, value in environ.items()
        )
    )


@contextmanager
def prepared_sqlite_case[Seed, Case](
    request: pytest.FixtureRequest,
    environment: dict[str, str],
    open_client: Callable[[], AbstractContextManager[TestClient]],
    restore: SqliteCaseRestore,
    templates: SqliteCaseTemplates,
    variant: Hashable,
    provision: Callable[[TestClient], Case],
    freeze: Callable[[Case], Seed],
    bind: Callable[[TestClient, Seed], Case],
    *,
    memory: bool = False,
) -> Iterator[Case]:
    # PostgreSQL、慢检、自定义存储及引导配置按原方式准备数据。
    database_url = SQLITE_MEMORY_URL if memory else environment["DATABASE_URL"]
    standard = (
        "STORAGE_BACKEND", "STORAGE_LOCAL_ROOT",
        "DUCKDB_DATA_DIR", "APP_SECRET_ENCRYPTION_KEY", "SQLITE_INLINE_WORKER",
        "BOOTSTRAP_FDE_ADMIN_USERNAME", "BOOTSTRAP_FDE_ADMIN_PASSWORD",
    )
    can_restore = (
        request.node.get_closest_marker("slow") is None
        and request.node.path.name != "test_system_04a_security_contract.py"
        and environ.get("DATABASE_URL") == database_url
        and all(environ.get(name) == environment[name] for name in standard)
        and make_url(database_url).get_backend_name() == "sqlite"
        and environment["STORAGE_BACKEND"] == "local"
    )
    if memory and can_restore:
        can_restore = restore.use_memory_seed and standard_memory_environment(environment)
    if can_restore:
        # 与应用使用同一配置解析，涵盖 dotenv 和不区分大小写的环境变量。
        settings = Settings()  # pyright: ignore[reportCallIssue]
        signing_key = settings.jwt_signing_key
        can_restore = (
            (signing_key is None or not signing_key.get_secret_value())
            and settings.database_url.get_secret_value() == database_url
            and settings.storage_backend == "local"
            and settings.storage_local_root == Path(environment["STORAGE_LOCAL_ROOT"])
            and settings.duckdb_data_dir == Path(environment["DUCKDB_DATA_DIR"])
            and settings.app_secret_encryption_key.get_secret_value()
            == environment["APP_SECRET_ENCRYPTION_KEY"]
            and settings.sqlite_inline_worker
            and settings.bootstrap_fde_admin_username == environment["BOOTSTRAP_FDE_ADMIN_USERNAME"]
            and settings.bootstrap_fde_admin_password.get_secret_value()
            == environment["BOOTSTRAP_FDE_ADMIN_PASSWORD"]
        )
    if not can_restore:
        with open_client() as client:
            yield provision(client)
        return

    key = (freeze, (variant, SQLITE_MEMORY_URL) if memory else variant)
    if key not in templates:
        with open_client() as client:
            prepared = provision(client)
            complete_template_events(client)
            if memory:
                app = client.app
                assert isinstance(app, FastAPI)
                engine: Engine = app.state.database_engine
                assert engine.url == make_url(SQLITE_MEMORY_URL)
                with engine.connect() as connection:
                    source = connection.connection.driver_connection
                    assert isinstance(source, Connection)
                    files = SqliteCaseFiles.capture_connection(
                        source, Path(environment["STORAGE_LOCAL_ROOT"])
                    )
            else:
                files = SqliteCaseFiles.capture(environment)
            templates[key] = SqliteCaseTemplate(files, freeze(prepared))
            yield prepared
        return

    # 只返回数据标识。各调用方从公开登录接口取本用例自己的身份。
    if memory:
        restore.memory_files = templates[key].files
    else:
        restore.files = templates[key].files
    with open_client() as client:
        yield bind(client, templates[key].seed)
