"""全选段回读及迁厂容量取样夹具。"""

from concurrent.futures import ThreadPoolExecutor
from json import dumps
from time import perf_counter

import pytest
from fastapi import FastAPI
from sqlalchemy import insert, select, text, update
from sqlalchemy.orm import Session

from app.modules.fde_checklist.models import ChecklistItem
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.system.models import Role, RolePermission, User
from app.spec07_ports import ConnectorDefinition
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.test_spec07_margin_behavior import sampling_log
from tests.test_spec07_margin_protected import DIRECTOR, POLICY
from tests.test_spec07_transfer_protected import (  # noqa: F401
    EXPORTS,
    HISTORY,
    SECTIONS,
    TransferCase,
    apply,
    exported,
    huaxing_fixture,
    preview,
    race_commits,
    transfer,
    upload,
)
from tests.test_system_contract import (
    EMPLOYEE_PASSWORD,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
)


def test_ac05_freely_named_config_and_empty_guide_are_safe_to_export(transfer: TransferCase) -> None:  # noqa: F811
    probe = "REPAIR-TRANSFER-INTERNAL-QUOTE-CANARY"
    with transfer.source.sessions.begin() as db:
        db.add_all([
            ChecklistItem(workspace_id=transfer.source.workspace, title=probe, guide="", stage_code="quality"),
            ChecklistItem(workspace_id=transfer.source.workspace, title=probe, guide=probe, stage_code="quality"),
        ])
    content, response = exported(transfer.client, transfer.source.admin, ["milestones"])
    assert probe not in response.text
    definitions = content["sections"]["milestones"]
    assert len({item["code"] for item in definitions}) == len(definitions)


def test_ac05_uninstalled_connector_definition_is_refused_at_preview(transfer: TransferCase) -> None:  # noqa: F811
    data = (b'{"schema_version":1,"sections":{"industry":{"packs":[],"connectors":'
            b'[{"code":"other","kind":"unsupported-vendor","version":1,"fields":{"amount":"number"}}]}}}')
    response = upload(transfer.client, transfer.target, data)
    assert_status(response, 422)
    assert "unsupported-vendor" not in response.text


def test_ac05_preview_can_resume_in_its_target_workspace(transfer: TransferCase) -> None:  # noqa: F811
    _, package = exported(transfer.client, transfer.source.admin, ["roles"])
    staged = preview(transfer.client, transfer.target, package.content)
    path = "/api/v1/transfer-pack/previews/" + str(staged["id"])
    resumed = transfer.client.get(path, headers=transfer.target)
    assert_status(resumed, 200)
    assert resumed.json() == staged
    assert_status(transfer.client.get(path, headers=transfer.source.admin), 404)


def test_ac05_connectors_can_bind_only_matching_target_configuration(
    transfer: TransferCase, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    app = transfer.client.app
    assert isinstance(app, FastAPI)

    class ConfiguredPort:
        def template_fields(self, db, context):
            return {"feishu_bitable": {"amount": "number"}}

        def definitions(self, db, context):
            return [ConnectorDefinition(code="local-ledger", kind="feishu_bitable",
                                        version=13, fields={"amount": "number"})]

    monkeypatch.setattr(app.state, "external_actions", ConfiguredPort())
    bundle, download = exported(transfer.client, transfer.source.admin, ["industry"])
    opaque_code = bundle["sections"]["industry"]["connectors"][0]["code"]
    assert opaque_code != "local-ledger" and "local-ledger" not in download.text
    staged = preview(transfer.client, transfer.target, download.content)
    assert_status(apply(transfer.client, transfer.target, staged), 200)
    root = "/api/v1/transfer-pack/connector-templates"
    template = transfer.client.get(root, headers=transfer.target).json()[0]
    assert template["status"] == "pending_binding" and template["bound_code"] is None
    path = root + f"/{opaque_code}/binding"
    assert_status(transfer.client.put(path, headers=transfer.source.admin, json={"target_code": "local-ledger"}), 404)
    assert_status(transfer.client.put(path, headers=transfer.target, json={"target_code": "unknown"}), 422)
    accepted = transfer.client.put(path, headers=transfer.target, json={"target_code": "local-ledger"})
    assert_status(accepted, 200)
    assert accepted.json() == {"code": opaque_code, "bound_code": "local-ledger", "status": "configured"}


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
    """加入 1,000 项配置及不可迁出的自由文本探针。"""
    role_ids = db.scalars(insert(Role).returning(Role.id), [
        {"workspace_id": workspace, "code": f"perf-role-{index:04}", "name": f"质检权限模板 {index}",
         "data_scope": "DEPT_ONLY"}
        for index in range(300)
    ]).all()
    db.execute(insert(RolePermission), [
        {"role_id": role, "permission_code": "knowledge:read"} for role in role_ids
    ])
    object_ids = db.scalars(insert(BusinessObject).returning(BusinessObject.id, sort_by_parameter_order=True), [
        {"workspace_id": workspace, "code": f"private_perf_{index:04}", "name": "PERF-PRIVATE-NOTE-REPAIR1",
         "active": True, "version": 1} for index in range(700)
    ]).all()
    fields = [
        {"code": f"status_{index}", "name": "本地质检状态", "kind": "enum", "required": True,
         "options": ["待检", "合格", "不合格", "待处理", "进行中", "已完成", "已取消", "未开始",
                     "未审核", "已审核", "启用", "停用", "普通", "加急", "正常", "异常"]}
        for index in range(46)
    ]
    definition = {"name": "合成质检表单", "active": True, "fields": fields, "capabilities": ["Supplementable"],
                  "form_fields": [field["code"] for field in fields]}
    actor = db.scalar(select(User.id).where(User.workspace_id == workspace).order_by(User.id).limit(1))
    assert actor is not None
    db.execute(insert(ObjectVersion), [
        {"object_id": identifier, "version": 1, "actor_id": actor, "definition": definition}
        for identifier in object_ids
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
    samples: dict[str, list[float]] = {key: [] for key in (
        "导出", "首次预览", "首次应用及回读", "重导预览", "重导应用", "冲突预览", "冲突拒绝",
    )}
    for index in range(105):
        elapsed: dict[str, float] = {}
        start = perf_counter()
        package, download = exported(client, transfer.source.admin, ["roles", "ontology"])
        elapsed["导出"] = perf_counter() - start
        data = package["sections"]
        assert 9 * 1024 * 1024 <= len(download.content) <= 10 * 1024 * 1024
        assert "PERF-PRIVATE-NOTE-REPAIR1" not in download.text and "private_perf_" not in download.text
        assert sum(row["code"].startswith("p_") for row in data["roles"]) == 300
        assert sum(row["code"].startswith("p_") and row["active"] for row in data["ontology"]) == 700
        workspace = create_workspace(client, transfer.source.token, f"transfer-perf-{index}", "迁厂性能目标")["id"]
        target = headers(transfer.source.token, workspace)
        start = perf_counter()
        change = preview(client, target, download.content)
        elapsed["首次预览"] = perf_counter() - start
        start = perf_counter()
        result = apply(client, target, change)
        assert_status(result, 200)
        assert result.json()["status"] == "applied"
        assert exported(client, target, ["roles", "ontology"])[0]["sections"] == data
        elapsed["首次应用及回读"] = perf_counter() - start
        start = perf_counter()
        repeated = preview(client, target, download.content)
        elapsed["重导预览"] = perf_counter() - start
        start = perf_counter()
        unchanged = apply(client, target, repeated)
        assert_status(unchanged, 200)
        assert unchanged.json()["status"] == "unchanged"
        elapsed["重导应用"] = perf_counter() - start
        data["roles"][0]["name"] = "财务查阅模板"
        altered = dumps(package, ensure_ascii=False, separators=(",", ":")).encode()
        start = perf_counter()
        conflict = preview(client, target, altered)
        elapsed["冲突预览"] = perf_counter() - start
        assert conflict["conflicts"]
        start = perf_counter()
        assert_status(apply(client, target, conflict), 409)
        elapsed["冲突拒绝"] = perf_counter() - start
        if index >= 5:
            for label, seconds in elapsed.items():
                samples[label].append(seconds)
    for key, values in samples.items():
        sampling_log(key, values, budgets=(8, 12, 15) if "应用" in key else (3, 4, 5))


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac05_pg_transfer_history_pages_sample(transfer: TransferCase) -> None:  # noqa: F811
    with transfer.source.sessions.begin() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("通过仓库独占 PostgreSQL 插件运行")
        actor = transfer.source.seed["accounts"][0]["user_id"]
        stage_transfer_history_sample(db, transfer.source.workspace, actor)
        stage_transfer_history_sample(db, int(transfer.target["X-Workspace-Id"]), actor)
    for label, filters in (
        ("历史首屏", {"limit": 20}),
        ("历史状态时间筛选", {"limit": 20, "status": "exported",
          "from": "2026-01-01T00:00:00Z", "to": "2026-01-03T00:00:00Z"}),
        ("历史翻页", {"limit": 20, "offset": 20000}),
    ):
        measured = []
        for index in range(105):
            start = perf_counter()
            response = transfer.client.get(HISTORY, headers=transfer.source.admin, params=filters)
            elapsed = perf_counter() - start
            assert_status(response, 200)
            page = response.json()
            assert page["total"] == 100_000 and len(page["items"]) == 20
            assert page["items"][0]["id"] == 100_000 - int(filters.get("offset", 0))
            if index >= 5:
                measured.append(elapsed)
        sampling_log(label, measured, budgets=(0.8, 0.95, 1))


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac05_pg_ordinary_milestone_edit_invalidates_waiting_apply(transfer: TransferCase) -> None:  # noqa: F811
    sessions = transfer.source.sessions
    if sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    _, package = exported(transfer.client, transfer.source.admin, ["milestones", "roles"])
    staged = preview(transfer.client, transfer.target, package.content)
    workspace = int(transfer.target["X-Workspace-Id"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions.begin() as holder:
            holder.execute(update(ChecklistItem).where(ChecklistItem.workspace_id == workspace)
                           .values(guide="正在由普通写入者维护的目标厂指引"))
            waiting = pool.submit(apply, transfer.client, transfer.target, staged)
            wait_for_blocked_session(sessions, backend_pid(holder))
        assert_status(waiting.result(timeout=10), 409)
    roles, _ = exported(transfer.client, transfer.target, ["roles"])
    assert roles["sections"]["roles"] == []


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac05_pg_same_preview_100_concurrent_pairs(transfer: TransferCase) -> None:  # noqa: F811
    if transfer.source.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    samples: dict[int, list[float]] = {200: [], 409: []}
    for number in range(105):
        config = {"schema_version": 1, "sections": {"roles": [{
            "code": f"race-role-{number:03}", "name": "质检查阅模板",
            "data_scope": "DEPT_ONLY", "permissions": ["knowledge:read"],
        }]}}
        sheet = preview(transfer.client, transfer.target, dumps(config).encode())

        def submit(form=sheet, measured=number >= 5):
            start = perf_counter()
            response = apply(transfer.client, transfer.target, form)
            if measured and response.status_code in samples:
                samples[response.status_code].append(perf_counter() - start)
            return response

        first, second = race_commits(transfer.source.sessions, submit)
        assert_status(first, 200)
        assert first.json()["status"] == "applied"
        assert_status(second, 409)
    assert len(samples[200]) == len(samples[409]) == 100
    roles, _ = exported(transfer.client, transfer.target, ["roles"])
    assert sum(item["code"].startswith("race-role-") for item in roles["sections"]["roles"]) == 105
    for status, values in samples.items():
        sampling_log(f"迁厂预览并发 HTTP {status}", values, budgets=(1, 1.5, 2))
