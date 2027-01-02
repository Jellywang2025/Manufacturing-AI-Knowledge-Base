"""#61 AC-05：配置投影、跨厂隔离和原子导入的公开保护契约。"""

from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from json import dumps
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.test_spec07_margin_protected import (
    CHAIR,
    Auth,
    Huaxing,
    huaxing_fixture,  # noqa: F401 - pytest 在本模块发现共享夹具。
    race_commits,
)
from tests.test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    MODEL_SETTINGS,
    USERS,
    JsonObject,
    assert_no_plaintext,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
)

TRANSFER = f"{API}/transfer-pack"
EXPORTS, PREVIEWS, HISTORY = (f"{TRANSFER}/{name}" for name in ("exports", "previews", "history"))
SECTIONS = ["industry", "ontology", "metrics", "rules", "guides", "milestones", "roles"]
ROLE_A = {
    "code": "migration-quality-reader", "name": "迁厂质检查阅模板", "data_scope": "DEPT_ONLY",
    "permissions": ["analytics:overview:read"],
}
ROLE_B = {
    "code": "migration-knowledge-reader", "name": "迁厂工艺资料查阅模板", "data_scope": "SELF_ONLY",
    "permissions": ["knowledge:read"],
}
FAKE_API_KEY = "test-only-red61-key-never-transfer-49073"
FAKE_MEMBER = "red61-source-member-probe"
INJECTION = "red61-rejected-input-probe-60371"


@dataclass(frozen=True)
class TransferCase:
    source: Huaxing
    target: Auth

    @property
    def client(self) -> TestClient:
        return self.source.client


@pytest.fixture
def transfer(huaxing: Huaxing) -> TransferCase:
    client, token = huaxing.client, huaxing.token
    target = create_workspace(client, token, "red61-dest", "独立目标厂")["id"]
    for template in (ROLE_A, ROLE_B):
        create_role(client, huaxing.admin, template)
    return TransferCase(huaxing, headers(token, target))


def objects(value: Any) -> Iterator[JsonObject]:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from objects(item)
    elif isinstance(value, list):
        for item in value:
            yield from objects(item)


def role_definition(package: JsonObject, code: str) -> JsonObject:
    (definition,) = (
        row for row in objects(package["sections"]["roles"])
        if row.get("code") == code and "permissions" in row
    )
    return definition


def assert_role(package: JsonObject, template: JsonObject) -> None:
    definition = role_definition(package, template["code"])
    assert definition["name"] == template["name"]
    assert definition["data_scope"] == template["data_scope"]
    assert sorted(definition["permissions"]) == template["permissions"]


def exported(
    client: TestClient, auth: Auth, sections: list[str],
) -> tuple[JsonObject, Response]:
    response = client.post(EXPORTS, headers=auth, json={"sections": sections})
    assert_status(response, 201)
    receipt = response.json()
    assert receipt["id"] > 0 and receipt["version"] > 0 and receipt["status"]
    download = client.get(f"{EXPORTS}/{receipt['id']}/download", headers=auth)
    assert_status(download, 200)
    package = download.json()
    assert set(package) == {"schema_version", "sections"} and package["schema_version"] == 1
    assert set(package["sections"]) == set(sections)
    return package, download


def upload(client: TestClient, auth: Auth, content: bytes) -> Response:
    return client.post(PREVIEWS, headers=auth, files={
        "file": ("factory.json", content, "application/json"),
    })


def preview(client: TestClient, auth: Auth, content: bytes) -> JsonObject:
    result = upload(client, auth, content)
    assert_status(result, 201)
    receipt = result.json()
    assert receipt["id"] > 0 and receipt["version"] > 0 and receipt["status"]
    assert {"changes", "conflicts"} <= receipt.keys()
    return receipt


def apply(client: TestClient, auth: Auth, receipt: JsonObject, **extra: Any) -> Response:
    return client.post(f"{PREVIEWS}/{receipt['id']}/apply", headers=auth, json={
        "version": receipt["version"], **extra,
    })


def read_users(client: TestClient, auth: Auth) -> list[JsonObject]:
    response = client.get(USERS, headers=auth)
    assert_status(response, 200)
    return response.json()


def test_ac05_download_projects_config_without_source_records_secrets_or_people(
    transfer: TransferCase,
) -> None:
    case, client = transfer, transfer.client
    seed = case.source
    dept = create_department(client, seed.admin, "禁止迁移的源厂试制部门")
    role = create_role(client, seed.admin, {
        "code": "migration-scoped-reader", "name": "迁厂行域模板", "data_scope": "CUSTOM_DEPT",
        "permissions": ["knowledge:read"], "custom_dept_ids": [dept["id"]],
    })
    create_employee(client, seed.admin, employee_payload(FAKE_MEMBER, dept["id"], role["id"]))
    assert_status(client.put(MODEL_SETTINGS, headers=seed.admin, json={
        "base_url": "https://red61-source-model.invalid/v1",
        "model_name": "red61-source-model", "api_key": FAKE_API_KEY,
    }), 200, 204)
    chair = seed.sign_in(CHAIR)

    package, download = exported(client, seed.admin, SECTIONS)
    for section in ("industry", "ontology", "metrics", "rules", "guides", "roles"):
        assert package["sections"][section], f"{section} 缺少华兴的配置投影"
    for template in (ROLE_A, ROLE_B):
        assert_role(package, template)
    forbidden_keys = {
        "id", "workspaceid", "userid", "owneruserid", "bounduserid", "departmentid",
        "customdeptids", "actorid", "authversion", "username", "password", "passwordhash",
        "accesstoken", "apikey", "credentials", "appsecret", "secret", "rawrows",
        "originalcontent", "objectkey", "storagekey", "documentid", "sourcebatchid",
        "outbox", "receiptno", "sql", "script",
    }
    assert not any(
        key.lower().replace("_", "").replace("-", "") in forbidden_keys
        for item in objects(package) for key in item
    ), "配置包携带禁止迁移的字段"
    exported_text = dumps(package, ensure_ascii=False)
    assert_no_plaintext(
        exported_text, FAKE_API_KEY, EMPLOYEE_PASSWORD, seed.token, FAKE_MEMBER,
        login(client, FAKE_MEMBER, EMPLOYEE_PASSWORD)["access_token"],
        *(row["initial_password"] for row in seed.seed["accounts"] if row["initial_password"]),
    )
    assert all(probe not in exported_text for probe in (
        "华兴样例客户甲", "华兴样例客户乙", "HX-SO-CASH-A", "HX-BANK-500000",
        "HX-HT002 机密底价协议.pdf", "保密结算底价", "red61-source-model.invalid", "%PDF",
    ))
    assert_status(client.post(EXPORTS, headers=chair, json={"sections": SECTIONS}), 403)
    path = download.request.url.path
    assert_status(client.get(path, headers=chair), 403)
    assert_status(client.get(path, headers=case.target), 404)
    assert_status(client.get(path), 401)
    history = client.get(HISTORY, headers=seed.admin)
    assert_status(history, 200)
    assert history.json()["items"]
    record = history.json()["items"][0]
    detail = f"{HISTORY}/{record['id']}"
    assert_status(client.get(detail, headers=seed.admin), 200)
    assert_status(client.get(detail, headers=case.target), 404)
    assert_status(client.get(HISTORY, headers=chair), 403)


def test_ac05_rejects_nested_content_then_imports_once_without_transferring_authority(
    transfer: TransferCase,
) -> None:
    case, client = transfer, transfer.client
    package, original = exported(client, case.source.admin, ["roles"])
    content = original.content
    dept = create_department(client, case.target, "目标厂已有部门")
    employee_role = create_role(client, case.target, {**ROLE_A, "code": "dest-reader"})
    target_reader = "red61-target-reader"
    create_employee(client, case.target, employee_payload(target_reader, dept["id"], employee_role["id"]))
    target_session = login(client, target_reader, EMPLOYEE_PASSWORD)
    reader = headers(target_session["access_token"], case.target["X-Workspace-Id"])
    assert_status(client.get(f"{API}/auth/me", headers=reader), 200)
    target_before, _ = exported(client, case.target, ["roles"])
    users_before = read_users(client, case.target)
    initial = preview(client, case.target, content)
    assert initial["changes"] and not initial["conflicts"]
    assert exported(client, case.target, ["roles"])[0] == target_before

    for key, value in (
        ("workspace_id", 2147483647),
        ("custom_dept_ids", [2147483647]),
        ("credentials", {"api_key": INJECTION}),
        ("script", f"throw new Error('{INJECTION}')"),
        ("permissions", [f"unregistered:{INJECTION}"]),
    ):
        changed = deepcopy(package)
        role_definition(changed, ROLE_B["code"])[key] = value
        denied = upload(client, case.target, dumps(changed).encode("utf-8"))
        assert_status(denied, 422)
        assert isinstance(denied.json()["detail"], str)
        assert_no_plaintext(denied.text, INJECTION)
    assert exported(client, case.target, ["roles"])[0] == target_before
    assert_status(upload(client, case.source.sign_in(CHAIR), content), 403)
    assert_status(upload(client, reader, content), 403)
    assert_status(apply(client, reader, initial), 403)
    foreign = client.post(f"{PREVIEWS}/{initial['id']}/apply", headers=case.source.admin,
                          json={"version": initial["version"]})
    assert_status(foreign, 404)
    assert_status(apply(client, case.target, initial, workspace_id=case.source.workspace), 422)

    applied = apply(client, case.target, initial)
    assert_status(applied, 200)
    assert applied.json()["status"] == "applied"
    target_after, _ = exported(client, case.target, ["roles"])
    for role in (ROLE_A, ROLE_B):
        assert_role(target_after, role)
    assert read_users(client, case.target) == users_before
    history = client.get(HISTORY, headers=case.target)
    assert_status(history, 200)
    assert history.json()["items"]
    record = history.json()["items"][0]
    assert_status(client.get(f"{HISTORY}/{record['id']}", headers=case.target), 200)
    assert_status(client.get(f"{HISTORY}/{record['id']}", headers=case.source.admin), 404)

    repeated = preview(client, case.target, content)
    assert repeated["id"] != initial["id"] and not repeated["conflicts"]
    outcome = apply(client, case.target, repeated)
    assert_status(outcome, 200)
    assert outcome.json()["status"] == "unchanged"
    assert exported(client, case.target, ["roles"])[0] == target_after
    assert read_users(client, case.target) == users_before


def test_ac05_target_edit_after_preview_refuses_the_entire_pack(transfer: TransferCase) -> None:
    case, client = transfer, transfer.client
    _, download = exported(client, case.source.admin, ["roles"])
    expected = preview(client, case.target, download.content)
    assert expected["changes"] and not expected["conflicts"]
    local = {**ROLE_B, "name": "目标厂本地维护的工艺职责"}
    create_role(client, case.target, local)
    before, _ = exported(client, case.target, ["roles"])
    assert_role(before, local)
    denied = apply(client, case.target, expected)
    assert_status(denied, 409)
    assert exported(client, case.target, ["roles"])[0] == before
    conflicting = preview(client, case.target, download.content)
    assert conflicting["conflicts"]
    assert_status(apply(client, case.target, conflicting), 409)
    after, _ = exported(client, case.target, ["roles"])
    assert after == before
    assert not any(row.get("code") == ROLE_A["code"] for row in objects(after["sections"]["roles"]))


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac05_pg_same_preview_has_one_effect_under_real_lock_wait(transfer: TransferCase) -> None:
    case, client = transfer, transfer.client
    factory = case.source.sessions
    if factory.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    _, download = exported(client, case.source.admin, ["roles"])
    staged = preview(client, case.target, download.content)
    users_before = read_users(client, case.target)
    winner, loser = race_commits(factory, lambda: apply(client, case.target, staged))
    assert_status(winner, 200)
    assert winner.json()["status"] == "applied"
    assert_status(loser, 409)

    target, _ = exported(client, case.target, ["roles"])
    for role in (ROLE_A, ROLE_B):
        assert_role(target, role)
    assert read_users(client, case.target) == users_before
    replay = preview(client, case.target, download.content)
    repeated = apply(client, case.target, replay)
    assert_status(repeated, 200)
    assert repeated.json()["status"] == "unchanged"
