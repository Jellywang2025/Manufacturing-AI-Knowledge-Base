import logging
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import inspect, text
from test_system_contract import (
    API,
    DEPARTMENTS,
    DEPT_CREATE_PERMISSION,
    MCP_TOKENS,
    MODEL_SETTINGS,
    OpenClient,
    admin_token,
    bootstrap_login,
    change_bootstrap_password,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

from app.core.config import DatabaseSettings
from app.infra.db import make_engine, migrate
from app.infra.minio_client import LocalFsStorageProvider
from app.infra.raw_warehouse import workspace_namespace


def test_repeated_programmatic_migrations_keep_backend_import_path_stable(
    isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(sys, "path", sys.path.copy())
    engine = make_engine(DatabaseSettings(database_url=SecretStr(isolated_env["DATABASE_URL"])))
    revision = text("SELECT version_num FROM alembic_version")

    def backend_entries() -> int:
        return sum(Path(entry).absolute() == backend for entry in sys.path if entry)

    try:
        migrate(engine)
        with engine.connect() as db:
            initial_revision = db.execute(revision).scalar_one()
        initial_count = backend_entries()

        migrate(engine)
        with engine.connect() as db:
            assert db.execute(revision).scalar_one() == initial_revision
            assert inspect(db).has_table("sys_workspace")
        assert backend_entries() == initial_count
    finally:
        engine.dispose()


def test_initial_credential_cannot_manage_workspaces_and_is_invalidated(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        login = bootstrap_login(client, isolated_env)
        token = login["access_token"]
        assert client.get(f"{API}/workspaces", headers=headers(token)).status_code == 403
        change_bootstrap_password(client, isolated_env, token)
        assert client.get(f"{API}/auth/me", headers=headers(token)).status_code == 401


def test_role_bound_mcp_credential_uses_live_grants_but_cannot_manage_org(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        workspace = create_workspace(client, admin, "factory-one", "工厂一")
        authorization = headers(admin, workspace["id"])
        form = role_payload("SELF_ONLY", permissions=[DEPT_CREATE_PERMISSION])
        role_id = create_role(client, authorization, form)["id"]
        deadline = (datetime.now(UTC) + timedelta(hours=1)).astimezone(timezone(timedelta(hours=8)))
        token = client.post(
            MCP_TOKENS,
            headers=authorization,
            json={
                "name": "角色令牌",
                "bound_role_id": role_id,
                "expires_at": deadline.isoformat(),
            },
        )
        assert token.status_code == 201
        stored = client.get(MCP_TOKENS, headers=authorization).json()[0]
        assert datetime.fromisoformat(stored["expires_at"]) == deadline
        auth = headers(token.json()["plain_token"])
        profile = client.get(f"{API}/auth/me", headers=auth).json()
        assert profile["user_id"] is None
        assert profile["permissions"] == [DEPT_CREATE_PERMISSION]
        assert client.post(DEPARTMENTS, headers=auth, json={"name": "部门"}).status_code == 403
        assert (
            client.put(
                f"{API}/system/roles/{role_id}",
                headers=authorization,
                json={**form, "permissions": []},
            ).status_code
            == 200
        )
        assert client.get(f"{API}/auth/me", headers=auth).json()["permissions"] == []


def test_model_override_isolated_and_omitting_key_preserves_it(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        left = create_workspace(client, admin, "factory-one", "工厂一")
        right = create_workspace(client, admin, "factory-two", "工厂二")
        auth_left = headers(admin, left["id"])
        config = {"base_url": "http://internal-model.invalid/v1", "model_name": "first-model"}
        assert (
            client.put(
                MODEL_SETTINGS, headers=auth_left, json={**config, "api_key": "fixture-only-1357"}
            ).status_code
            == 204
        )
        assert (
            client.put(
                MODEL_SETTINGS, headers=auth_left, json={**config, "model_name": "second-model"}
            ).status_code
            == 204
        )
        assert client.get(MODEL_SETTINGS, headers=auth_left).json()["api_key_masked"] == "****1357"
        assert (
            client.put(
                MODEL_SETTINGS,
                headers=auth_left,
                json={
                    **config,
                    "base_url": "https://other-model.invalid/v1",
                },
            ).status_code
            == 422
        )
        right_settings = client.get(MODEL_SETTINGS, headers=headers(admin, right["id"])).json()
        assert right_settings["source"] == "environment"
        assert right_settings["api_key_masked"] == "****4321"


def test_profile_exposes_names_only_for_assigned_roles(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        workspace = create_workspace(client, admin, "factory-one", "工厂一")
        auth = headers(admin, workspace["id"])
        department = create_department(client, auth, "生产部")
        first = create_role(client, auth, {**role_payload("SELF_ONLY"), "name": "生产经办人"})
        second = create_role(client, auth, {**role_payload("DEPT_ONLY"), "name": "车间主管"})
        create_role(client, auth, {**role_payload("ALL"), "name": "财务负责人"})
        employee = employee_payload("production-user", department["id"], first["id"])
        create_employee(client, auth, {**employee, "role_ids": [second["id"], first["id"]]})
        token = login(client, employee["username"], employee["password"])["access_token"]
        profile = client.get(f"{API}/auth/me", headers=headers(token))
        assert profile.status_code == 200
        assert profile.json()["role_names"] == ["生产经办人", "车间主管"]


@pytest.mark.parametrize("secret", ["Q", "QZ", "QZX", "QZXV"])
def test_short_model_key_is_protected_in_cross_fields(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    secret: str,
) -> None:
    caplog.set_level(logging.DEBUG, logger="httpx")
    monkeypatch.setenv("DEFAULT_LLM_API_KEY", secret)
    contaminated_url = f"https://model.invalid/{secret}/v1"
    contaminated_name = f"model-{secret}"
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", contaminated_url)
    monkeypatch.setenv("DEFAULT_LLM_MODEL", contaminated_name)
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        workspace = create_workspace(client, admin, "factory-one", "工厂一")
        auth = headers(admin, workspace["id"])
        defaults = client.get(MODEL_SETTINGS, headers=auth)
        assert defaults.status_code == 200
        assert defaults.json()["api_key_masked"] == "****"
        assert secret not in defaults.text
        test = client.post(f"{MODEL_SETTINGS}/test", headers=auth)
        assert test.json() == {"success": False}

        clean = {"base_url": "https://model.invalid/v1", "model_name": "safe-model"}
        accepted = client.put(MODEL_SETTINGS, headers=auth, json={**clean, "api_key": secret})
        assert accepted.status_code == 204
        for fields in ({"base_url": contaminated_url}, {"model_name": contaminated_name}):
            for key in ({}, {"api_key": secret}):
                rejected = client.put(MODEL_SETTINGS, headers=auth, json={**clean, **fields, **key})
                assert rejected.status_code == 422
                assert secret not in rejected.text
        stored = client.get(MODEL_SETTINGS, headers=auth).json()
        assert stored == {**clean, "api_key_masked": "****", "source": "workspace"}
    assert contaminated_url not in caplog.text
    assert contaminated_name not in caplog.text


@pytest.mark.parametrize("segment", ["../foreign", "C:private", "FACTORY-A", "nul"])
def test_raw_workspace_id_cannot_alias_other_namespaces(tmp_path, segment: str) -> None:
    with pytest.raises(ValueError, match="无效的工作空间"):
        LocalFsStorageProvider(tmp_path).put("raw-uploads", segment, "raw.csv", b"fixture")
    with pytest.raises(ValueError, match="无效的工作空间"):
        workspace_namespace(segment)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("key", ["x/../report.pdf", "file:private", "NUL.txt", "x//report.pdf"])
def test_object_key_rejects_platform_specific_path_aliases(tmp_path, key: str) -> None:
    storage = LocalFsStorageProvider(tmp_path)
    with pytest.raises(ValueError, match="合法的相对路径"):
        storage.put("enterprise-docs", "factory-a", key, b"fixture")
