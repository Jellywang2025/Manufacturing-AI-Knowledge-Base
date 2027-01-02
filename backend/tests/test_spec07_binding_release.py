"""AC-02/05：延期迁厂复核释放占用，同时保留指导书历史和普通操作。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from json import dumps
from threading import Barrier

from httpx2 import Response
from sqlalchemy import select

from app.modules.transfer_pack.models import LocalReview, PortableKey
from tests.test_rule_assets_contract import commitment_guide
from tests.test_spec07_deferred import business_snapshot
from tests.test_spec07_exploration_protected import Site, get, sandbox
from tests.test_spec07_legacy_download import (
    ASSETS,
    GUIDES,
    HISTORY,
    REVIEW,
    Legacy,
    activate,
    audit_evidence,
    case,
    codes,
    expected_audit,
    export,
    independent_database,
    legacy,
    originals,
    safe_payloads,
)
from tests.test_spec07_transfer_protected import apply, preview, upload
from tests.test_system_contract import JsonObject, assert_status

# legacy 的依赖必须在本模块可供 pytest 发现。
__all__ = ["case", "legacy", "originals"]


@dataclass(frozen=True)
class Target:
    site: Site
    local_id: int
    imported: int


@dataclass(frozen=True)
class ReviewState:
    version: int
    bound_id: int | None
    witness: str | None
    mapping: object


def review_path(code: str) -> str:
    return f"{REVIEW}/guides/{code}"


def review_state(target: Target) -> dict[str, ReviewState]:
    with independent_database(target.site) as db:
        rows = db.scalars(select(LocalReview).where(
            LocalReview.workspace_id == target.site.id, LocalReview.section == "guides",
        ))
        return {row.code: ReviewState(row.version, row.bound_id, row.bound_witness, row.binding) for row in rows}


def new_target(origin: Site, name: str, package: Response, old: str, ordinary: str) -> Target:
    target = sandbox(origin.client, origin.root_token, name)
    prepared = preview(target.client, target.admin, package.content)
    assert not prepared["conflicts"]
    assert_status(apply(target.client, target.admin, prepared), 200)
    templates = {entry["code"]: entry for entry in package.json()["sections"]["guides"]}
    old_template, ordinary_template = templates[old], templates[ordinary]
    body = commitment_guide()
    body["title"] = "本厂独立批准的同形指导书"
    body["object_type"] = old_template["object_type"]
    for item in (old_template, ordinary_template):
        assert item["object_type"] == body["object_type"]
        assert [step["phase"] for step in item["content"]["steps"]] == [
            step["phase"] for step in body["content"]["steps"]
        ]
    created = target.client.post(GUIDES, headers=target.admin, json=body)
    assert_status(created, 201)
    identifier, revision = created.json()["asset_id"], created.json()["version"]
    submitted = target.client.post(f"{GUIDES}/{identifier}/submit", headers=target.admin, json={"version": revision})
    assert_status(submitted, 200)
    assert_status(activate(target, target.sign_in("老板"), identifier, revision), 200)
    return Target(target, identifier, prepared["id"])


def candidate(target: Target, code: str) -> tuple[JsonObject, JsonObject]:
    detail = get(target.site, target.site.admin, review_path(code))
    (local,) = (row for row in detail["candidates"] if row["id"] == target.local_id)
    return detail, local


def bind_form(target: Target, detail: JsonObject, local: JsonObject) -> JsonObject:
    return {"target_id": target.local_id, "revision": local["revision"], "review_version": detail["version"]}


def bind(target: Target, code: str, form: JsonObject) -> Response:
    return target.site.client.put(f"{review_path(code)}/binding", headers=target.site.admin, json=form)


def clear(target: Target, code: str, version: int, *, auth: dict[str, str] | None = None) -> Response:
    return target.site.client.delete(
        f"{review_path(code)}/binding", headers=target.site.admin if auth is None else auth,
        params={"version": version},
    )


def release_list(target: Target, *, limit: int = 20, offset: int = 0) -> JsonObject:
    return get(target.site, target.site.admin, f"{REVIEW}?release_only=true&limit={limit}&offset={offset}")


def release_rows(target: Target, code: str, version: int) -> list[JsonObject]:
    return [{"section": "guides", "code": code, "version": version, "target_id": target.local_id}]


def is_page(page: JsonObject, rows: list[JsonObject], total: int, limit: int = 20, offset: int = 0) -> bool:
    return (page.get("items"), page.get("total"), page.get("limit"), page.get("offset")) == (rows, total, limit, offset)


def audited(target: Target, response: Response, action: str) -> bool:
    return expected_audit(audit_evidence(target.site, target.site.admin, response, target.site.id), action, None)


def changed_only(
    before: dict[str, ReviewState], after: dict[str, ReviewState], code: str, target_id: int | None,
) -> bool:
    if code not in before or code not in after:
        return False
    state = after[code]
    return (
        state.version == before[code].version + 1 and state.bound_id == target_id
        and bool(state.witness) == bool(state.mapping) == (target_id is not None)
        and after == {**before, code: state}
    )


def prebind(target: Target, old: str, ordinary: str) -> tuple[int, JsonObject]:
    detail, local = candidate(target, old)
    ordinary_detail, other = candidate(target, ordinary)
    assert detail["status"] == ordinary_detail["status"] == "pending"
    assert local["revision"] == other["revision"] and local["occupied_by"] is other["occupied_by"] is None
    form = bind_form(target, detail, local)
    before = review_state(target)
    response = bind(target, old, form)
    assert_status(response, 200)
    body = response.json()
    assert body["status"] == "bound" and body["bound_id"] == target.local_id
    version = body["version"]
    assert version == detail["version"] + 1 and changed_only(before, review_state(target), old, target.local_id)
    assert audited(target, response, "transfer.local_review_bound")
    assert candidate(target, ordinary)[1]["occupied_by"] == old
    return version, {**form, "review_version": version}


def audit_denial(target: Target, response: Response) -> bool:
    return audited(target, response, "transfer.denied") and safe_payloads(response.text)


def release_receipt(response: Response, version: int) -> bool:
    if response.status_code != 200:
        return False
    body = response.json()
    fields = {"section", "code", "version", "status", "released", "target_id", "bound_id", "occupied_id"}
    return (
        isinstance(body, dict) and bool(body) and set(body) <= fields and body.get("version", version) == version
        and all(value is None or isinstance(value, (str, int, bool)) for value in body.values())
        and safe_payloads(body)
    )


def request_evidence(**responses: Response) -> JsonObject:
    return {name: {"http": response.status_code, "request_id": response.headers.get("X-Request-ID")}
            for name, response in responses.items()}


def verify_release(
    target: Target, old: str, ordinary: str, old_version: int, old_form: JsonObject,
) -> tuple[dict[str, bool], JsonObject]:
    site = target.site
    list_body = get(site, site.admin, REVIEW)
    detail, occupied = candidate(target, ordinary)
    old_detail = site.client.get(review_path(old), headers=site.admin)
    before = review_state(target)
    current_list = release_list(target)
    first_page = release_list(target, limit=1)
    next_page = release_list(target, limit=1, offset=1)
    expected = release_rows(target, old, old_version)
    rebind = bind(target, old, old_form)
    blocked = bind(target, ordinary, bind_form(target, detail, occupied))
    stale = clear(target, old, old_version - 1)
    sales = site.sign_in("销售总监")
    forbidden_list = site.client.get(f"{REVIEW}?release_only=true", headers=sales)
    forbidden_delete = clear(target, old, old_version, auth=sales)
    rejected_unchanged = review_state(target) == before
    released = clear(target, old, old_version)
    after_release = review_state(target)
    after_list = release_list(target)
    repeat = clear(target, old, old_version)
    repeat_current = clear(target, old, old_version + 1)
    old_detail_after = site.client.get(review_path(old), headers=site.admin)
    rebind_after = bind(target, old, {**old_form, "review_version": old_version + 1})
    repeat_unchanged = review_state(target) == after_release
    fresh_detail, free = candidate(target, ordinary)
    new_bound = bind(target, ordinary, bind_form(target, fresh_detail, free))
    old_title = "原文查证指导书"
    neutral = occupied.get("occupied_by")
    rejected = (rebind, blocked, stale, forbidden_delete, repeat, repeat_current, rebind_after)
    return ({
        "普通列表和详情隐去旧项": (
            old not in {row["code"] for row in list_body["items"]}
            and old_detail.status_code == old_detail_after.status_code == 404
        ),
        "占用提示中性且实际提交被拒": (
            isinstance(neutral, str) and bool(neutral.strip()) and old not in neutral and old_title not in neutral
            and safe_payloads(detail, occupied) and blocked.status_code == 409
        ),
        "释放清单最小字段和分页": (
            is_page(current_list, expected, 1) and is_page(first_page, expected, 1, 1)
            and is_page(next_page, [], 1, 1, 1) and safe_payloads(current_list, first_page, next_page)
        ),
        "旧项重绑拒绝": rebind.status_code == rebind_after.status_code == 404,
        "过期和非管理员拒绝": (
            stale.status_code == 409 and forbidden_list.status_code == forbidden_delete.status_code == 403
        ),
        "释放前失败无业务变更": rejected_unchanged,
        "当前版本成功释放一次": (
            release_receipt(released, old_version + 1) and changed_only(before, after_release, old, None)
            and audited(target, released, "transfer.local_review_unbound")
        ),
        "释放后清单为空且重复无写": (
            is_page(after_list, [], 0) and repeat.status_code in {404, 409}
            and repeat_current.status_code in {404, 409} and repeat_unchanged
        ),
        "同一候选恢复普通提交": (
            free.get("occupied_by") is None and new_bound.status_code == 200
            and changed_only(after_release, review_state(target), ordinary, target.local_id)
            and audited(target, new_bound, "transfer.local_review_bound")
        ),
        "释放链每笔拒绝一次中性审计": all(audit_denial(target, response) for response in rejected),
    }, {
        "占用提示": neutral, "释放清单": current_list, "分页末尾": next_page,
        "释放前业务": {code: state.version for code, state in before.items()},
        "释放后业务": {code: state.version for code, state in after_release.items()},
        "请求": request_evidence(blocked=blocked, stale=stale, forbidden_list=forbidden_list,
                                 forbidden_delete=forbidden_delete, released=released, repeat=repeat,
                                 repeat_current=repeat_current, old_detail=old_detail,
                                 rebind_after=rebind_after, new_bound=new_bound),
    })


def verify_concurrency(target: Target, old: str, version: int) -> tuple[bool, JsonObject]:
    start = Barrier(2)
    before = review_state(target)
    page = release_list(target)

    def release_at_same_version() -> Response:
        start.wait(timeout=10)
        return clear(target, old, version)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(release_at_same_version) for _ in range(2)]
        responses = [item.result(timeout=15) for item in pending]

    after = review_state(target)
    statuses = sorted(response.status_code for response in responses)
    actions = [audited(target, response, "transfer.local_review_unbound" if response.status_code == 200
                       else "transfer.denied") for response in responses]
    passed = (
        is_page(page, release_rows(target, old, version), 1) and statuses in ([200, 404], [200, 409])
        and all(actions) and len({response.headers["X-Request-ID"] for response in responses}) == 2
        and changed_only(before, after, old, None) and is_page(release_list(target), [], 0)
        and all(release_receipt(response, version + 1) for response in responses if response.status_code == 200)
    )
    return passed, {
        "请求": request_evidence(first=responses[0], second=responses[1]), "审计": actions,
        "旧版本前后": [before[old].version, after[old].version], "清单": page,
    }


def verify_ordinary(target: Target, old: str, ordinary: str, other: str, old_form: JsonObject) -> tuple[bool, JsonObject]:
    before = review_state(target)
    no_release = release_list(target)
    old_rebind = bind(target, old, {**old_form, "target_id": target.local_id})
    old_clear = clear(target, old, before[old].version)
    unchanged = review_state(target) == before
    first, available = candidate(target, ordinary)
    bound = bind(target, ordinary, bind_form(target, first, available))
    bound_state = review_state(target)
    second, occupied = candidate(target, other)
    refused = bind(target, other, bind_form(target, second, occupied))
    occupied_unchanged = review_state(target) == bound_state
    cleared = clear(target, ordinary, bound_state[ordinary].version)
    clear_state = review_state(target)
    second, free = candidate(target, other)
    rebound = bind(target, other, bind_form(target, second, free))
    released = cleared.json()
    passed = (
        is_page(no_release, [], 0) and old_rebind.status_code == old_clear.status_code == 404 and unchanged
        and available.get("occupied_by") is None and bound.status_code == 200
        and changed_only(before, bound_state, ordinary, target.local_id)
        and occupied.get("occupied_by") == ordinary and refused.status_code == 409 and occupied_unchanged
        and cleared.status_code == 200 and released.get("status") == "pending"
        and released.get("bound_id") is None and released.get("occupied_id") is None
        and released.get("version") == bound_state[ordinary].version + 1
        and changed_only(bound_state, clear_state, ordinary, None)
        and free.get("occupied_by") is None and rebound.status_code == 200
        and changed_only(clear_state, review_state(target), other, target.local_id)
        and all(audit_denial(target, response) for response in (old_rebind, old_clear, refused))
        and all(audited(target, response, "transfer.local_review_bound") for response in (bound, rebound))
        and audited(target, cleared, "transfer.local_review_unbound")
    )
    return passed, {
        "请求": request_evidence(old_rebind=old_rebind, old_clear=old_clear, bound=bound,
                                 refused=refused, cleared=cleared, rebound=rebound),
        "释放清单": no_release,
        "普通版本": [before[ordinary].version, bound_state[ordinary].version, clear_state[ordinary].version],
        "占用前后": [occupied.get("occupied_by"), free.get("occupied_by")],
    }


def ordinary_peer(site: Site, chair: dict[str, str]) -> tuple[str, Response, Response]:
    body = commitment_guide()
    body["title"] = "可移交的普通复核乙"
    created = site.client.post(GUIDES, headers=site.admin, json=body)
    assert_status(created, 201)
    identifier, version = created.json()["asset_id"], created.json()["version"]
    submitted = site.client.post(f"{GUIDES}/{identifier}/submit", headers=site.admin, json={"version": version})
    assert_status(submitted, 200)
    assert_status(activate(site, chair, identifier, version), 200)
    issued, package = export(site, site.admin)
    with independent_database(site) as db:
        code = db.get_one(PortableKey, (site.id, "guide", identifier)).code
    return code, issued, package

def history_keys(body: JsonObject) -> list[tuple[int, int, int, str]]:
    return [(item["id"], item["version"], item["actor_id"], item["created_at"]) for item in body["items"]]


def test_deferred_binding_can_be_released_without_reviving_the_guide(legacy: Legacy) -> None:
    origin = legacy.site
    owner, chair = (origin.sign_in(role) for role in ("财务总监", "老板"))
    old, ordinary = legacy.deferred_code, legacy.normal_code
    peer, issued, package = ordinary_peer(origin, chair)
    assert len({old, ordinary, peer}) == 3 and {old, ordinary, peer} <= set(codes(package.json()))
    target = new_target(origin, "e1316-release", package, old, ordinary)
    race = new_target(origin, "e1316-release-race", package, old, ordinary)
    unbound = new_target(origin, "e1316-release-control", package, old, ordinary)
    assert len({target.local_id, race.local_id, unbound.local_id}) == 3
    version, old_form = prebind(target, old, ordinary)
    race_version, _ = prebind(race, old, ordinary)
    never_bound_detail, never_bound_candidate = candidate(unbound, old)
    assert never_bound_detail["status"] == "pending" and never_bound_candidate["occupied_by"] is None
    never_bound_form = bind_form(unbound, never_bound_detail, never_bound_candidate)
    paths = {
        "person": (origin, owner, f"{ASSETS}/{legacy.asset}/history"),
        "guide": (origin, chair, f"{GUIDES}/{legacy.guide}/events"),
        "versions": (origin, chair, f"{GUIDES}/{legacy.guide}/versions"),
        "source": (origin, origin.admin, f"{HISTORY}/{issued.json()['id']}"),
        "target": (target.site, target.site.admin, f"{HISTORY}/{target.imported}"),
        "race": (race.site, race.site.admin, f"{HISTORY}/{race.imported}"),
        "control": (unbound.site, unbound.site.admin, f"{HISTORY}/{unbound.imported}"),
    }
    history = {key: get(site, auth, path) for key, (site, auth, path) in paths.items()}
    assert all(history[key]["items"] for key in ("person", "guide", "versions"))

    legacy.defer(owner)
    after_deferral = business_snapshot(origin)
    serial_checks, serial = verify_release(target, old, ordinary, version, old_form)
    race_passed, race_evidence = verify_concurrency(race, old, race_version)
    ordinary_passed, ordinary_evidence = verify_ordinary(unbound, old, ordinary, peer, never_bound_form)
    current = {key: get(site, auth, path) for key, (site, auth, path) in paths.items()}
    owner_detail = get(origin, owner, f"{ASSETS}/{legacy.asset}")
    old_m4 = origin.client.get(f"{GUIDES}/{legacy.guide}", headers=chair)
    approval = activate(origin, chair, legacy.guide, history["versions"]["items"][0]["version"])
    native_after = get(target.site, target.site.admin, f"{GUIDES}/{target.local_id}")
    transition_checks = {
        "并发同版本恰一次成功": race_passed,
        "未绑定及普通占用解除完整对照": ordinary_passed,
        "四厂授权历史可定位且未被改写": (
            all(history[key] == current[key] for key in ("person", "source", "target", "race", "control"))
            and all(history_keys(history[key]) == history_keys(current[key]) for key in ("guide", "versions"))
            and safe_payloads(current["guide"], current["versions"])
        ),
        "释放期间原资产和指导书业务未修改": business_snapshot(origin) == after_deferral,
        "旧指导书不可启用而正常本地指导书仍有效": (
            owner_detail["status"] == "deferred" and not owner_detail.get("guide_id")
            and safe_payloads(owner_detail, own_history=True) and old_m4.status_code == 404
            and approval.status_code in {404, 409} and native_after["status"] == "active"
        ),
    }
    mixed_download = origin.client.get(package.request.url.path, headers=origin.admin)
    ordinary_download = origin.client.get(legacy.ordinary.request.url.path, headers=origin.admin)
    blocked_upload = upload(target.site.client, target.site.admin, package.content)
    _, source_export = export(origin, origin.admin)
    _, target_export = export(target.site, target.site.admin)
    distributable = (codes(source_export.json()), codes(target_export.json()))
    package_checks = {
        "已延期旧包不能下载或重传": (
            mixed_download.status_code == blocked_upload.status_code == 409
            and old not in mixed_download.text and old not in blocked_upload.text
            and audit_denial(target, blocked_upload)
        ),
        "正常旧包字节不变和新包保留正常指导书": (
            ordinary_download.status_code == 200 and ordinary_download.content == legacy.ordinary.content
            and all(old not in found and {ordinary, peer} <= set(found) for found in distributable)
            and safe_payloads(source_export.text, target_export.text)
        ),
    }
    checks = {**serial_checks, **transition_checks, **package_checks}
    print("e1316_binding_release", dumps({
        "场景": {"原厂": origin.id, "接收厂": target.site.id, "竞争厂": race.site.id, "普通对照厂": unbound.site.id,
                 "旧编码": old, "普通甲": ordinary, "普通乙": peer},
        "顺序": serial, "并发": race_evidence, "普通": ordinary_evidence,
        "历史": {key: [item["id"] for item in current[key]["items"]] for key in ("person", "guide", "versions")},
        "包": {"请求": request_evidence(mixed_download=mixed_download, ordinary=ordinary_download,
                                         blocked_upload=blocked_upload),
              "重新导出编码": distributable},
        "断言": checks,
    }, ensure_ascii=False))
    assert all(checks.values()), checks
