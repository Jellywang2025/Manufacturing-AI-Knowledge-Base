"""AC-02/05：同部署可复核的旧包和原预览停止消费延期模板。"""

from collections.abc import Iterator
from dataclasses import dataclass
from json import dumps
from typing import cast

import pytest
from httpx2 import Response
from sqlalchemy import select

from app.modules.exploration.models import ExplorationAsset
from app.modules.rule_assets.models import Asset
from app.modules.system.models import AuditLog
from app.modules.transfer_pack.models import LocalReview, PortableKey, Transfer
from tests.test_rule_assets_contract import commitment_guide
from tests.test_spec07_contract_scope import DOCUMENTS, query
from tests.test_spec07_deferred import (
    ASSETS,
    CLAUSE,
    CLAUSE_CONTRACT,
    CLAUSE_QUESTION,
    DELIVERY_QUESTION,
    GUIDES,
    ORIGINAL_MARKERS,
    activate,
    business_snapshot,
    case,  # noqa: F401 - pytest 共享夹具
    independent_database,
    legacy_confirmation,
    lookup,
    originals,  # noqa: F401 - pytest 共享夹具
    rejection_audit,
    save,
)
from tests.test_spec07_exploration_protected import Site, get, sandbox
from tests.test_spec07_transfer_protected import (
    EXPORTS,
    HISTORY,
    PREVIEWS,
    TRANSFER,
    apply,
    preview,
    upload,
)
from tests.test_system_contract import (
    AUDIT_LOGS,
    JsonObject,
    assert_status,
    create_workspace,
    headers,
)

REVIEW = f"{TRANSFER}/local-review"
PRIVATE_TITLE = "E1300-PRIVATE-LEGACY-TITLE"
MARKERS = (*ORIGINAL_MARKERS, PRIVATE_TITLE, "ZXCLAUSE942", "confirmation")


def safe_payloads(*payloads: object, own_history: bool = False) -> bool:
    markers = tuple(marker for marker in MARKERS if not own_history or marker != PRIVATE_TITLE)
    return not any(marker in str(payload) for marker in markers for payload in payloads)


def readonly_contract_answer(body: JsonObject, cited: list[JsonObject]) -> bool:
    answer = body.get("answer")
    follow_up = body.get("follow_up")
    return (
        body.get("status") == "ok" and isinstance(answer, str)
        and ("只读" in answer or "仅供查阅" in answer) and ("人工" in answer or "核对" in answer)
        and isinstance(follow_up, str) and bool(follow_up)
        and "documents" not in body.get("saveable", [])
        and bool(cited) and all(row.get("read_only") is True for row in cited)
    )


def contract_save_refused(
    site: Site, owner: dict[str, str], body: JsonObject, title: str, markers: tuple[str, ...],
) -> bool:
    before = business_snapshot(site)
    response = save(site, owner, body, title)
    audit = rejection_audit(site, response, site.account("财务总监")["user_id"], {"exploration.write.denied"})
    after = business_snapshot(site)
    reply = response.json()
    neutral = (
        set(reply) == {"detail"} and isinstance(reply["detail"], str) and bool(reply["detail"].strip())
        and all(marker not in response.text for marker in markers) and safe_payloads(reply)
    )
    print("e1334_contract_save_evidence", dumps({
        "probe": title, "http": response.status_code, "request_id": response.headers.get("X-Request-ID"),
        "fields": sorted(reply), "neutral": neutral, "audit": audit, "business_unchanged": before == after,
    }, ensure_ascii=False))
    return response.status_code == 409 and neutral and audit == (1, 1, True) and before == after


def codes(package: JsonObject) -> list[str]:
    assert package["schema_version"] == 1 and set(package) == {"schema_version", "sections"}
    return sorted(entry["code"] for entry in package["sections"]["guides"])


def planned_codes(result: JsonObject) -> list[str]:
    return sorted(entry["code"] for field in ("changes", "conflicts") for entry in result[field]
                  if entry["section"] == "guides")


def export(site: Site, auth: dict[str, str]) -> tuple[Response, Response]:
    issued = site.client.post(EXPORTS, headers=auth, json={"sections": ["guides"]})
    assert_status(issued, 201)
    downloaded = site.client.get(f"{EXPORTS}/{issued.json()['id']}/download", headers=auth)
    assert_status(downloaded, 200)
    assert set(downloaded.json()["sections"]) == {"guides"}
    return issued, downloaded


def audit_evidence(site: Site, auth: dict[str, str], response: Response, workspace: int) -> list[JsonObject]:
    request = response.headers.get("X-Request-ID")
    assert request
    entries = cast(list[JsonObject], get(site, auth, f"{AUDIT_LOGS}?limit=200"))
    published = [entry for entry in entries if entry["request_id"] == request]
    with independent_database(site) as db:
        rows = db.scalars(select(AuditLog).where(AuditLog.request_id == request).order_by(AuditLog.id))
        evidence: list[JsonObject] = [{
            "id": row.id, "action": row.action, "resource": row.resource_id,
            "same_workspace": row.workspace_id == workspace,
            "same_published_entry": any(
                item["id"] == row.id and item["user_id"] == row.user_id
                and item["resource_id"] == row.resource_id and item["diff"] == row.diff
                and item["action"] == row.action for item in published
            ),
            "no_diff": row.diff is None,
            "clean": safe_payloads(row.diff),
        } for row in rows]
    return evidence


def expected_audit(rows: list[JsonObject], action: str, resource: int | None) -> bool:
    return (len(rows) == 1 and rows[0]["action"] == action and rows[0]["resource"] == resource
            and rows[0]["same_workspace"] and rows[0]["same_published_entry"] and rows[0]["clean"]
            and (action != "transfer.denied" or rows[0]["no_diff"]))


def record_state(site: Site, identifier: int) -> JsonObject:
    with independent_database(site) as db:
        row = db.get_one(Transfer, identifier)
        return {"status": row.status, "version": row.version, "codes": codes(row.package)}


def target_guides(site: Site, workspace: int) -> JsonObject:
    with independent_database(site) as db:
        pending = db.scalars(select(LocalReview).where(
            LocalReview.workspace_id == workspace, LocalReview.section == "guides",
        ).order_by(LocalReview.code))
        native = db.execute(select(Asset.id, Asset.status, PortableKey.code).outerjoin(
            PortableKey, (PortableKey.native_id == Asset.id) & (PortableKey.kind == "guide")
            & (PortableKey.workspace_id == Asset.workspace_id),
        ).where(Asset.workspace_id == workspace, Asset.kind == "guide").order_by(Asset.id))
        return {
            "review": [{"code": row.code, "version": row.version, "bound_id": row.bound_id}
                       for row in pending],
            "native": [{"id": identifier, "status": status, "code": code}
                       for identifier, status, code in native],
        }


@dataclass(frozen=True)
class Legacy:
    site: Site
    asset: int
    guide: int
    normal_code: str
    deferred_code: str
    ordinary: Response
    mixed: Response
    mixed_issued: Response

    def defer(self, owner: dict[str, str]) -> JsonObject:
        decision = legacy_confirmation(self.site, owner)
        with independent_database(self.site) as db, db.begin():
            row = db.get_one(ExplorationAsset, self.asset)
            assert row.workspace_id == self.site.id and row.guide_id == self.guide
            assert "confirmation" not in row.path
            # 通过经营入口建好同形记录，再在隔离库的延期切面还原未发布历史。
            route = row.path["route"]
            assert isinstance(route, dict) and route.get("tools") == ["delivery"]
            row.path = {**row.path, "route": {"tools": ["documents"]}, "question": CLAUSE_QUESTION,
                        "scopes": {}, "confirmation": decision}
        return decision


@pytest.fixture
def legacy(case: Site, originals: dict[int, JsonObject]) -> Iterator[Legacy]:  # noqa: F811
    assert len(originals) == 2
    owner, chair = case.sign_in("财务总监"), case.sign_in("老板")
    normal = save(case, owner, lookup(case, owner, DELIVERY_QUESTION), "普通合成迁厂指导书")
    assert_status(normal, 201)
    assert_status(activate(case, chair, normal.json()["guide_id"], normal.json()["version"]), 200)
    _, ordinary = export(case, case.admin)

    old = save(case, owner, lookup(case, owner, DELIVERY_QUESTION), PRIVATE_TITLE)
    assert_status(old, 201)
    asset, guide, version = (old.json()[key] for key in ("id", "guide_id", "version"))
    assert_status(activate(case, chair, guide, version), 200)
    issued, mixed = export(case, case.admin)
    with independent_database(case) as db:
        normal_code = db.get_one(PortableKey, (case.id, "guide", normal.json()["guide_id"])).code
        deferred_code = db.get_one(PortableKey, (case.id, "guide", guide)).code
    assert normal_code != deferred_code
    assert normal_code in codes(ordinary.json()) and deferred_code not in codes(ordinary.json())
    assert set(codes(mixed.json())) == {*codes(ordinary.json()), deferred_code}
    assert safe_payloads(ordinary.text, mixed.text)
    yield Legacy(case, asset, guide, normal_code, deferred_code, ordinary, mixed, issued)


def test_legacy_download_preview_and_apply_recheck_deferred_templates(legacy: Legacy) -> None:
    site, old_code = legacy.site, legacy.deferred_code
    client, root = site.client, site.root_token
    workspace = create_workspace(client, root, "e1300-held", "持有旧预览目标厂")["id"]
    control = create_workspace(client, root, "e1300-valid", "普通旧包目标厂")["id"]
    target, valid = headers(root, workspace), headers(root, control)
    before = target_guides(site, workspace)
    staged = preview(client, target, legacy.mixed.content)
    assert old_code in planned_codes(staged) and not staged["conflicts"]
    assert target_guides(site, workspace) == before
    staged_before = record_state(site, staged["id"])
    staged_path = f"{PREVIEWS}/{staged['id']}"

    owner, chair, reader = (site.sign_in(role) for role in ("财务总监", "老板", "销售总监"))
    private_history = f"{ASSETS}/{legacy.asset}/history"
    guide_history = f"{GUIDES}/{legacy.guide}/events"
    history_ids = {path: [entry["id"] for entry in get(site, auth, path)["items"]]
                   for path, auth in ((private_history, owner), (guide_history, chair))}
    assert all(history_ids.values())
    export_id = legacy.mixed_issued.json()["id"]
    source_history = get(site, site.admin, f"{HISTORY}/{export_id}")
    source_before = record_state(site, export_id)
    decision = legacy.defer(owner)

    path = legacy.mixed.request.url.path
    old_download = client.get(path, headers=site.admin)
    reuploaded = upload(client, target, legacy.mixed.content)
    resumed = client.get(staged_path, headers=target)
    applied = apply(client, target, staged)
    staged_after = record_state(site, staged["id"])
    current = target_guides(site, workspace)
    review = get(site, target, REVIEW)
    _, target_export = export(site, target)
    _, fresh = export(site, site.admin)
    normal_download = client.get(legacy.ordinary.request.url.path, headers=site.admin)

    normal_preview = preview(client, valid, legacy.ordinary.content)
    normal_apply = apply(client, valid, normal_preview)
    assert_status(normal_apply, 200)
    _, normal_readback = export(site, valid)
    fresh_reimport = apply(client, valid, preview(client, valid, fresh.content))
    assert_status(fresh_reimport, 200)

    decisions = [(row, get(site, auth, f"{path}/{history_ids[path][0]}"))
                 for path, auth in ((private_history, owner), (guide_history, chair))
                 for row in [get(site, auth, path)]]
    source_after = get(site, site.admin, f"{HISTORY}/{export_id}")
    source_list = get(site, site.admin, f"{HISTORY}?status=exported")
    target_history = get(site, target, f"{HISTORY}/{staged['id']}")
    with independent_database(site) as db:
        retained = (db.get_one(ExplorationAsset, legacy.asset).path["confirmation"] == decision
                    and db.get_one(Asset, legacy.guide).status == "active"
                    and db.get_one(PortableKey, (site.id, "guide", legacy.guide)).code == old_code)
        original_package = db.get_one(Transfer, export_id).package == legacy.mixed.json()
    for auth, status in ((reader, 403), (target, 404)):
        assert_status(client.get(path, headers=auth), status)
        assert_status(client.get(f"{HISTORY}/{export_id}", headers=auth), status)
    assert_status(client.get(private_history, headers=reader), 404)
    assert_status(client.get(staged_path, headers=site.admin), 404)

    download_codes = codes(old_download.json()) if old_download.status_code == 200 else []
    upload_codes = planned_codes(reuploaded.json()) if reuploaded.status_code == 201 else []
    apply_codes = planned_codes(applied.json()) if applied.status_code == 200 else []
    review_codes = sorted(item["code"] for item in review["items"] if item["section"] == "guides")
    audits = {
        "source_export": audit_evidence(site, site.admin, legacy.mixed_issued, site.id),
        "old_download": audit_evidence(site, site.admin, old_download, site.id),
        "retry_preview": audit_evidence(site, target, reuploaded, workspace),
        "old_apply": audit_evidence(site, target, applied, workspace),
    }
    checks = {
        "旧下载停止分发": (old_download.status_code == 200 and old_code not in download_codes
                        or 400 <= old_download.status_code < 500 and old_code not in old_download.text),
        "再次预览停止分发": (reuploaded.status_code == 201 and old_code not in upload_codes
                         or 400 <= reuploaded.status_code < 500 and old_code not in reuploaded.text),
        "旧预览读取失效且不再返回延期编码": resumed.status_code == 409 and old_code not in resumed.text,
        "旧预览应用不消费": (applied.status_code == 200 and old_code not in apply_codes
                         or 400 <= applied.status_code < 500 and old_code not in applied.text),
        "目标无延期复核或模板": (old_code not in review_codes and old_code not in codes(target_export.json())
                            and old_code not in str(current)),
        "拒绝应用无部分写入": (applied.status_code == 200
                          or current == before and staged_after == staged_before),
        "历史保留": (
            source_history == source_after and any(row["id"] == export_id for row in source_list["items"])
            and all([entry["id"] for entry in row["items"]] == ids
                    for (row, _), ids in zip(decisions, history_ids.values(), strict=True))
            and target_history["id"] == staged["id"] and retained and original_package
            and source_before == record_state(site, export_id)
        ),
        "普通旧包与新包": (normal_download.status_code == 200
                        and normal_download.content == legacy.ordinary.content
                        and old_code not in codes(fresh.json()) and legacy.normal_code in codes(fresh.json())
                        and legacy.normal_code in codes(normal_readback.json())
                        and normal_apply.json()["status"] == "applied"
                        and fresh_reimport.json()["status"] == "unchanged"),
        "审计": (
            expected_audit(audits["source_export"], "transfer.export", export_id)
            and (reuploaded.status_code == 201
                 or expected_audit(audits["retry_preview"], "transfer.denied", None))
            and (applied.status_code == 200
                 or expected_audit(audits["old_apply"], "transfer.denied", None))
        ),
        "响应不含私有材料": safe_payloads(
            old_download.text, reuploaded.text, resumed.text, applied.text, review, target_export.text,
            fresh.text, decisions[1], source_after, target_history,
        ) and safe_payloads(decisions[0], own_history=True),
    }
    print("legacy_cutover_evidence", dumps({
        "fixture": {"source": site.id, "target": workspace, "control": control,
                    "old_code": old_code, "normal_code": legacy.normal_code, "export_id": export_id,
                    "ordinary_codes": codes(legacy.ordinary.json()), "mixed_codes": codes(legacy.mixed.json())},
        "download": [old_download.status_code, download_codes],
        "retry_preview": [reuploaded.status_code, upload_codes],
        "resume": [resumed.status_code, planned_codes(resumed.json()) if resumed.status_code == 200 else []],
        "apply": [applied.status_code, apply_codes, "status", applied.json().get("status")],
        "persistent": {"source_export": source_before, "preview_before": staged_before,
                       "preview_after": staged_after, "target_before": before, "target_after": current},
        "target_history": [target_history["id"], target_history["status"]],
        "target_reexport": codes(target_export.json()), "source_reexport": codes(fresh.json()),
        "normal_results": [normal_download.status_code, normal_apply.json()["status"],
                           fresh_reimport.json()["status"]],
        "audit": audits, "checks": checks,
    }, ensure_ascii=False))
    # 保留旧夹具使用过的同一道真实合同问，独立记录新增口径，不改变原十组迁厂计数。
    queried = query(site, owner, CLAUSE_QUESTION)
    assert_status(queried, 200)
    body = queried.json()
    hits = [hit for hit in body["evidence"]
            if hit.get("filename") == f"{CLAUSE_CONTRACT}.md" and hit.get("excerpt") == CLAUSE]
    versioned = bool(hits) and all(
        hit.get("document_version") == get(site, owner, f"{DOCUMENTS}/{hit['document_id']}").get("version")
        and bool(hit.get("document_version")) and hit.get("page_no") == 1 for hit in hits
    )
    refused = contract_save_refused(site, owner, body, "合成迁厂合同拒存", (CLAUSE, CLAUSE_CONTRACT))
    readonly = readonly_contract_answer(body, hits) and versioned
    print("e1334_legacy_contract_readonly", dumps({
        "query": queried.status_code, "request_id": queried.headers.get("X-Request-ID"),
        "status": body["status"], "located": versioned, "cited": len(hits),
        "read_only": [hit.get("read_only") for hit in hits], "saveable": body.get("saveable"),
        "readonly": readonly, "refused": refused,
    }, ensure_ascii=False))
    assert all(checks.values()), checks
    assert readonly and refused, {"旧合同查证只读": readonly, "旧合同真实拒存": refused}


def test_previously_applied_package_cannot_rebind_or_redistribute_deferred_guide(legacy: Legacy) -> None:
    site, old_code = legacy.site, legacy.deferred_code
    target = sandbox(site.client, site.root_token, "e1300-previously-applied")
    client, auth = target.client, target.admin
    staged = preview(client, auth, legacy.mixed.content)
    assert old_code in planned_codes(staged)
    assert_status(apply(client, auth, staged), 200)
    path = f"{REVIEW}/guides/{old_code}"

    local = commitment_guide()
    (source_template,) = (entry for entry in legacy.mixed.json()["sections"]["guides"] if entry["code"] == old_code)
    local["object_type"] = source_template["object_type"]
    issued = client.post(GUIDES, headers=auth, json=local)
    assert_status(issued, 201)
    identifier, version = issued.json()["asset_id"], issued.json()["version"]
    assert_status(client.post(f"{GUIDES}/{identifier}/submit", headers=auth, json={"version": version}), 200)
    chair = target.sign_in("老板")
    assert_status(activate(target, chair, identifier, version), 200)
    pending = get(target, auth, path)
    assert pending["status"] == "pending"
    (candidate,) = (entry for entry in pending["candidates"] if entry["id"] == identifier)
    form = {"target_id": identifier, "revision": candidate["revision"], "review_version": pending["version"]}
    before = target_guides(target, target.id)
    legacy.defer(site.sign_in("财务总监"))

    review = get(target, auth, REVIEW)
    detail = client.get(path, headers=auth)
    bound = client.put(f"{path}/binding", headers=auth, json=form)
    after = target_guides(target, target.id)
    history = get(target, auth, f"{HISTORY}/{staged['id']}")
    _, download = export(target, auth)
    active = get(target, chair, f"{GUIDES}/{identifier}")
    audit = audit_evidence(target, auth, bound, target.id)
    review_state = [row["status"] for row in review["items"] if row["code"] == old_code]
    checks = {
        "延期项退出可操作本地复核": not any(status in {"pending", "bound"} for status in review_state)
                                 and (detail.status_code in {404, 409} or
                                      detail.status_code == 200 and not detail.json().get("candidates")
                                      and detail.json().get("status") not in {"pending", "bound"}),
        "旧编码绑定拒绝": 400 <= bound.status_code < 500 and before == after,
        "拒绝审计": expected_audit(audit, "transfer.denied", None),
        "目标再导出排除延期编码": old_code not in codes(download.json()),
        "原应用历史和正常本地指导书保留": history["id"] == staged["id"] and active["status"] == "active",
        "无私有材料": safe_payloads(review, detail.text, bound.text, history, download.text),
    }
    print("legacy_preapplied_evidence", dumps({
        "source": site.id, "target": target.id, "old_code": old_code, "preview": staged["id"],
        "review_statuses": review_state, "detail_status": detail.status_code,
        "binding_status": bound.status_code, "before": before, "after": after, "reexport": codes(download.json()),
        "history_status": history["status"], "active_local": active["status"], "audit": audit, "checks": checks,
    }, ensure_ascii=False))
    assert all(checks.values()), checks
