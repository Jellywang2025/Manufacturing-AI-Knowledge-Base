from datetime import UTC, datetime, timedelta, timezone

import pytest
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
    create_role,
    create_workspace,
    headers,
    role_payload,
)

from app.infra.duckdb_manager import DuckDBManager
from app.infra.minio_client import LocalFsStorageProvider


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


@pytest.mark.parametrize("segment", ["../foreign", "C:private", "FACTORY-A", "nul"])
def test_duckdb_workspace_id_cannot_alias_other_paths(tmp_path, segment: str) -> None:
    with pytest.raises(ValueError, match="无效的工作空间"):
        DuckDBManager(tmp_path).connect(segment)


@pytest.mark.parametrize("key", ["x/../report.pdf", "file:private", "NUL.txt", "x//report.pdf"])
def test_object_key_rejects_platform_specific_path_aliases(tmp_path, key: str) -> None:
    storage = LocalFsStorageProvider(tmp_path)
    with pytest.raises(ValueError, match="合法的相对路径"):
        storage.put("enterprise-docs", "factory-a", key, b"fixture")
