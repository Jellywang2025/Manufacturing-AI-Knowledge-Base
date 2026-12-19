from collections.abc import Callable, Hashable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from os import environ
from pathlib import Path
from sqlite3 import connect
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from app.core.config import Settings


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
        with (
            closing(connect(f"{database.as_uri()}?mode=ro", uri=True)) as original,
            closing(connect(":memory:")) as snapshot,
        ):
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
        root = Path(environment["STORAGE_LOCAL_ROOT"])
        return cls(
            data,
            tuple(
                (path.relative_to(root), path.read_bytes())
                for path in root.rglob("*")
                if path.is_file()
            ),
        )

    def materialize(self, database: Path, storage: Path) -> None:
        for relative, contents in self.objects:
            destination = storage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as target:
                target.write(contents)
        with database.open("xb") as target:
            target.write(self.database)


@dataclass
class SqliteCaseRestore:
    files: SqliteCaseFiles | None = None


@dataclass(frozen=True)
class SqliteCaseTemplate[Seed]:
    files: SqliteCaseFiles
    seed: Seed


type SqliteCaseTemplates = dict[tuple[Callable[..., object], Hashable], SqliteCaseTemplate[Any]]
type PreparedAdminClient = Callable[[], AbstractContextManager[tuple[TestClient, str]]]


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
) -> Iterator[Case]:
    # PostgreSQL、慢检、自定义存储及引导配置按原方式准备数据。
    standard = (
        "DATABASE_URL", "STORAGE_BACKEND", "STORAGE_LOCAL_ROOT",
        "DUCKDB_DATA_DIR", "APP_SECRET_ENCRYPTION_KEY", "SQLITE_INLINE_WORKER",
        "BOOTSTRAP_FDE_ADMIN_USERNAME", "BOOTSTRAP_FDE_ADMIN_PASSWORD",
    )
    can_restore = (
        request.node.get_closest_marker("slow") is None
        and request.node.path.name != "test_system_04a_security_contract.py"
        and all(environ.get(name) == environment[name] for name in standard)
        and make_url(environment["DATABASE_URL"]).get_backend_name() == "sqlite"
        and environment["STORAGE_BACKEND"] == "local"
    )
    if can_restore:
        # 与应用使用同一配置解析，涵盖 dotenv 和不区分大小写的环境变量。
        settings = Settings()  # pyright: ignore[reportCallIssue]
        signing_key = settings.jwt_signing_key
        can_restore = (
            (signing_key is None or not signing_key.get_secret_value())
            and settings.database_url.get_secret_value() == environment["DATABASE_URL"]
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

    key = (freeze, variant)
    if key not in templates:
        with open_client() as client:
            prepared = provision(client)
            templates[key] = SqliteCaseTemplate(SqliteCaseFiles.capture(environment), freeze(prepared))
            yield prepared
        return

    # 只返回数据标识。各调用方从公开登录接口取本用例自己的身份。
    restore.files = templates[key].files
    with open_client() as client:
        yield bind(client, templates[key].seed)
