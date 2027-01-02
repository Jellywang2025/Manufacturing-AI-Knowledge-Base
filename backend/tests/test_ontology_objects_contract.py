"""AC-02：业务对象和轻表单沿同一权限范围读写。"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.modules.system.models import DataScope, Role, RolePermission, Workspace
from tests.knowledge_qa_support import qa_database
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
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

OBJECTS = f"{API}/ontology/objects"
FORMS = f"{API}/ontology/forms"


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.slow)])
def client_admin(
    request: pytest.FixtureRequest, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, str]]:
    with qa_database() if request.param == "postgres" else nullcontext() as url:
        if url is not None:
            monkeypatch.setenv("DATABASE_URL", url)
        with open_client() as client:
            yield client, admin_token(client, isolated_env)


def test_ac02_scoped_form_does_not_escape_its_object(client_admin: tuple[TestClient, str]) -> None:
    client, token = client_admin
    workspace = create_workspace(client, token, "calibration", "校准工厂")["id"]
    admin = headers(token, workspace)
    graph = client.get(f"{OBJECTS}/graph", headers=admin)
    assert_status(graph, 200)
    assert set(graph.json()["capabilities"]) == {
        "Reconcilable", "Supplementable", "RulableMetric", "EvidenceLinkable", "CommitmentTrackable",
    }
    assert any(row["code"] == "shipments" and "RulableMetric" in row["capabilities"] for row in graph.json()["objects"])
    cost = next(row for row in graph.json()["objects"] if row["code"] == "order_margin_cost")
    assert cost["built_in"] and {"Supplementable", "RulableMetric", "EvidenceLinkable"} <= set(cost["capabilities"])
    assert "cost" in cost["form_fields"] and cost["relations"][0]["target"] == "sales_orders"
    assert_status(client.post(OBJECTS, headers=admin, json={
        "code": "order_margin_cost", "name": "重复毛利成本", "fields": [],
    }), 409)
    quality = create_department(client, admin, "质检组")["id"]
    other = create_department(client, admin, "包装组")["id"]
    role = create_role(client, admin, role_payload("DEPT_ONLY", permissions=[
        "ontology:object:read", "ontology:form:submit",
    ]))["id"]
    create_employee(client, admin, employee_payload("inspector", quality, role))
    create_employee(client, admin, employee_payload("packer", other, role))
    inspector = headers(login(client, "inspector", EMPLOYEE_PASSWORD)["access_token"], workspace)
    assert "order_margin_cost" not in client.get(f"{OBJECTS}/graph", headers=inspector).text
    packer = headers(login(client, "packer", EMPLOYEE_PASSWORD)["access_token"], workspace)
    definition = {
        "name": "计量器具校准", "department_id": quality,
        "capabilities": ["Supplementable", "RulableMetric"],
        "fields": [
            {"code": "sample", "name": "器具号", "kind": "text", "required": True},
            {"code": "reading", "name": "读数", "kind": "number", "required": True},
            {"code": "checked_on", "name": "校准日", "kind": "date", "required": True},
            {"code": "outcome", "name": "判定", "kind": "enum", "options": ["合格", "复查"]},
        ],
        "relations": [{"code": "delivery", "name": "核对发货", "target": "shipments"}],
        "form_fields": ["sample", "reading", "checked_on", "outcome"],
    }
    response = client.post(OBJECTS, headers=admin, json={"code": "calibration", **definition})
    assert_status(response, 201)
    object_id = response.json()["id"]
    form = f"{FORMS}/{object_id}"
    assert_status(client.get(form, headers=packer), 404)
    visible = client.get(form, headers=inspector)
    assert_status(visible, 200)
    assert visible.json()["relations"] == []
    values = {"sample": "M-321", "reading": "20.01", "checked_on": "2026-12-29", "outcome": "合格"}
    payload = {"object_version": 1, "values": values}
    assert_status(client.post(f"{form}/entries", headers=packer, json=payload), 404)
    for invalid in (
        {key: value for key, value in values.items() if key != "sample"},
        {**values, "reading": "不是数值"}, {**values, "checked_on": "2026-02-30"},
        {**values, "outcome": "损坏"}, {**values, "child": {"reading": 99}},
    ):
        assert_status(client.post(f"{form}/entries", headers=inspector, json={**payload, "values": invalid}), 422)
    saved = client.post(f"{form}/entries", headers=inspector, json=payload)
    assert_status(saved, 201)
    assert saved.json()["values"] == values
    listed = client.get(f"{form}/entries", headers=inspector, params={"limit": 1})
    assert_status(listed, 200)
    assert listed.headers["X-Total-Count"] == "1"
    assert_status(client.get(f"{form}/entries/{saved.json()['id']}", headers=packer), 404)

    object_url = f"{OBJECTS}/{object_id}"
    edited = client.put(object_url, headers=admin, json={**definition, "version": 1, "name": "量具复校"})
    assert_status(edited, 200)
    assert_status(client.post(f"{form}/entries", headers=inspector, json=payload), 409)
    disabled = client.request("DELETE", object_url, headers=admin, json={"version": 2})
    assert_status(disabled, 200)
    assert_status(client.post(f"{form}/entries", headers=inspector, json={**payload, "object_version": 3}), 409)
    history = client.get(f"{object_url}/versions", headers=admin)
    assert_status(history, 200)
    assert [(item["version"], item["definition"]["active"]) for item in history.json()] == [(3, False), (2, True), (1, True)]
    other_space = create_workspace(client, token, "other-workshop", "另一工厂")["id"]
    assert_status(client.get(form, headers=headers(token, other_space)), 404)


def test_ac02_edit_keeps_existing_relation_to_disabled_target(client_admin: tuple[TestClient, str]) -> None:
    client, token = client_admin
    workspace = create_workspace(client, token, "linked-workshop", "对象关联工厂")["id"]
    admin = headers(token, workspace)
    target = client.post(OBJECTS, headers=admin, json={"code": "instrument", "name": "量具", "fields": []})
    assert_status(target, 201)
    relation = {"code": "verified_with", "name": "使用量具", "target": "instrument"}
    source = client.post(OBJECTS, headers=admin, json={
        "code": "inspection", "name": "点检", "fields": [], "relations": [relation],
    })
    assert_status(source, 201)
    assert_status(client.request("DELETE", f"{OBJECTS}/{target.json()['id']}", headers=admin, json={"version": 1}), 200)
    path = f"{OBJECTS}/{source.json()['id']}"
    detail = client.get(path, headers=admin)
    assert_status(detail, 200)
    assert detail.json()["relations"] == [relation]
    new_relation = {**relation, "code": "replacement", "name": "替代量具"}
    assert_status(client.put(path, headers=admin, json={
        "name": "量具点检", "fields": [], "version": detail.json()["version"],
        "relations": [relation, new_relation],
    }), 422)
    changed = client.put(path, headers=admin, json={
        "name": "量具点检", "fields": [], "version": detail.json()["version"], "relations": detail.json()["relations"],
    })
    assert_status(changed, 200)
    assert changed.json()["relations"] == [relation]
    audit = client.get(f"{API}/system/audit-logs", headers=admin, params={"action": "ontology.object.configure"})
    assert_status(audit, 200)
    for item in audit.json():
        assert set(item["diff"]["after"]) == {"active", "version"}
    assert audit.json()[0]["diff"] == {"before": {"active": True, "version": 1}, "after": {"active": True, "version": 2}}


@pytest.mark.slow
@pytest.mark.parametrize("client_admin", ["postgres"], indirect=True)
@pytest.mark.parametrize("change", ["permission", "data_scope"])
def test_ac02_form_rechecks_data_scope_and_permission_after_workspace_lock(
    client_admin: tuple[TestClient, str], change: str,
) -> None:
    client, token = client_admin
    workspace = create_workspace(client, token, "recheck-workshop", "复查工厂")["id"]
    admin = headers(token, workspace)
    department = create_department(client, admin, "维修组")["id"]
    role_id = create_role(client, admin, role_payload("DEPT_ONLY", permissions=[
        "ontology:object:read", "ontology:form:submit",
    ]))["id"]
    create_employee(client, admin, employee_payload("repair-clerk", department, role_id))
    actor = headers(login(client, "repair-clerk", EMPLOYEE_PASSWORD)["access_token"], workspace)
    created = client.post(OBJECTS, headers=admin, json={
        "code": "repair_check", "name": "维修部核查", "department_id": department,
        "capabilities": ["Supplementable"],
        "fields": [{"code": "number", "name": "维修单号", "required": True}], "form_fields": ["number"],
    })
    assert_status(created, 201)
    target = f"{FORMS}/{created.json()['id']}/entries"
    app = client.app
    assert isinstance(app, FastAPI)
    factory = app.state.session_factory
    with ThreadPoolExecutor(max_workers=1) as pool, factory() as changed:
        assert changed.get(Workspace, workspace, with_for_update=True) is not None
        pending = pool.submit(client.post, target, headers=actor, json={"object_version": 1, "values": {"number": "REP-7"}})
        wait_for_blocked_session(factory, backend_pid(changed))
        if change == "permission":
            changed.execute(delete(RolePermission).where(
                RolePermission.role_id == role_id, RolePermission.permission_code == "ontology:form:submit",
            ))
        else:
            role = changed.get(Role, role_id)
            assert role is not None
            role.data_scope = DataScope.SELF_ONLY
        changed.commit()
        response = pending.result(timeout=10)
    assert_status(response, 403 if change == "permission" else 404)
    listed = client.get(target, headers=admin)
    assert_status(listed, 200)
    assert listed.json() == []
