"""本地复核必须校对原生字段、关系及当前裁决。"""

from sqlalchemy import func, select

from app.modules.analytics.overview_service import business_date
from app.modules.ontology.metric_models import MetricCard, MetricDefinition, MetricVersion
from app.modules.ontology.object_models import BusinessObject, ObjectVersion
from app.modules.transfer_pack.models import LocalReview, PortableAlias
from tests.test_spec07_transfer_protected import (  # noqa: F401
    TransferCase,
    apply,
    exported,
    huaxing_fixture,
    preview,
    transfer,
)
from tests.test_system_contract import assert_status

REVIEW = "/api/v1/transfer-pack/local-review"


def native_object(db, workspace: int, actor: int, code: str, fields, *, related: str | None = None) -> int:
    obj = BusinessObject(workspace_id=workspace, name="现场表单", code=code, active=True, version=1)
    db.add(obj)
    db.flush()
    relations = [] if related is None else [{"code": "buyer", "name": "客户关联", "target": related}]
    db.add(ObjectVersion(object_id=obj.id, version=1, actor_id=actor, definition={
        "name": obj.name, "fields": fields, "relations": relations,
        "capabilities": ["Supplementable", "RulableMetric"], "form_fields": [field["code"] for field in fields],
    }))
    return obj.id


def field(code: str, kind: str, options=()) -> dict:
    return {"code": code, "name": "业务字段", "kind": kind, "required": True, "options": list(options)}


def test_local_enum_and_relation_must_match_declared_semantics(transfer: TransferCase) -> None:  # noqa: F811
    actor = transfer.source.seed["accounts"][0]["user_id"]
    workspace = int(transfer.target["X-Workspace-Id"])
    with transfer.source.sessions.begin() as db:
        native_object(db, transfer.source.workspace, actor, "source_inspection", [
            field("state", "enum", ("合格", "源厂试验项目代号")),
        ], related="customers")
        bad = native_object(db, workspace, actor, "unrelated_form", [
            field("stage", "enum", ("未开始", "已完成")),
        ], related="contracts")
        wrong_relation = native_object(db, workspace, actor, "unrelated_buyer", [
            field("stage", "enum", ("合格", "本厂复测项")),
        ], related="contracts")
        wrong_enum = native_object(db, workspace, actor, "unrelated_state", [
            field("stage", "enum", ("未开始", "已完成")),
        ], related="customers")
        good = native_object(db, workspace, actor, "local_inspection", [
            field("stage", "enum", ("合格", "本厂复测项")),
        ], related="customers")
    package, download = exported(transfer.client, transfer.source.admin, ["ontology"])
    with transfer.source.sessions() as db:
        code = db.execute(select(PortableAlias.code).where(
            PortableAlias.workspace_id == transfer.source.workspace,
            PortableAlias.kind == "object", PortableAlias.local_key == "source_inspection",
        )).scalar_one()
    [expected] = [row for row in package["sections"]["ontology"] if row["code"] == code]
    assert expected["needs_local_review"] is True
    assert "源厂试验项目代号" not in download.text
    assert expected["fields"][0]["options"] == ["合格", "本地取值待核 2"]
    stage = preview(transfer.client, transfer.target, download.content)
    assert_status(apply(transfer.client, transfer.target, stage), 200)
    route = f"{REVIEW}/ontology/{expected['code']}"
    detail = transfer.client.get(route, headers=transfer.target)
    assert_status(detail, 200)
    revisions = {row["id"]: row["revision"] for row in detail.json()["candidates"]}
    review_version = detail.json()["version"]
    assert_status(transfer.client.put(route + "/binding", headers=transfer.target, json={
        "target_id": bad, "revision": revisions[bad], "review_version": review_version,
    }), 422)
    plan = {"fields": {expected["fields"][0]["code"]: "stage"},
            "relations": {expected["relations"][0]["code"]: "buyer"}}
    for target_id in (bad, wrong_relation, wrong_enum):
        assert_status(transfer.client.put(route + "/binding", headers=transfer.target,
                                         json={"target_id": target_id, "revision": revisions[target_id],
                                               "review_version": review_version, **plan}), 422)
    detail = transfer.client.get(route, headers=transfer.target)
    assert_status(detail, 200)
    assert any(row["id"] == good for row in detail.json()["candidates"])
    assert_status(transfer.client.get(route, headers=transfer.source.admin), 404)
    form = {"target_id": good, "revision": revisions[good], "review_version": review_version, **plan}
    bound = transfer.client.put(route + "/binding", headers=transfer.target, json=form)
    assert_status(bound, 200)
    assert bound.json()["status"] == "bound"
    assert_status(transfer.client.delete(route + "/binding?version=1", headers=transfer.target), 409)
    assert_status(transfer.client.delete(route + "/binding", headers=transfer.target,
                                        params={"version": bound.json()["version"]}), 200)
    released = next(row for row in transfer.client.get(REVIEW, headers=transfer.target).json()["items"]
                    if row["code"] == expected["code"])
    assert released["occupied_id"] is None
    assert_status(transfer.client.put(route + "/binding", headers=transfer.target, json={
        **form, "review_version": bound.json()["version"],
    }), 409)
    rebound = transfer.client.put(route + "/binding", headers=transfer.target, json={
        **form, "review_version": released["version"],
    })
    assert_status(rebound, 200)
    assert rebound.json()["bound_id"] == good


def test_current_metric_version_must_match_fields_unit_and_effective_candidate(transfer: TransferCase) -> None:  # noqa: F811
    actor = transfer.source.seed["accounts"][0]["user_id"]
    workspace = int(transfer.target["X-Workspace-Id"])
    object_code = "local_cost_table"
    template = {
        "code": "portable_cost_report", "version": 1, "label": "成本指标",
        "unit": "元", "object_code": object_code, "tax_basis": "tax_exclusive",
        "dimensions": ["region"], "deduplicate_by": ["order_no"], "evidence_fields": ["order_no"],
        "candidates": [{"code": "approved_total", "label": "成本合计", "expression": "sum(amount,business_day)"}],
    }
    with transfer.source.sessions.begin() as db:
        native_object(db, workspace, actor, object_code, [field("amount", "number"), field("fee", "number"),
                      field("region", "text"), field("order_no", "text"), field("business_day", "date")])
        db.add(PortableAlias(workspace_id=workspace, kind="object", local_key=object_code, code=object_code))
        db.add(LocalReview(workspace_id=workspace, section="metrics", code="portable_cost_report@1",
                           definition={**template, "needs_local_review": True}))
        base = max(db.scalar(select(func.max(MetricCard.id))) or 0, db.scalar(select(func.max(MetricDefinition.id))) or 0)
        for offset, unit in enumerate(("小时", "元"), 1):
            identifier = base + offset
            spec = {**template, "code": f"local_cost_{offset}", "unit": unit, "candidates": [
                {"code": "verified", "label": "实际成本", "expression": "sum(amount,business_day)"},
                {"code": "alternative", "label": "附加费", "expression": "sum(fee,business_day)"},
            ]}
            db.add(MetricDefinition(id=identifier, workspace_id=workspace,
                                    code=spec["code"], version=1, definition=spec, actor_id=actor))
            db.flush()
            db.add(MetricCard(id=identifier, workspace_id=workspace, spec_id=identifier, name="本地裁决",
                              active=True, owner_user_id=actor, created_by=actor, positions=[
                                  {"candidate": "verified"}, {"candidate": "alternative"},
                              ]))
            db.flush()
            db.add(MetricVersion(card_id=identifier, version=1, candidate="verified", effective_on=business_date(),
                                 confirmed_by=actor, confirmed_by_name="核对人"))
    route = REVIEW + "/metrics/portable_cost_report@1/binding"
    response = transfer.client.get(route.removesuffix("/binding"), headers=transfer.target)
    assert_status(response, 200)
    detail = response.json()
    [candidate] = detail["candidates"]
    assert candidate["id"] == base + 2
    binding = {"target_id": base + 2, "candidate": "approved_total",
               "review_version": detail["version"], "revision": candidate["revision"]}
    assert_status(transfer.client.put(route, headers=transfer.target, json={**binding, "target_id": base + 1}), 422)
    bound = transfer.client.put(route, headers=transfer.target, json=binding)
    assert_status(bound, 200)
    with transfer.source.sessions.begin() as db:
        db.add(MetricVersion(card_id=base + 2, version=2, candidate="alternative", effective_on=business_date(),
                             confirmed_by=actor, confirmed_by_name="核对人"))
    [result] = transfer.client.get(REVIEW, headers=transfer.target).json()["items"]
    assert result["status"] == "pending" and result["occupied_id"] == base + 2
    assert_status(transfer.client.put(route, headers=transfer.target, json={
        **binding, "review_version": bound.json()["version"],
    }), 422)
