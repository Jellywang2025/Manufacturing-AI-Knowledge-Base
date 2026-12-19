"""独占 PostgreSQL 测试。设置 MAKB_SYSTEM_TEST_POSTGRES_URL 后用 -p tests.test_system_04a_postgres。"""

import os
from time import monotonic
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    OpenClient,
    admin_token,
    create_workspace,
    headers,
)


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef: pytest.FixtureDef, request: pytest.FixtureRequest):
    outcome = yield
    if fixturedef.argname != "isolated_env":
        return
    source = os.environ.get("MAKB_SYSTEM_TEST_POSTGRES_URL")
    if source is None:
        pytest.fail("启用 04a PostgreSQL 插件须指定独占测试实例 MAKB_SYSTEM_TEST_POSTGRES_URL")
    original = make_url(source)
    if original.get_backend_name() != "postgresql":
        pytest.fail("04a PostgreSQL 插件需要 PostgreSQL 连接配置")
    control = original.set(drivername="postgresql").render_as_string(hide_password=False)
    database = "makb04a_test_" + uuid4().hex

    def drop() -> None:
        with psycopg.connect(control, autocommit=True, connect_timeout=5) as db:
            db.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))

    with psycopg.connect(control, autocommit=True, connect_timeout=5) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    request.addfinalizer(drop)
    url = original.set(drivername="postgresql+psycopg", database=database).render_as_string(
        hide_password=False
    )
    request.getfixturevalue("monkeypatch").setenv("DATABASE_URL", url)
    outcome.get_result()["DATABASE_URL"] = url


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_filtered_audit_http_paging_with_100_000_postgres_rows(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    if make_url(isolated_env["DATABASE_URL"]).get_backend_name() != "postgresql":
        pytest.skip("10 万行审计计时通过 PostgreSQL 专用插件执行")
    engine = make_engine(DatabaseSettings(database_url=SecretStr(isolated_env["DATABASE_URL"])))
    try:
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "perf-factory", "审计计时工厂")["id"]
            auth = headers(token, workspace)
            actor = client.get(f"{API}/auth/me", headers=auth).json()["user_id"]
            with Session(engine) as db:
                assert db.scalar(text("SHOW server_version_num"))[:2] == "16"
                db.execute(
                    text("""
                    INSERT INTO sys_audit_log (workspace_id, user_id, action, created_at, resource_id)
                    SELECT :workspace, CASE WHEN i % 2 = 0 THEN :actor ELSE NULL END,
                           CASE WHEN i % 3 = 0 THEN 'role.update' ELSE 'user.update' END,
                           TIMESTAMPTZ '2024-01-01 00:00:00Z' + make_interval(secs => i), i
                    FROM generate_series(1, 100000) AS seed(i)
                """),
                    {"workspace": workspace, "actor": actor},
                )
                db.execute(text("ANALYZE sys_audit_log"))
                db.commit()
            filters = {
                "start_at": "2024-01-01T06:56:40Z",
                "end_at": "2024-01-01T20:50:00Z",
                "user_id": actor,
                "action": "role.update",
                "limit": 200,
            }
            for offset in (0, 250, 2000):
                started = monotonic()
                response = client.get(
                    AUDIT_LOGS, headers=auth, params={**filters, "offset": offset}
                )
                elapsed = monotonic() - started
                print(f"PG16 API 审计筛选，100000 行，offset={offset}，{elapsed:.4f} 秒")
                assert response.status_code == 200
                page = response.json()
                assert len(page) == 200 and page[0]["resource_id"] == 75_000 - offset * 6
                assert page[-1]["resource_id"] == 75_000 - (offset + 199) * 6
                assert elapsed <= 1.0
    finally:
        engine.dispose()
