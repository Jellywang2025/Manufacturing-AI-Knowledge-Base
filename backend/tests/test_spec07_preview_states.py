"""AC-05：原预览人也不能继续读取任何状态的延期混合预览。"""

from dataclasses import dataclass
from datetime import timedelta
from json import dumps
from secrets import token_urlsafe
from typing import Literal

from httpx2 import Response
from sqlalchemy import select

from app.core.security import hash_password
from app.modules.system.models import AuditLog, User
from app.modules.transfer_pack.models import LocalReview, Transfer
from tests.test_spec07_exploration_protected import Site, get
from tests.test_spec07_legacy_download import (
    HISTORY,
    PREVIEWS,
    Legacy,
    audit_evidence,
    case,
    expected_audit,
    independent_database,
    legacy,
    originals,
    planned_codes,
    safe_payloads,
    target_guides,
)
from tests.test_spec07_transfer_protected import apply, preview, upload
from tests.test_system_contract import (
    API,
    JsonObject,
    assert_status,
    create_workspace,
    headers,
    login,
)

__all__ = ["case", "legacy", "originals"]

type PreviewStatus = Literal["preview", "expired", "applied"]
READ_ONLY = {"status", "version", "updated_at"}


@dataclass(frozen=True)
class Scenario:
    workspace: int
    original: JsonObject
    owner_history: JsonObject
    view: JsonObject
    status: PreviewStatus
    mixed: bool
    aging: list[str] | None

    @property
    def path(self) -> str:
        return f"{PREVIEWS}/{self.original['id']}"

    @property
    def history_path(self) -> str:
        return f"{HISTORY}/{self.original['id']}"


@dataclass(frozen=True)
class Snapshot:
    records: dict[int, JsonObject]
    reviews: dict[str, JsonObject]
    guides: JsonObject


def snapshot(site: Site, workspace: int) -> Snapshot:
    with independent_database(site) as db:
        transfers = db.execute(select(Transfer.__table__).where(Transfer.workspace_id == workspace)).mappings()
        reviews = db.execute(select(LocalReview.__table__).where(LocalReview.workspace_id == workspace)).mappings()
        return Snapshot(
            {row["id"]: dict(row) for row in transfers},
            {row["code"]: dict(row) for row in reviews},
            target_guides(site, workspace),
        )


def age_preview(site: Site, receipt: JsonObject) -> list[str]:
    # 只调整合成预览的创建时间。对照通过实际 GET 证明命中过期分支。
    with independent_database(site) as db, db.begin():
        row = db.get_one(Transfer, receipt["id"])
        assert row.status == "preview" and row.version == receipt["version"]
        original = row.created_at
        row.created_at -= timedelta(hours=2)
        return [original.isoformat(), row.created_at.isoformat()]


def second_fde(site: Site) -> tuple[str, int]:
    # 平台管理员只在初始化时创建。为独占库预置第二身份，之后仍走真实登录。
    username = "e1325-preview-second-fde"
    password = token_urlsafe(24)
    with independent_database(site) as db, db.begin():
        person = User(username=username, password_hash=hash_password(password), is_fde_admin=True)
        db.add(person)
        db.flush()
        identifier = person.id
    return login(site.client, username, password)["access_token"], identifier


def staged_case(legacy: Legacy, status: PreviewStatus, *, mixed: bool, owner: int) -> Scenario:
    site = legacy.site
    kind = "mixed" if mixed else "normal"
    workspace = create_workspace(site.client, site.root_token, f"e1325-{kind}-{status}", "独立合成接收厂")["id"]
    auth = headers(site.root_token, workspace)
    package = legacy.mixed if mixed else legacy.ordinary
    receipt = preview(site.client, auth, package.content)
    assert receipt["status"] == "preview" and receipt["version"] == 1 and not receipt["conflicts"]
    aging = None
    if status == "applied":
        applied = apply(site.client, auth, receipt)
        assert_status(applied, 200)
        new = applied.json()
        assert new["status"] == "applied" and new["version"] == receipt["version"] + 1
        assert planned_codes(new) == planned_codes(receipt)
        receipt = new
    elif status == "expired":
        aging = age_preview(site, receipt)
    resumed = get(site, auth, f"{PREVIEWS}/{receipt['id']}")
    assert resumed == {**receipt, "status": status}
    assert (legacy.deferred_code in planned_codes(resumed)) == mixed
    assert legacy.normal_code in planned_codes(resumed) and safe_payloads(resumed)
    history = get(site, auth, f"{HISTORY}/{receipt['id']}")
    assert history["actor_id"] == owner and history["status"] == receipt["status"]
    assert history["version"] == receipt["version"] and planned_codes(history) == planned_codes(resumed)
    return Scenario(workspace, receipt, history, resumed, status, mixed, aging)


def neutral(response: Response, status: int, old_code: str) -> bool:
    body = response.json()
    return (
        response.status_code == status and isinstance(body, dict) and set(body) == {"detail"}
        and isinstance(body["detail"], str) and bool(body["detail"].strip())
        and old_code not in response.text and safe_payloads(body)
    )


def response_summary(response: Response, old_code: str) -> JsonObject:
    body = response.json()
    return {
        "http": response.status_code, "request_id": response.headers.get("X-Request-ID"),
        "fields": sorted(body), "status": body.get("status"), "version": body.get("version"),
        "planned_codes": planned_codes(body) if response.status_code in {200, 201} else [],
        "old_code_in_body": old_code in response.text,
        "detail": body.get("detail") if safe_payloads(body) else "<不记录私有材料>",
    }


def audit(
    site: Site, workspace: int, response: Response, auth: dict[str, str],
    actor: int, action: str | None, resource: int | None = None, *,
    created_guides: set[int] | None = None,
) -> bool:
    events = audit_evidence(site, auth, response, workspace)
    with independent_database(site) as db:
        actors = list(db.scalars(select(AuditLog.user_id).where(
            AuditLog.request_id == response.headers["X-Request-ID"],
        )))
    if action is None:
        return not events and not actors
    if created_guides is None:
        return expected_audit(events, action, resource) and actors == [actor]

    primary = [event for event in events if event["action"] == action]
    linked = [event for event in events if event["action"] != action]
    return (
        expected_audit(primary, action, resource) and actors == [actor] * len(events)
        and len(linked) == len(created_guides)
        and all(event["action"] == "rule.asset.create" and event["same_workspace"]
                and event["same_published_entry"] and event["clean"] for event in linked)
        and {event["resource"] for event in linked} == created_guides
    )


def new_native_guides(before: Snapshot, after: Snapshot) -> set[int]:
    return {row["id"] for row in after.guides["native"]} - {row["id"] for row in before.guides["native"]}


def applied_expected(receipt: JsonObject) -> JsonObject:
    return {**receipt, "status": "applied", "version": receipt["version"] + 1}


def configured_codes(state: Snapshot) -> set[str]:
    return set(state.reviews) | {row["code"] for row in state.guides["native"] if row["code"]}


def changed_by_normal_apply(before: Snapshot, after: Snapshot, receipt: JsonObject) -> bool:
    identifier = receipt["id"]
    old_record, new_record = before.records[identifier], after.records[identifier]
    changed = {key for key, value in old_record.items() if new_record[key] != value}
    return (
        {"status", "version"} <= changed <= READ_ONLY
        and new_record["status"] == "applied" and new_record["version"] == old_record["version"] + 1
        and after.records == {**before.records, identifier: new_record}
        and all(after.reviews.get(code) == row for code, row in before.reviews.items())
        and all(row in after.guides["native"] for row in before.guides["native"])
        and configured_codes(after) - configured_codes(before) == set(planned_codes(receipt))
    )


def history_ok(
    baseline: JsonObject, detail: JsonObject, listing: JsonObject, second: JsonObject, second_list: JsonObject,
    *, accept: bool,
) -> bool:
    wanted = applied_expected(baseline) if accept else baseline
    for entry in ("status", "version"):
        if detail.get(entry) != wanted[entry]:
            return False
    if any(detail[key] != value for key, value in baseline.items() if key not in READ_ONLY):
        return False
    if not accept and detail != baseline:
        return False
    selected = [item for item in listing["items"] if item["id"] == detail["id"]]
    return (
        listing == second_list and detail == second and len(selected) == 1
        and all(detail.get(key) == value for key, value in selected[0].items())
        and safe_payloads(detail, listing, second, second_list)
    )


def observe(
    legacy: Legacy, sample: Scenario, owner: int, other_token: str, other_id: int,
) -> tuple[dict[str, bool], JsonObject]:
    site = legacy.site
    client, workspace, old_code = site.client, sample.workspace, legacy.deferred_code
    original_auth = headers(site.root_token, workspace)
    other_auth = headers(other_token, workspace)
    profile = get(site, other_auth, f"{API}/auth/me")
    assert profile["is_fde_admin"] and profile["user_id"] == other_id and other_id != owner
    assert profile["workspace_id"] == workspace

    before = snapshot(site, workspace)
    reopened = client.get(sample.path, headers=original_auth)
    after_get = snapshot(site, workspace)
    applied = apply(client, original_auth, sample.original)
    after_apply = snapshot(site, workspace)
    expected_accept = not sample.mixed and sample.status == "preview"
    other_get = client.get(sample.path, headers=other_auth)
    # 用此刻的真版本，排除误把版本冲突当作创建者鉴权。
    current_version = after_apply.records[sample.original["id"]]["version"]
    other_apply = apply(client, other_auth, {**sample.original, "version": current_version})
    after_other = snapshot(site, workspace)
    history = get(site, original_auth, sample.history_path)
    listed = get(site, original_auth, HISTORY)
    other_history = get(site, other_auth, sample.history_path)
    other_listed = get(site, other_auth, HISTORY)
    after_history = snapshot(site, workspace)
    accepted = expected_accept and applied.status_code == 200

    owner_get_audit = audit(site, workspace, reopened, original_auth, owner, None)
    owner_apply_audit = audit(site, workspace, applied, original_auth, owner,
                              "transfer.apply" if expected_accept else "transfer.denied",
                              sample.original["id"] if expected_accept else None,
                              created_guides=new_native_guides(before, after_apply) if expected_accept else None)
    second_get_audit = audit(site, workspace, other_get, original_auth, other_id, None)
    second_apply_audit = audit(site, workspace, other_apply, original_auth, other_id, "transfer.denied")
    normal_get = reopened.status_code == 200 and reopened.json() == sample.view
    state_ok = changed_by_normal_apply(before, after_apply, sample.original) if accepted else before == after_apply
    return ({
        "原创建者GET": neutral(reopened, 409, old_code) if sample.mixed else normal_get,
        "原创建者实际提交": (
            applied.status_code == 200 and applied.json() == applied_expected(sample.original)
            if expected_accept else neutral(applied, 409, old_code)
        ),
        "持久状态与版本": before == after_get and state_ok and after_other == after_history,
        "原创建者请求审计": owner_get_audit and owner_apply_audit,
        "第二名FDE不能接管": (
            neutral(other_get, 404, old_code) and neutral(other_apply, 404, old_code)
            and after_other == after_apply and second_get_audit and second_apply_audit
        ),
        "两名FDE授权历史": history_ok(sample.owner_history, history, listed, other_history, other_listed,
                                     accept=expected_accept),
    }, {
        "workspace": workspace, "preview_id": sample.original["id"],
        "before": {"status": sample.view["status"], "version": sample.view["version"],
                   "codes": planned_codes(sample.view), "aged_from_to": sample.aging},
        "owner_get": response_summary(reopened, old_code), "owner_apply": response_summary(applied, old_code),
        "second_get": response_summary(other_get, old_code), "second_apply": response_summary(other_apply, old_code),
        "history": {"status": history["status"], "version": history["version"], "actor": history["actor_id"],
                    "codes": planned_codes(history), "both_equal": history == other_history},
        "database": {"record_status": after_apply.records[sample.original["id"]]["status"],
                     "record_version": current_version, "read_unchanged": before == after_get,
                     "write_unchanged": before == after_apply, "target_codes": sorted(configured_codes(after_apply))},
        "audit": {"owner_get_no_write": owner_get_audit, "owner_apply": owner_apply_audit,
                  "second_get_no_write": second_get_audit, "second_apply": second_apply_audit},
    })


def verify_new_owner(
    legacy: Legacy, sample: Scenario, owner: int, other_token: str, other_id: int,
) -> tuple[dict[str, bool], JsonObject]:
    site = legacy.site
    client, workspace, old_code = site.client, sample.workspace, legacy.deferred_code
    other_auth, original_auth = headers(other_token, workspace), headers(site.root_token, workspace)
    before_old = snapshot(site, workspace)
    old_upload = upload(client, other_auth, legacy.mixed.content)
    after_old = snapshot(site, workspace)
    new_upload = upload(client, other_auth, legacy.ordinary.content)
    assert_status(new_upload, 201)
    issued = new_upload.json()
    assert issued["id"] != sample.original["id"] and issued["version"] == 1 and issued["status"] == "preview"
    before = snapshot(site, workspace)
    path = f"{PREVIEWS}/{issued['id']}"
    own_get = client.get(path, headers=other_auth)
    first_owner_get = client.get(path, headers=original_auth)
    first_owner_apply = apply(client, original_auth, issued)
    before_apply = snapshot(site, workspace)
    own_apply = apply(client, other_auth, issued)
    after = snapshot(site, workspace)
    history = get(site, other_auth, f"{HISTORY}/{issued['id']}")
    return ({
        "新FDE可创建读取本人普通预览": (
            own_get.status_code == 200 and own_get.json() == issued and old_code not in own_get.text
            and safe_payloads(issued) and audit(site, workspace, new_upload, original_auth, other_id,
                                               "transfer.preview", issued["id"])
            and audit(site, workspace, own_get, original_auth, other_id, None)
        ),
        "新FDE可应用本人普通预览": (
            own_apply.status_code == 200 and own_apply.json() == applied_expected(issued)
            and changed_by_normal_apply(before_apply, after, issued)
            and history["actor_id"] == other_id and history["version"] == issued["version"] + 1
            and audit(site, workspace, own_apply, original_auth, other_id, "transfer.apply", issued["id"],
                      created_guides=new_native_guides(before_apply, after))
        ),
        "第一名FDE不能接管新预览": (
            neutral(first_owner_get, 404, old_code) and neutral(first_owner_apply, 404, old_code)
            and before == before_apply and audit(site, workspace, first_owner_get, original_auth, owner, None)
            and audit(site, workspace, first_owner_apply, original_auth, owner, "transfer.denied")
        ),
        "新FDE仍不能上传同部署旧混合包": (
            before_old == after_old and neutral(old_upload, 409, old_code)
            and audit(site, workspace, old_upload, original_auth, other_id, "transfer.denied")
        ),
    }, {
        "workspace": workspace, "preview_id": issued["id"], "actor": history["actor_id"],
        "old_upload": response_summary(old_upload, old_code), "new_upload": response_summary(new_upload, old_code),
        "own_get": response_summary(own_get, old_code), "own_apply": response_summary(own_apply, old_code),
        "first_owner_get": response_summary(first_owner_get, old_code),
        "first_owner_apply": response_summary(first_owner_apply, old_code),
    })


def test_deferred_mixed_preview_is_unreadable_in_all_states(legacy: Legacy) -> None:
    site = legacy.site
    owner = get(site, site.admin, f"{API}/auth/me")["user_id"]
    other_token, other_id = second_fde(site)
    statuses: tuple[PreviewStatus, ...] = ("preview", "expired", "applied")
    samples = [staged_case(legacy, status, mixed=mixed, owner=owner)
               for mixed in (True, False) for status in statuses]
    legacy.defer(site.sign_in("财务总监"))
    source_after_deferral = snapshot(site, site.id)
    results = {}
    for sample in samples:
        label = f"{'mixed' if sample.mixed else 'normal'}_{sample.status}"
        checks, evidence = observe(legacy, sample, owner, other_token, other_id)
        results[label] = checks
        print("e1325_preview_state", dumps({"case": label, "checks": checks, **evidence}, ensure_ascii=False))

    new_checks, new_evidence = verify_new_owner(legacy, samples[0], owner, other_token, other_id)
    results["new_fde"] = new_checks
    print("e1325_preview_state", dumps({"case": "new_fde", "checks": new_checks, **new_evidence},
                                       ensure_ascii=False))
    assert snapshot(site, site.id) == source_after_deferral, "目标预览操作不得改动源厂迁厂和指导书记录"
    failed = {label: [name for name, passed in checks.items() if not passed]
              for label, checks in results.items() if not all(checks.values())}
    assert not failed, failed
