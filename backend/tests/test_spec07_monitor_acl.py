"""AC-02 e1369：单撤原件读权后，日常委托不能继续派送或生成观察。"""

import json
from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.exploration_asset import DocumentPurpose, ExplorationSource
from app.infra.worker_queue import Claim, Queue, Task
from app.modules.exploration.models import ExplorationAsset, MonitorObservation, MonitorRevocation
from app.modules.exploration.worker import KIND, schedule
from app.modules.system.models import AuditLog, as_utc
from app.worker import execute
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_deferred import business_snapshot, independent_database, rejection_audit
from tests.test_spec07_document_purpose import ASSETS, DENIED, Original, Scenario, upload
from tests.test_spec07_exploration_protected import Site, business_writes
from tests.test_spec07_monitor_history import (
    VERSION_FIELDS,
    assert_contract,
    checked,
    concealed,
    denied,
    document_site,
    history_page,
    read,
    save_monitor,
)
from tests.test_system_contract import API, AUDIT_LOGS, JsonObject, PublicResponse, assert_status

pytestmark = [pytest.mark.slow, pytest.mark.sqlite_slow]
acl_site = document_site
RUN = "exploration.monitor.run"
RUN_DENIED = "exploration.monitor.authorization_denied"
TITLE = "铸模温标每日核验 ACL1369"

Observation = tuple[int, datetime, str, JsonObject]
TaskState = tuple[int, str, int, str | None]


def witness(label: str, value: object) -> None:
    print(f"STORE {label} " + json.dumps(value, ensure_ascii=False, default=str), flush=True)


def tasks(site: Site, asset: int, label: str) -> list[TaskState]:
    with independent_database(site) as db:
        rows = list(db.execute(
            select(Task.id, Task.state, Task.attempt, Task.error).where(
                Task.workspace_id == site.id, Task.kind == KIND,
                Task.payload["asset"].as_integer() == asset,
            ).order_by(Task.id),
        ).tuples())
    witness(label, rows)
    return rows


def next_due(site: Site, asset: int) -> Queue:
    with independent_database(site) as db:
        due = db.get_one(ExplorationAsset, asset).next_run_at
    assert due is not None, "本人真实每日委托应有下一次到期时间"
    clock = as_utc(due) + timedelta(seconds=1)
    witness("queue.clock", clock)
    return Queue(site.app.state.session_factory, clock=lambda: clock)


def claim_monitor(site: Site, queue: Queue, asset: int) -> Claim | None:
    claim = queue.claim(kinds=(KIND,))
    if claim is not None:
        assert claim.payload["asset"] == asset and claim.workspace_id == site.id
        witness("queue.claim", {"id": claim.id, "version": claim.payload["version"]})
    return claim


def observations(site: Site, asset: int, label: str) -> list[Observation]:
    with independent_database(site) as db:
        records = list(db.execute(
            select(MonitorObservation.id, MonitorObservation.at, MonitorObservation.status,
                   MonitorObservation.summary).where(MonitorObservation.asset_id == asset)
            .order_by(MonitorObservation.id),
        ).tuples())
    witness(label, records)
    return records


def visible_runs(response: PublicResponse, records: list[Observation], total: int) -> bool:
    items = [{"id": key, "at": as_utc(at).isoformat(), "status": status, "metrics": summary["metrics"]}
             for key, at, status, summary in reversed(records)]
    return response.status_code == 200 and response.json() == {
        "items": items, "total": total, "limit": 20, "offset": 0,
    }


def monitor_proof(site: Site, asset: int, original: Original) -> tuple:
    with independent_database(site) as db:
        monitor = db.get_one(ExplorationAsset, asset)
        linked = db.execute(select(ExplorationSource.document_id, ExplorationSource.document_version)
                            .where(ExplorationSource.asset_id == asset)).tuples().all()
        purpose = db.scalar(select(DocumentPurpose.purpose)
                            .where(DocumentPurpose.document_id == original.id))
        origin = monitor.originating_session_id
        assert linked == [(original.id, original.version)] and origin
        assert db.get(MonitorRevocation, origin) is None
        witness("monitor.source", {"asset": asset, "actor": monitor.actor_id,
                                   "purpose": purpose, "linked": linked, "daily": True})
        return (purpose, monitor.actor_id, monitor.workspace_id, origin,
                monitor.path["authority"], monitor.path["audience"])


def run_marker(site: Site, asset: int) -> tuple[datetime | None, str | None]:
    with independent_database(site) as db:
        row = db.get_one(ExplorationAsset, asset)
        return row.last_run_at, row.last_run_status


def read_acl(site: Site, original: Original, manager: dict[str, str], label: str) -> JsonObject:
    return checked(label, site.client.get(f"{original.url}/acl", headers=manager), 200)


def without_acl_revision(acl: JsonObject) -> JsonObject:
    return {key: value for key, value in acl.items() if key != "revision"}


def run_audits(site: Site, actor: int, asset: int, label: str) -> Sequence[tuple[int, str, object]]:
    actions = (RUN, RUN_DENIED)
    with independent_database(site) as db:
        stored = list(db.execute(select(AuditLog.id, AuditLog.action, AuditLog.diff).where(
            AuditLog.workspace_id == site.id, AuditLog.user_id == actor,
            AuditLog.resource_id == asset, AuditLog.action.in_(actions),
        ).order_by(AuditLog.id)).tuples())
    public = site.client.get(AUDIT_LOGS, headers=site.admin, params={"user_id": actor, "limit": 200})
    assert_status(public, 200)
    shown = sorted((entry["id"], entry["action"], entry["diff"]) for entry in public.json()
                   if entry["action"] in actions and entry["resource_id"] == asset)
    witness(f"{label}.db", stored)
    witness(f"{label}.public", shown)
    assert shown == stored
    return stored


@pytest.mark.parametrize("case", ("ACL-01", "ACL-02", "CTL-01", "CTL-02", "logout-after-claim"))
def test_daily_monitor_obeys_current_document_read_grant(acl_site: Site, case: str) -> None:
    site = acl_site
    owner, manager = site.sign_in("老板"), site.sign_in("商务专员")
    actor: int = site.account("老板")["user_id"]
    uploader: int = site.account("商务专员")["user_id"]
    probe = Scenario(site, owner)
    keyword = "铸模温标巡检"
    quote = f"{keyword}由值班员每两小时复核一次，合成标记 ACL1369。"
    original = upload(probe, manager, "铸模温标操作规程.md", f"铸模作业\n\n{quote}\n",
                      keyword, quote, named=True)
    other_quote = "冷却液领用记录由班组独立保管，合成标记 NOS1369。"
    other = upload(probe, manager, "冷却液领用手册.md", f"冷却液领用\n\n{other_quote}\n",
                   "冷却液领用记录", other_quote, named=True)
    wait_for_template_indexes(site.client, {original.id, other.id})
    assert probe.purpose("setup.general", original, manager, "general", (204,))
    acl = read_acl(site, original, manager, "setup.acl")
    other_acl = read_acl(site, other, manager, "setup.other_acl")
    assert acl["scope_type"] == "USER"
    assert {entry["user_id"]: entry["access"] for entry in acl["user_grants"]} == {
        actor: "READ", uploader: "READ",
    }
    for document in (original, other):
        checked("setup.reader", site.client.get(document.url, headers=owner), 200)
    answer = probe.query("setup.verified", original, read_only=False)
    assert not probe.failures, probe.failures
    saved = save_monitor(site, owner, answer, TITLE, daily=True)
    asset: int = saved["id"]
    url = f"{ASSETS}/{asset}"
    runs, versions = f"{url}/observations", f"{url}/history"
    proof = monitor_proof(site, asset, original)
    assert proof[:3] == ("general", actor, site.id)
    assert checked("setup.detail", site.client.get(url, headers=owner), 200)["daily"] is True
    assert visible_runs(read(site, "setup.empty", runs, owner), [], 0)

    queue = next_due(site, asset)
    schedule(site.app, queue)
    first = claim_monitor(site, queue, asset)
    assert first is not None
    execute(site.app, queue, first)
    assert tasks(site, asset, "positive.tasks") == [(first.id, "SUCCEEDED", 1, None)]
    first_records = observations(site, asset, "positive.observations")
    assert len(first_records) == 1 and first_records[0][2] in {"ok", "partial"}
    assert visible_runs(read(site, "positive.observations", runs, owner), first_records, 1)
    first_audit = run_audits(site, actor, asset, "positive.audit")
    assert len(first_audit) == 1 and first_audit[0][1] == RUN
    previous_marker = run_marker(site, asset)
    assert previous_marker == first_records[0][1:3]
    version_page = checked("positive.history", site.client.get(versions, headers=owner), 200)
    [version] = version_page["items"]
    assert set(version) == VERSION_FIELDS
    revision = f"{versions}/{version['id']}"

    queue = next_due(site, asset)
    second = None
    if case in {"ACL-02", "logout-after-claim"}:
        schedule(site.app, queue)
        staged = tasks(site, asset, "second.before_revoke")
        assert len(staged) == 2 and staged[-1][1:] == ("QUEUED", 0, None)
        second = claim_monitor(site, queue, asset)
        assert second is not None and second.id == staged[-1][0]
        if case == "logout-after-claim":
            assert_status(site.client.post(f"{API}/auth/logout", headers=owner), 204)
            renewed = site.sign_in("老板")
            assert_status(site.client.get(original.url, headers=renewed), 200)
            assert read_acl(site, original, manager, "unchanged.acl") == acl
            execute(site.app, queue, second)
            assert tasks(site, asset, "logout.tasks")[-1] == (second.id, "SUCCEEDED", 1, None)
            assert observations(site, asset, "logout.observations") == first_records
            assert run_marker(site, asset) == previous_marker
            actions = run_audits(site, actor, asset, "logout.audit")
            assert actions[:1] == first_audit and [a for _, a, _ in actions] == [RUN, RUN_DENIED]
            return

    acl_revoked = case in {"ACL-01", "ACL-02"}
    contract = case == "CTL-01"
    if acl_revoked:
        remaining = [entry for entry in acl["user_grants"] if entry["user_id"] != actor]
        revoked = site.client.put(
            f"{original.url}/acl", headers=manager, json={**acl, "user_grants": remaining},
        )
        Scenario.trace("second.revoke", revoked)
        assert_status(revoked, 204)
    elif contract:
        assert probe.purpose("second.contract", original, manager, "contract", (204,))

    expected_grants = [entry for entry in acl["user_grants"]
                       if not acl_revoked or entry["user_id"] != actor]
    new_acl = read_acl(site, original, manager, "second.acl")
    assert without_acl_revision(new_acl) == without_acl_revision(
        {**acl, "user_grants": expected_grants},
    )
    assert read_acl(site, other, manager, "second.other_acl") == other_acl
    checked("second.other_reader", site.client.get(other.url, headers=owner), 200)
    checked("second.uploader", site.client.get(original.url, headers=manager), 200)
    proof_now = monitor_proof(site, asset, original)
    assert proof_now == ("contract" if contract else "general", *proof[1:])
    source_read = read(site, "second.reader", original.url, owner)
    if acl_revoked:
        assert denied(source_read, original.filename, original.quote)
    else:
        assert_status(source_read, 200)
    before = read(site, "second.observations.before", runs, owner)
    business_before = (business_snapshot(site)[1:], business_writes(site))
    tasks_before = tasks(site, asset, "second.before_schedule")

    if case != "ACL-02":
        schedule(site.app, queue)
        staged = tasks(site, asset, "second.after_schedule")
        second = claim_monitor(site, queue, asset)
    else:
        staged = tasks_before
    if second is not None:
        execute(site.app, queue, second)

    final_tasks = tasks(site, asset, "second.after_worker")
    final_records = observations(site, asset, "second.persisted")
    final_marker = run_marker(site, asset)
    witness("second.last_run", [previous_marker, final_marker])
    final_audit = run_audits(site, actor, asset, "second.audit")
    after = read(site, "second.observations.after", runs, owner)
    card = read(site, "second.asset", url, owner)
    index = read(site, "second.list", ASSETS, owner, kind="monitor")
    history = read(site, "second.history", versions, owner)
    version_detail = read(site, "second.version", revision, owner)
    markers = (TITLE, original.filename, original.quote, as_utc(first_records[0][1]).isoformat())

    checks = {
        f"{case}.version_history": history.status_code == 200 and history.json() == version_page,
        f"{case}.untouched_business": business_before == (
            business_snapshot(site)[1:], business_writes(site),
        ),
    }
    if case == "CTL-02":
        checks.update({
            "CTL-02.scheduler_worker": len(staged) == 2 and staged[-1][1:] == ("QUEUED", 0, None)
            and second is not None and final_tasks[-1] == (second.id, "SUCCEEDED", 1, None),
            "CTL-02.observations": visible_runs(before, first_records, 1) and len(final_records) == 2
            and final_records[:1] == first_records and final_records[-1][2] in {"ok", "partial"}
            and final_marker == final_records[-1][1:3] and visible_runs(after, final_records, 2),
            "CTL-02.audit_and_card": final_audit[:1] == first_audit and len(final_audit) == 2
            and final_audit[-1][1] == RUN and card.status_code == 200
            and card.json()["status"] == "active" and card.json()["daily"] is True,
        })
    else:
        refused = site.client.post(f"{url}/run", headers=owner)
        Scenario.trace("second.manual_refusal", refused)
        audit = rejection_audit(site, refused, actor, {DENIED})
        witness("second.manual_refusal.audit", audit)
        after_refusal = read(site, "second.observations.after_refusal", runs, owner)
        checks.update({
            f"{case}.history_card_and_version": card.status_code == index.status_code == 200
            and card.json()["status"] == "deferred" and card.json()["title"] == "历史监控"
            and any(item["id"] == asset and item["status"] == "deferred"
                    and item["title"] == "历史监控" for item in index.json()["items"])
            and version_detail.status_code == 200 and version_detail.json() == version
            and all(concealed(response, *markers) for response in
                    (card, index, history, version_detail)),
            f"{case}.no_observation": final_records == first_records
            and final_marker == previous_marker
            and observations(site, asset, "second.after_refusal.persisted") == first_records
            and run_marker(site, asset) == previous_marker,
            f"{case}.no_worker_run_audit": final_audit == first_audit,
            f"{case}.neutral_manual_refusal": denied(
                refused, *markers, codes=(403, 404) if acl_revoked else (409,),
            ) and audit == (1, 1, True) and business_before == (
                business_snapshot(site)[1:], business_writes(site),
            ),
        })
        if case != "ACL-02":
            checks[f"{case}.no_dispatch"] = staged == final_tasks == tasks_before and second is None
        if acl_revoked:
            checks[f"{case}.no_public_observations"] = all(
                denied(response, *markers) for response in (before, after, after_refusal)
            )
        else:
            _, at, status, _ = first_records[0]
            checks["CTL-01.public_history"] = all(
                history_page(response, [(as_utc(at), status)], total=1, limit=20, offset=0)
                for response in (before, after, after_refusal)
            )
    assert_contract(checks)
