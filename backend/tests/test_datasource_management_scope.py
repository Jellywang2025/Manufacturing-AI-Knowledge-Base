from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from tests.test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    ROLES,
    JsonObject,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

SOURCES = f"{API}/ingestion/datasources"
CONFIGURE = "ingestion:datasource:create"
READ = "ingestion:read"
SYNC = "ingestion:datasource:sync"

type DatasourceCase = tuple[TestClient, int, int, dict[str, str], JsonObject]


@pytest.fixture
def datasource_case(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> Iterator[DatasourceCase]:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "source-management", "合成配置空间")["id"]
        other_workspace = create_workspace(client, token, "other-source", "合成隔离空间")["id"]
        admin = headers(token, workspace)
        created = client.post(
            SOURCES,
            headers=admin,
            json={
                "name": "合成连接",
                "source_system": "合成飞书",
                "db_type": "feishu_bitable",
                "connection_uri": "feishu://SyntheticApp/SyntheticPrivateBase/SyntheticTable",
                "password": "fixture-origin-secret-3981",
                "connector_config": {
                    "modified_field": "变更日期",
                    "fingerprint_field": "来源指纹",
                    "source_fingerprint": "fixture-internal-origin",
                },
            },
        )
        assert_status(created, 201)
        yield client, workspace, other_workspace, admin, created.json()


def source_actor(
    client: TestClient, admin: dict[str, str], workspace: int, name: str, permissions: list[str],
) -> tuple[dict[str, str], int]:
    dept = create_department(client, admin, name)["id"]
    role = create_role(client, admin, role_payload("SELF_ONLY", permissions=permissions) | {
        "code": name, "name": name,
    })["id"]
    create_employee(client, admin, employee_payload(name, dept, role))
    token = login(client, name, EMPLOYEE_PASSWORD)["access_token"]
    return headers(token, workspace), role


def test_configure_only_source_reads_are_minimal_and_revocable(datasource_case: DatasourceCase) -> None:
    client, workspace, other_workspace, admin, source = datasource_case
    auth, role = source_actor(client, admin, workspace, "source_configure", [CONFIGURE])
    detail = f"{SOURCES}/{source['datasource_id']}"
    masked = {key: source[key] for key in ("datasource_id", "name", "source_system", "db_type")}

    listing = client.get(SOURCES, headers=auth, params={"q": "合成", "limit": 1})
    assert_status(listing, 200)
    assert listing.headers["X-Total-Count"] == "1"
    assert listing.headers["Cache-Control"] == "private, no-store"
    assert listing.json() == [masked]
    found = client.get(detail, headers=auth)
    assert_status(found, 200)
    assert found.headers["Cache-Control"] == "private, no-store"
    assert found.json() == masked
    for route in (SOURCES, detail):
        assert_status(client.get(route, headers=auth | {"X-Workspace-Id": str(other_workspace)}), 403)
    assert_status(client.get(f"{API}/ingestion/batches", headers=auth), 403)
    assert_status(client.post(f"{detail}/sync", headers=auth, json={"target_table": "raw_contracts"}), 403)

    assert_status(client.put(f"{ROLES}/{role}", headers=admin, json=role_payload("SELF_ONLY") | {
        "code": "source_configure", "name": "source_configure",
    }), 200)
    current_token = login(client, "source_configure", EMPLOYEE_PASSWORD)["access_token"]
    current_auth = headers(current_token, workspace)
    for route in (SOURCES, detail):
        assert_status(client.get(route, headers=auth), 401)
        assert_status(client.get(route, headers=current_auth), 403)


def test_existing_source_readers_keep_projection_and_unrelated_actors_are_rejected(
    datasource_case: DatasourceCase,
) -> None:
    client, workspace, _, admin, source = datasource_case
    detail = f"{SOURCES}/{source['datasource_id']}"
    for name, permissions in (("source_reader", [READ]), ("source_sync", [SYNC])):
        auth, _ = source_actor(client, admin, workspace, name, permissions)
        listing = client.get(SOURCES, headers=auth)
        found = client.get(detail, headers=auth)
        assert_status(listing, 200)
        assert_status(found, 200)
        assert listing.json() == [source]
        assert found.json() == source
        assert source["password_masked"].endswith("3981")
        assert "fixture-origin-secret" not in listing.text + found.text
        assert "SyntheticPrivateBase" not in listing.text + found.text
        assert_status(client.post(f"{SOURCES}/test", headers=auth, json={}), 403)

    denied, _ = source_actor(client, admin, workspace, "source_denied", [])
    for route in (SOURCES, detail):
        assert_status(client.get(route, headers=denied), 403)
        assert_status(client.get(route), 401)
