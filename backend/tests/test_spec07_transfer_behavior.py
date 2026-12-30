"""全选段回读及迁厂容量取样夹具。"""

from time import perf_counter

import pytest
from sqlalchemy import insert, text
from sqlalchemy.orm import Session

from app.modules.fde_checklist.models import ChecklistItem
from app.modules.system.models import Role, RolePermission
from tests.test_spec07_margin_behavior import sampling_log
from tests.test_spec07_margin_protected import DIRECTOR, POLICY
from tests.test_spec07_transfer_protected import (  # noqa: F401
    EXPORTS,
    SECTIONS,
    TransferCase,
    apply,
    exported,
    huaxing_fixture,
    preview,
    transfer,
)
from tests.test_system_contract import (
    EMPLOYEE_PASSWORD,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    headers,
    login,
)


def test_ac05_native_configuration_sections_import_as_local_config(transfer: TransferCase) -> None:  # noqa: F811
    source, contents = exported(transfer.client, transfer.source.admin, SECTIONS)
    staged = preview(transfer.client, transfer.target, contents.content)
    assert not staged["conflicts"]
    for category in ("rules", "guides", "roles"):
        assert any(change["section"] == category for change in staged["changes"])
    applied = apply(transfer.client, transfer.target, staged)
    assert_status(applied, 200)
    target, _ = exported(transfer.client, transfer.target, SECTIONS)
    for section in SECTIONS:
        assert target["sections"][section] == source["sections"][section]
    outcome = apply(transfer.client, transfer.target, preview(transfer.client, transfer.target, contents.content))
    assert_status(outcome, 200)
    assert outcome.json()["status"] == "unchanged"


def test_ac05_margin_policy_is_portable_as_a_draft_until_local_signoff(transfer: TransferCase) -> None:  # noqa: F811
    director = transfer.source.sign_in(DIRECTOR)
    response = transfer.client.put(POLICY, headers=director, json={
        "version": 1, "basis": "invoice", "include_expedite": False, "redline": "0.125",
    })
    assert_status(response, 200)
    data, download = exported(transfer.client, transfer.source.admin, ["metrics"])
    (policy,) = [row for row in data["sections"]["metrics"] if row["code"] == "order_margin_policy"]
    assert policy == {"code": "order_margin_policy", "basis": "invoice",
                      "include_expedite": False, "redline": "0.125"}
    receipt = preview(transfer.client, transfer.target, download.content)
    assert_status(apply(transfer.client, transfer.target, receipt), 200)
    assert exported(transfer.client, transfer.target, ["metrics"])[0] == data
    dept = create_department(transfer.client, transfer.target, "目标工厂财务")
    role = create_role(transfer.client, transfer.target, {
        "code": "margin-target-approver", "name": "目标工厂口径裁决员",
        "data_scope": "ALL", "permissions": ["margin:read", "margin:decide"],
    })
    name = "target-approver"
    create_employee(transfer.client, transfer.target, employee_payload(name, dept["id"], role["id"]))
    session = login(transfer.client, name, EMPLOYEE_PASSWORD)
    auth = headers(session["access_token"], transfer.target["X-Workspace-Id"])
    active = transfer.client.get(POLICY, headers=auth)
    draft = transfer.client.get(POLICY + "/transfer-draft", headers=auth)
    assert_status(active, 200)
    assert_status(draft, 200)
    assert active.json()["basis"] == "contract" and draft.json()["basis"] == "invoice"
    assert_status(transfer.client.put(POLICY, headers=auth, json=draft.json()), 200)
    assert transfer.client.get(POLICY + "/transfer-draft", headers=auth).json() is None


def stage_transfer_sample(db: Session, workspace: int) -> None:
    """加入 1,000 项稳定业务编号配置，接近 10 MiB，保留已有沙箱资料探针。"""
    role_ids = db.scalars(insert(Role).returning(Role.id), [
        {"workspace_id": workspace, "code": f"perf-role-{index:04}", "name": f"质检权限模板 {index}",
         "data_scope": "DEPT_ONLY"}
        for index in range(300)
    ]).all()
    db.execute(insert(RolePermission), [
        {"role_id": role, "permission_code": "knowledge:read"} for role in role_ids
    ])
    db.execute(insert(ChecklistItem), [
        {"workspace_id": workspace, "stage_code": "quality", "title": f"质检实施节点 {index}",
         "guide": "请核对投产条件。" * 600, "tool_path": "/data/quality", "sort_order": 1000 + index}
        for index in range(700)
    ])


def stage_transfer_history_sample(db: Session, workspace: int, actor: int) -> None:
    """生成十万条真实历史行，供受权分页和状态筛选取样。"""
    db.execute(text("""
        INSERT INTO transfer_pack_record
          (workspace_id, actor_id, kind, status, version, package, section_codes,
           changes, conflicts, diff, created_at, updated_at)
        SELECT :workspace, :actor, 'export', 'exported', 1,
           '{"schema_version":1,"sections":{"roles":[]}}', '["roles"]', '[]', '[]', '[]',
           TIMESTAMPTZ '2026-01-01 00:00:00+00' + make_interval(secs => sample),
           TIMESTAMPTZ '2026-01-01 00:00:00+00' + make_interval(secs => sample)
        FROM generate_series(1, 100000) AS seed(sample)
    """), {"workspace": workspace, "actor": actor})


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac05_pg_transfer_sample(transfer: TransferCase) -> None:  # noqa: F811
    with transfer.source.sessions.begin() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("通过仓库独占 PostgreSQL 插件运行")
        stage_transfer_sample(db, transfer.source.workspace)
    client = transfer.client
    began = perf_counter()
    result = client.post(EXPORTS, headers=transfer.source.admin, json={"sections": ["roles", "milestones"]})
    assert_status(result, 201)
    download = client.get(f"{EXPORTS}/{result.json()['id']}/download", headers=transfer.source.admin)
    assert_status(download, 200)
    sampling_log("导出首次取样", [perf_counter() - began])
    assert 9 * 1024 * 1024 < len(download.content) <= 10 * 1024 * 1024
    data = download.json()["sections"]
    assert sum(row["code"].startswith("perf-role-") for row in data["roles"]) == 300
    assert sum(row["title"].startswith("质检实施节点") for row in data["milestones"]) == 700
    began = perf_counter()
    change = preview(client, transfer.target, download.content)
    sampling_log("预览首次取样", [perf_counter() - began])
    began = perf_counter()
    result = apply(client, transfer.target, change)
    assert_status(result, 200)
    sampling_log("应用首次取样", [perf_counter() - began])
    assert result.json()["status"] == "applied"
    target, _ = exported(client, transfer.target, ["roles", "milestones"])
    assert target["sections"] == data
