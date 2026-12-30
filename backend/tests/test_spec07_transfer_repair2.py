"""原生配置经脱敏迁出后的编号、语义和冲突保护。"""

from sqlalchemy import select

from app.modules.fde_checklist.models import ChecklistItem
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.system.models import Role
from app.modules.transfer_pack.models import PortableKey
from tests.test_spec07_transfer_protected import (  # noqa: F401
    TransferCase,
    apply,
    exported,
    huaxing_fixture,
    preview,
    transfer,
    upload,
)
from tests.test_system_contract import assert_status


def test_export_never_reuses_free_role_codes_and_rejects_noncanonical_upload(transfer: TransferCase) -> None:  # noqa: F811
    probe = "local_customer_project_canary"
    with transfer.source.sessions.begin() as db:
        db.add(Role(workspace_id=transfer.source.workspace, code=probe, name="质检模板", data_scope="DEPT_ONLY"))
    package, download = exported(transfer.client, transfer.source.admin, ["roles"])
    assert probe not in download.text
    from json import dumps

    package["sections"]["roles"][0]["code"] = probe
    denial = upload(transfer.client, transfer.target, dumps(package).encode())
    assert_status(denial, 422)
    assert probe not in denial.text


def test_approved_enum_values_remain_usable_in_target_form(transfer: TransferCase) -> None:  # noqa: F811
    from ontology_core.objects import ObjectDefinition

    probe = "native_customer_object_canary"
    with transfer.source.sessions.begin() as db:
        obj = BusinessObject(workspace_id=transfer.source.workspace, name="状态检查", code=probe, active=True, version=1)
        db.add(obj)
        db.flush()
        db.add(ObjectVersion(object_id=obj.id, version=1, actor_id=transfer.source.seed["accounts"][0]["user_id"],
                             definition={"name": obj.name, "fields": [
                                 {"code": "native_status", "name": "状态", "kind": "enum",
                                  "options": ["待检", "合格", "不合格"], "required": True},
                             ], "capabilities": ["Supplementable"], "form_fields": ["native_status"]}))
    package, download = exported(transfer.client, transfer.source.admin, ["ontology"])
    assert probe not in download.text and "native_status" not in download.text
    custom = next(row for row in package["sections"]["ontology"] if row["fields"][0]["kind"] == "enum")
    assert custom["fields"][0]["options"] == ["待检", "合格", "不合格"]
    staged = preview(transfer.client, transfer.target, download.content)
    assert_status(apply(transfer.client, transfer.target, staged), 200)
    with transfer.source.sessions() as db:
        saved = db.execute(select(BusinessObject.active, ObjectVersion.definition).join(ObjectVersion).where(
            BusinessObject.workspace_id == int(transfer.target["X-Workspace-Id"]), BusinessObject.code == custom["code"],
        )).one()
        assert saved.active
        form = ObjectDefinition.model_validate({key: value for key, value in saved.definition.items() if key != "active"})
        field = form.form_fields[0]
        assert form.validate_form({field: "合格"}) == {field: "合格"}


def test_unportable_milestone_stays_in_review_and_requires_a_real_local_binding(transfer: TransferCase) -> None:  # noqa: F811
    client = transfer.client
    target = int(transfer.target["X-Workspace-Id"])
    with transfer.source.sessions.begin() as db:
        db.add(ChecklistItem(workspace_id=transfer.source.workspace, title="专有质检合同标识",
                             guide="内部合同项目数据", stage_code="quality", sort_order=900))
    package, download = exported(client, transfer.source.admin, ["milestones"])
    portable = next(row for row in package["sections"]["milestones"] if row["sort_order"] == 900)
    assert "内部合同项目数据" not in download.text
    assert portable["needs_local_review"] is True
    code = portable["code"]
    stage = preview(client, transfer.target, download.content)
    assert any(item["code"] == code and item["needs_local_review"] for item in stage["changes"])
    assert_status(apply(client, transfer.target, stage), 200)
    with transfer.source.sessions.begin() as db:
        assert db.scalar(select(ChecklistItem.id).where(
            ChecklistItem.workspace_id == target, ChecklistItem.sort_order == 900,
        )) is None
        local = ChecklistItem(workspace_id=target, title="本地质量复检",
                              guide="按本地质检规程复核来料。", stage_code="quality", sort_order=900)
        db.add(local)
        db.flush()
        target_id = local.id
    root = "/api/v1/transfer-pack/local-review"
    path = root + f"/milestones/{code}/binding"
    fetched = client.get(path.removesuffix("/binding"), headers=transfer.target)
    assert_status(fetched, 200)
    detail = fetched.json()
    candidate = next(item for item in detail["candidates"] if item["id"] == target_id)
    form = {"target_id": target_id, "review_version": detail["version"], "revision": candidate["revision"]}
    assert_status(client.put(path, headers=transfer.source.admin, json=form), 404)
    assert_status(client.put(path, headers=transfer.target, json={**form, "target_id": target_id + 10000}), 422)
    bound = client.put(path, headers=transfer.target, json=form)
    assert_status(bound, 200)
    assert bound.json()["status"] == "bound"
    with transfer.source.sessions.begin() as db:
        db.get_one(ChecklistItem, target_id).deletion_pending = True
    items = client.get(root, headers=transfer.target).json()["items"]
    assert next(item for item in items if item["code"] == code)["status"] == "pending"


def test_retired_portable_key_reports_conflict_before_apply(transfer: TransferCase) -> None:  # noqa: F811
    from app.modules.rule_assets.models import Asset

    package, download = exported(transfer.client, transfer.source.admin, ["guides"])
    source = next(row for row in package["sections"]["guides"] if row.get("needs_local_review") is None)
    imported = preview(transfer.client, transfer.target, download.content)
    assert_status(apply(transfer.client, transfer.target, imported), 200)
    with transfer.source.sessions.begin() as db:
        key = db.scalar(select(PortableKey).where(
            PortableKey.workspace_id == int(transfer.target["X-Workspace-Id"]), PortableKey.code == source["code"],
        ))
        assert key is not None
        db.get_one(Asset, key.native_id).status = "disabled"
    staged = preview(transfer.client, transfer.target, download.content)
    assert any(item["code"] == source["code"] for item in staged["conflicts"])
    assert_status(apply(transfer.client, transfer.target, staged), 409)
