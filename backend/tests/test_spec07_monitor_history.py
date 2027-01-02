"""AC-02 e1348：真实个人运行历史、版本出口与当前授权。"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.exploration_asset import ExplorationSource
from app.infra.worker_queue import Queue
from app.modules.exploration.models import ExplorationAsset, MonitorObservation
from app.modules.exploration.worker import KIND, execute, schedule
from app.modules.system.models import as_utc, utc_now
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_deferred import business_snapshot, independent_database, rejection_audit
from tests.test_spec07_document_purpose import Scenario, upload
from tests.test_spec07_exploration_protected import (
    QUERY,
    RECEIVABLE_QUESTION,
    Site,
    business_writes,
    metrics,
    sandbox,
)
from tests.test_spec07_exploration_protected import (
    site as protected_site,
)
from tests.test_system_contract import (
    API,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
    assert_status,
)

ASSETS = f"{API}/exploration/assets"
site = protected_site
VERSION_FIELDS = {"id", "version", "at", "status", "actor_id"}
PRIVATE_FIELDS = {"metrics", "question", "path", "summary", "last_run_at", "last_run_status"}
TITLE = "铜辊回款内部记号 HXRED745"
OLD_QUESTION = "旧资料问句 SQ745 原文测点"
OLD_VALUE = "7546798.61"
OLD_STATE = "legacy-SQ745"
OLD_AT = datetime(2024, 4, 25, 3, 42, tzinfo=UTC)
DELIVERY_QUESTION = "查 SO-001 订单数量和已交付数量"


@pytest.fixture
def document_site(open_client: OpenClient, isolated_env: dict[str, str]) -> Iterator[Site]:
    # 真实上传依赖隔离 SQLite 应用的内置识别和索引 Worker。
    with open_client() as client:
        client.base_url = "https://testserver"
        yield sandbox(client, admin_token(client, isolated_env), "hx-monitor-history-document")


def checked(label: str, response: PublicResponse, *codes: int) -> JsonObject:
    Scenario.trace(label, response)
    assert_status(response, *codes)
    return response.json()


def read(
    site: Site, label: str, path: str, auth: dict[str, str], **params: str | int,
) -> PublicResponse:
    response = site.client.get(path, headers=auth, params=params)
    Scenario.trace(label, response)
    return response


def verified(site: Site, auth: dict[str, str], question: str) -> JsonObject:
    answer = checked("setup.query", site.client.post(
        QUERY, headers=auth, json=site.question(question),
    ), 200)
    assert answer["status"] in {"ok", "partial"} and metrics(answer)
    return answer


def save_monitor(
    site: Site, auth: dict[str, str], answer: JsonObject, title: str, *, daily: bool = False,
) -> JsonObject:
    follow_up = answer.get("follow_up")
    assert isinstance(follow_up, str) and follow_up
    return checked("setup.save", site.client.post(ASSETS, headers=auth, json={
        "kind": "monitor", "title": title, "follow_up": follow_up, "daily": daily,
    }), 201)


def retire_unlinked(row: ExplorationAsset) -> None:
    route = row.path["route"]
    assert isinstance(route, dict)
    legacy = {key: value for key, value in row.path.items() if key != "source_count"}
    row.path = {**legacy, "route": {**route, "tools": ["documents"]},
                "question": OLD_QUESTION, "scopes": {}}


def stored_observations(site: Site, asset_id: int) -> list[tuple[datetime, str, JsonObject]]:
    with independent_database(site) as db:
        return list(db.execute(
            select(MonitorObservation.at, MonitorObservation.status, MonitorObservation.summary)
            .where(MonitorObservation.asset_id == asset_id).order_by(MonitorObservation.id),
        ).tuples())


def valid_time(value: object, expected: datetime) -> bool:
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        actual = datetime.fromisoformat(value)
    except ValueError:
        return False
    return actual.utcoffset() is not None and actual == expected


def history_page(
    response: PublicResponse, expected: list[tuple[datetime, str]], *,
    total: int, limit: int, offset: int,
) -> bool:
    if response.status_code != 200:
        return False
    body = response.json()
    items = body.get("items")
    return (
        set(body) == {"items", "total", "limit", "offset"}
        and (body["total"], body["limit"], body["offset"]) == (total, limit, offset)
        and isinstance(items, list) and len(items) == len(expected)
        and all(
            isinstance(item, dict) and set(item) == {"at", "status"}
            and valid_time(item["at"], at) and item["status"] == status
            for item, (at, status) in zip(items, expected, strict=True)
        )
    )


def without_private_fields(value: object) -> bool:
    if isinstance(value, dict):
        return all(
            (key not in PRIVATE_FIELDS | {"before", "after"} or item is None)
            and without_private_fields(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return all(without_private_fields(item) for item in value)
    return True


def concealed(response: PublicResponse, *markers: str) -> bool:
    return all(marker not in response.text for marker in markers) and without_private_fields(
        response.json(),
    )


def denied(response: PublicResponse, *markers: str, codes: tuple[int, ...] = (403, 404)) -> bool:
    return (
        response.status_code in codes and set(response.json()) == {"detail"}
        and "X-Total-Count" not in response.headers and concealed(response, *markers)
    )


def assert_contract(checks: dict[str, bool]) -> None:
    for name, passed in checks.items():
        print(f"CONTRACT {name} {'PASS' if passed else 'FAIL'}", flush=True)
    assert all(checks.values()), [name for name, passed in checks.items() if not passed]


def test_unlinked_history_exposes_only_actual_runs_and_blocks_resumption(site: Site) -> None:
    owner = site.sign_in("老板")
    reader = site.sign_in("财务总监")
    foreign = sandbox(site.client, site.root_token, "hx-monitor-history-foreign")
    foreign_owner = foreign.sign_in("老板")
    lookup = verified(site, owner, RECEIVABLE_QUESTION)
    saved = save_monitor(site, owner, lookup, TITLE)
    asset_id = saved["id"]
    url = f"{ASSETS}/{asset_id}"
    observation_url, version_url = f"{url}/observations", f"{url}/history"
    empty = read(site, "H01.before", observation_url, owner)
    run = checked("H01.run", site.client.post(f"{url}/run", headers=owner), 200)
    actual = read(site, "H01.after", observation_url, owner)
    assert_status(actual, 200)
    [actual_item] = actual.json()["items"]
    real_time = datetime.fromisoformat(actual_item["at"])
    real_status = run["status"]
    versions = read(site, "H01.versions", version_url, owner)
    assert_status(versions, 200)
    [version] = versions.json()["items"]
    version_detail_url = f"{version_url}/{version['id']}"
    before_detail = read(site, "H01.version_detail", version_detail_url, owner)

    # 运行前后的观察来自 Web。计划任务真实领取后，再换成历史形态。
    with independent_database(site) as db:
        due = db.get_one(ExplorationAsset, asset_id).next_run_at
    assert due is not None
    clock = max(utc_now(), as_utc(due)) + timedelta(seconds=1)
    queue = Queue(site.app.state.session_factory, clock=lambda: clock)
    schedule(site.app, queue)
    stale = queue.claim(kinds=(KIND,))
    assert stale is not None and stale.payload["asset"] == asset_id
    with independent_database(site) as db, db.begin():
        row = db.get_one(ExplorationAsset, asset_id)
        retire_unlinked(row)
        row.next_run_at = clock
        db.add(MonitorObservation(asset_id=asset_id, epoch=0, at=OLD_AT, status=OLD_STATE,
                                  summary={"metrics": [{"value": OLD_VALUE}], "question": OLD_QUESTION}))
        # 旧版曾把授权拒绝存为观察。夹在两次实际运行之间，排除后第二页仍需填满。
        db.add(MonitorObservation(asset_id=asset_id, epoch=0, at=real_time - timedelta(seconds=1),
                                  status="reauthorize", summary={"metrics": []}))
    before_writes = (business_snapshot(site), business_writes(site), stored_observations(site, asset_id))
    assert len(before_writes[-1]) == 3

    first = read(site, "H02.first", observation_url, owner, limit=1, offset=0)
    second = read(site, "H02.second", observation_url, owner, limit=1, offset=1)
    out = read(site, "H02.beyond", observation_url, owner, limit=1, offset=2)
    listing = read(site, "H03.list", ASSETS, owner, kind="monitor")
    detail = read(site, "H03.detail", url, owner)
    later_versions = read(site, "H03.versions", version_url, owner)
    later_detail = read(site, "H03.version_detail", version_detail_url, owner)
    asset_search = read(site, "H03.asset_search", ASSETS, owner, kind="monitor", q=TITLE)
    version_search = read(site, "H03.version_search", version_url, owner, q=TITLE)
    markers = (TITLE, OLD_QUESTION, OLD_STATE, OLD_VALUE, actual_item["at"])

    rejected = [
        (read(site, f"H04.{subject}.{entry}", path, auth), codes)
        for subject, auth, codes in (("other", reader, (403, 404)),
                                     ("foreign", foreign_owner, (403, 404)),
                                     ("anonymous", {}, (401,)))
        for entry, path in (("runs", observation_url), ("versions", version_url),
                            ("version_detail", version_detail_url))
    ]

    refused = site.client.post(f"{url}/run", headers=owner)
    Scenario.trace("H05.rerun", refused)
    audit = rejection_audit(site, refused, site.account("老板")["user_id"], {"exploration.write.denied"})
    form = {"version": saved["version"], "title": "试图恢复的旧监控", "status": "active"}
    edit = site.client.put(url, headers=owner, json=form)
    Scenario.trace("H05.edit", edit)
    renew = site.client.put(url, headers=owner, json={**form, "reauthorize": True, "daily": True})
    Scenario.trace("H05.renew", renew)
    execute(site.app, queue, stale)
    schedule(site.app, queue)
    planned = queue.claim(kinds=(KIND,))
    after_writes = (business_snapshot(site), business_writes(site), stored_observations(site, asset_id))
    after = read(site, "H05.after", observation_url, owner, limit=1, offset=0)

    control_answer = verified(site, owner, DELIVERY_QUESTION)
    control = save_monitor(site, owner, control_answer, "交货数量独立监控")
    normal_url = f"{ASSETS}/{control['id']}"
    normal_run = checked("H06.run", site.client.post(f"{normal_url}/run", headers=owner), 200)
    normal_obs = read(site, "H06.observations", f"{normal_url}/observations", owner)
    normal_versions = read(site, "H06.versions", f"{normal_url}/history", owner)
    assert_status(normal_versions, 200)
    [normal_event] = normal_versions.json()["items"]
    normal_detail = read(site, "H06.detail", f"{normal_url}/history/{normal_event['id']}", owner)

    assert_contract({
        "H01.real_metric_run": empty.status_code == 200 and empty.json()["total"] == 0
        and actual.json()["total"] == 1 and real_time.utcoffset() is not None
        and actual_item["status"] == real_status and metrics(run) == metrics(lookup)
        and bool(actual_item["metrics"]),
        "H01.version_shape": set(version) == VERSION_FIELDS and before_detail.status_code == 200
        and {"before", "after"} <= set(before_detail.json()),
        "H02.first": history_page(first, [(real_time, real_status)], total=2, limit=1, offset=0),
        "H02.second": history_page(second, [(OLD_AT, "unknown")], total=2, limit=1, offset=1),
        "H02.beyond": history_page(out, [], total=2, limit=1, offset=2),
        "H03.cards": detail.status_code == listing.status_code == 200
        and detail.json()["status"] == "deferred" and detail.json()["title"] == "历史监控"
        and any(item["id"] == asset_id and item["status"] == "deferred" and item["title"] == "历史监控"
                for item in listing.json()["items"])
        and all(concealed(response, *markers) for response in (detail, listing)),
        "H03.versions": later_versions.status_code == later_detail.status_code == 200
        and later_versions.json() == versions.json()
        and set(later_detail.json()) == VERSION_FIELDS
        and {key: version[key] for key in VERSION_FIELDS} == later_detail.json()
        and all(concealed(response, *markers) for response in (later_versions, later_detail)),
        "H03.searches": asset_search.status_code == version_search.status_code == 200
        and asset_search.json()["items"] == version_search.json()["items"] == []
        and asset_search.json()["total"] == version_search.json()["total"] == 0,
        "H04.identities": all(denied(response, *markers, codes=codes) for response, codes in rejected),
        "H05.rerun": denied(refused, *markers, codes=(409,)) and audit == (1, 1, True),
        "H05.unchanged": before_writes == after_writes and first.status_code == after.status_code == 200
        and first.json() == after.json(),
        "H05.cannot_resume": all(denied(response, *markers, codes=(409,)) for response in (edit, renew))
        and planned is None,
        "H06.independent_control": metrics(normal_run) == metrics(control_answer)
        and normal_obs.status_code == 200 and normal_obs.json()["total"] == 1
        and bool(normal_obs.json()["items"][0]["metrics"]) and set(normal_event) == VERSION_FIELDS
        and normal_detail.status_code == 200 and {"before", "after"} <= set(normal_detail.json())
        and normal_detail.json()["after"]["title"] == "交货数量独立监控",
    })


def test_unlinked_history_requires_unexpired_and_verifiable_original_authority(site: Site) -> None:
    owner = site.sign_in("老板")
    lookup = verified(site, owner, RECEIVABLE_QUESTION)
    daily = save_monitor(site, owner, lookup, "退出撤销监控", daily=True)
    short = save_monitor(site, owner, lookup, "短期授权监控")
    for saved in (daily, short):
        url = f"{ASSETS}/{saved['id']}/run"
        checked("H07.setup.run", site.client.post(url, headers=owner), 200)
    with independent_database(site) as db, db.begin():
        for saved in (daily, short):
            retire_unlinked(db.get_one(ExplorationAsset, saved["id"]))
    daily_url = f"{ASSETS}/{daily['id']}/observations"
    short_url = f"{ASSETS}/{short['id']}/observations"
    daily_before = read(site, "H07.daily.before_logout", daily_url, owner)
    short_before = read(site, "H07.short.before_expiry", short_url, owner)
    daily_record = stored_observations(site, daily["id"])
    short_record = stored_observations(site, short["id"])
    [(daily_at, daily_status, _)] = daily_record
    [(short_at, short_status, _)] = short_record

    # 过期的是旧委托期限。此时请求仍使用有效 Web 会话。
    with independent_database(site) as db, db.begin():
        row = db.get_one(ExplorationAsset, short["id"])
        original_path = row.path.copy()
        row.path = {**original_path, "authorization_expires_at": (
            utc_now() - timedelta(seconds=1)
        ).isoformat()}
    expired = read(site, "H07.short.expired", short_url, owner)
    with independent_database(site) as db, db.begin():
        row = db.get_one(ExplorationAsset, short["id"])
        row.path = {key: value for key, value in original_path.items() if key != "authority"}
    unclear = read(site, "H07.short.unknown_authority", short_url, owner)
    logout = site.client.post(f"{API}/auth/logout", headers=owner)
    Scenario.trace("H07.daily.logout", logout)
    assert_status(logout, 204)
    new_owner = site.sign_in("老板")
    revoked = read(site, "H07.daily.revoked", daily_url, new_owner)

    assert_contract({
        "H07.valid_daily_before_logout": history_page(
            daily_before, [(as_utc(daily_at), daily_status)], total=1, limit=20, offset=0,
        ),
        "H07.valid_short_before_expiry": history_page(
            short_before, [(as_utc(short_at), short_status)], total=1, limit=20, offset=0,
        ),
        "H07.expired": denied(expired, OLD_QUESTION, as_utc(short_at).isoformat(), codes=(401, 403, 404)),
        "H07.unknown": denied(unclear, OLD_QUESTION, as_utc(short_at).isoformat(), codes=(401, 403, 404)),
        "H07.revoked": denied(revoked, OLD_QUESTION, as_utc(daily_at).isoformat(), codes=(401, 403, 404)),
        "H07.observations_intact": daily_record == stored_observations(site, daily["id"])
        and short_record == stored_observations(site, short["id"]),
    })


def test_reclassified_document_history_rechecks_original_read_grant(document_site: Site) -> None:
    site = document_site
    owner, manager = site.sign_in("老板"), site.sign_in("商务专员")
    probe = Scenario(site, owner)
    filename, keyword = "冷却槽抽检规程.md", "冷却槽液位抽检"
    quote = f"{keyword}由值班员每两小时复核一次，记录代号 GRT528。"
    title = "冷却槽定向监控 GRT528"
    original = upload(probe, manager, filename, f"冷却槽抽检规程\n\n{quote}\n", keyword, quote, named=True)
    wait_for_template_indexes(site.client, {original.id})
    assert probe.purpose("H08.register", original, manager, "general", (204,))
    answer = probe.query("H08.query", original, read_only=False)
    assert not probe.failures, probe.failures
    saved = save_monitor(site, owner, answer, title)
    asset_id = saved["id"]
    url = f"{ASSETS}/{asset_id}"
    observation_url, version_url = f"{url}/observations", f"{url}/history"
    result = checked("H08.run", site.client.post(f"{url}/run", headers=owner), 200)
    assert any(original.is_citation(item) for item in result["evidence"])
    actual = read(site, "H08.before_reclassification", observation_url, owner)
    assert_status(actual, 200)
    [item] = actual.json()["items"]
    time = datetime.fromisoformat(item["at"])
    source_record = stored_observations(site, asset_id)
    with independent_database(site) as db:
        assert db.scalar(select(ExplorationSource.document_id).where(
            ExplorationSource.asset_id == asset_id,
        )) == original.id
    assert probe.purpose("H08.reclassify", original, manager, "contract", (204,))
    document_before = read(site, "H08.owner_original", original.url, owner)
    redacted = read(site, "H08.after_reclassification", observation_url, owner)
    version = read(site, "H08.version_locator", version_url, owner)
    assert_status(version, 200)
    [event] = version.json()["items"]

    acl = site.client.put(f"{original.url}/acl", headers=manager, json={
        "scope_type": "USER", "department_grants": [],
        "user_grants": [{"user_id": site.account("商务专员")["user_id"], "access": "READ"}],
    })
    Scenario.trace("H09.acl", acl)
    assert_status(acl, 200, 204)
    document_denied = read(site, "H09.owner_original", original.url, owner)
    document_manager = read(site, "H09.manager_original", original.url, manager)
    history_denied = read(site, "H09.owner_history", observation_url, owner)
    markers = (filename, keyword, quote, title, item["at"])
    other_entries = [
        read(site, "H09.asset_list", ASSETS, owner, kind="monitor"),
        read(site, "H09.asset_detail", url, owner),
        read(site, "H09.version_list", version_url, owner),
        read(site, "H09.version_detail", f"{version_url}/{event['id']}", owner),
    ]
    assert_contract({
        "H08.authorized_projection": document_before.status_code == 200
        and actual.json()["total"] == 1
        and history_page(redacted, [(time, result["status"])], total=1, limit=20, offset=0),
        "H09.live_revocation": document_manager.status_code == 200
        and denied(document_denied, filename, quote) and denied(history_denied, *markers),
        "H09.no_side_channel": all(
            response.status_code in (200, 403, 404) and concealed(response, *markers)
            for response in other_entries
        ),
        "H09.observations_intact": stored_observations(site, asset_id) == source_record,
    })
