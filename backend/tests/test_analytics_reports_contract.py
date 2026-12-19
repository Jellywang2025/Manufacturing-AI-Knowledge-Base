"""工单 #21 · AC-04。通过正式登录、分析、报告库与系统审计入口验证留档和分享。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Event

import pytest
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import Engine
from test_analytics_playbook_contract import (
    COLLECTION,
    PRIVATE_AMOUNT,
    PRIVATE_FILE,
    PRIVATE_TEXT,
    PlaybookCase,
    active_version,
    formal_anchor,
    no_material,
    run_analysis,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414

from tests.test_analytics_overview_contract import OVERVIEW, checked, read, read_list
from tests.test_metric_ruling_contract import SIGN
from tests.test_system_contract import API, AUDIT_LOGS, DEPARTMENTS, ROLES, JsonObject, serialized

REPORTS = f"{API}/analysis/reports"  # 拟定资源入口
REPORT_TITLE = "专项合同回款核对"
SHARE_ACTION = "analytics.report.share"  # 拟定系统审计事件编码
SNAPSHOT_FIELDS = (
    "generated_at",
    "batch_ids",
    "mapping_version_id",
    "ruling_version_id",
    "metrics",
    "warnings",
    "evidence",
    "checks",
    "limitations",
    "narrative",
)  # 拟定快照字段，生成时间、数据与证据为冻结行为


def save_run(case: PlaybookCase, title: str = REPORT_TITLE) -> tuple[str, JsonObject]:
    # 拟定 analysis_id、title、id、snapshot。保存服务端 S2 原生结果，禁止客户端拼快照。
    run = run_analysis(case, case.chair, COLLECTION)
    formal_anchor(run, case.documents["private"])
    assert run["warnings"]
    saved = case.client.post(
        REPORTS,
        headers=case.chair.auth,
        json={
            "analysis_id": run["analysis_id"],
            "title": title,
        },
    )
    checked(saved, 200, 201)
    details = saved.json()
    assert details["title"] == title
    return f"{REPORTS}/{details['id']}", run


def export_snapshot(case: PlaybookCase, path: str) -> JsonObject:
    # 拟定公开导出表示 format=json。测试约束导出必须携带同一份快照内容。
    exported = case.client.get(f"{path}/export", headers=case.chair.auth, params={"format": "json"})
    checked(exported, 200)
    assert "attachment" in exported.headers.get("content-disposition", "").lower()
    return exported.json()["snapshot"]


@pytest.mark.case_account_logins("chair", "employee")
def test_ac04_fresh_report_library_has_a_private_list_entry_point(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    assert read_list(case.client, case.chair.auth, REPORTS) == []
    assert read_list(case.client, case.employee.auth, REPORTS) == []


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac04_saved_analysis_stays_private_and_the_export_is_an_immutable_snapshot(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    path, original = save_run(case)
    own = read(client, case.chair.sign_in(client), path)
    assert own["id"] in {item["id"] for item in read_list(client, case.chair.auth, REPORTS)}
    snapshot = own["snapshot"]
    assert {field: snapshot[field] for field in SNAPSHOT_FIELDS} == {
        field: original[field] for field in SNAPSHOT_FIELDS
    }
    assert datetime.fromisoformat(snapshot["generated_at"]).tzinfo is not None
    assert snapshot["batch_ids"] and snapshot["ruling_version_id"] == case.ruling
    assert Decimal(str(snapshot["metrics"]["overdue_receivables"])) == 450
    assert snapshot["warnings"] and "HT-88" in serialized(snapshot["warnings"])
    assert export_snapshot(case, path) == snapshot

    for actor in (case.employee, case.manager, case.outsider):
        listed = client.get(REPORTS, headers=actor.auth)
        checked(listed, 200, 403)
        if listed.status_code == 200:
            assert own["id"] not in {item["id"] for item in listed.json()}
        for target in (path, f"{path}/export?format=json"):
            denied = client.get(target, headers=actor.auth, follow_redirects=False)
            checked(denied, 403, 404)
            no_material(denied.text, REPORT_TITLE, PRIVATE_FILE, PRIVATE_TEXT, PRIVATE_AMOUNT)

    # 走已上线的在线补录和口径发布，让新分析的数字、告警与口径真实变化。
    supplement = client.put(
        f"{OVERVIEW}/receivables/{case.contract_record}/supplement",
        headers=case.chair.auth,
        json={
            "payment_node": "验收后付款",
            "due_date": (case.today - timedelta(days=1)).isoformat(),
            "confirmed_amount": "1200",
            "explanation": "已核对双方结算台账及付款日期。",
        },
    )
    checked(supplement, 204)
    latest_ruling = active_version(client, case.chair.auth, case.ruling_card, SIGN, case.today)
    latest = run_analysis(case, case.chair, COLLECTION)
    assert latest["ruling_version_id"] == latest_ruling != case.ruling
    assert Decimal(str(latest["metrics"]["overdue_receivables"])) == 1600
    assert latest["warnings"] != snapshot["warnings"]
    assert read(client, case.chair.sign_in(client), path)["snapshot"] == snapshot
    assert export_snapshot(case, path) == snapshot


@pytest.mark.case_account_logins("chair", "employee", "manager", "outsider", "dept_reader", "custom_reader")
def test_ac04_restricted_sharing_requires_acknowledgment_and_audits_only_the_selected_grant(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    path, _ = save_run(case)
    report = read(client, case.chair.auth, path)
    report_id = report["id"]
    share = f"{path}/share"  # 拟定 POST
    # 拟定 user_ids、department_ids、acknowledge_restricted。分享本身不授予资料库权限。
    target = {"user_ids": [case.employee.id], "department_ids": []}
    initial = read_list(client, case.admin, AUDIT_LOGS)
    initial_ids = {entry["id"] for entry in initial}
    unconfirmed = client.post(share, headers=case.chair.auth, json=target)
    checked(unconfirmed, 409, 428)
    assert "受限" in unconfirmed.text and "确认" in unconfirmed.text
    checked(client.get(path, headers=case.employee.auth), 403, 404)
    assert not any(
        row["id"] not in initial_ids and row["action"] == SHARE_ACTION
        for row in read_list(client, case.admin, AUDIT_LOGS)
    )
    confirmed = {**target, "acknowledge_restricted": True}
    checked(client.post(share, headers=case.chair.auth, json=confirmed), 200, 204)
    checked(client.post(share, headers=case.chair.auth, json=confirmed), 200, 204)
    assert read(client, case.employee.sign_in(client), path)["id"] == report_id
    assert report_id in {item["id"] for item in read_list(client, case.employee.auth, REPORTS)}
    checked(client.get(path, headers=case.manager.auth), 403, 404)
    checked(client.get(path, headers=case.outsider.auth), 403, 404)
    checked(
        client.post(
            share,
            headers=case.employee.auth,
            json={
                "user_ids": [case.manager.id],
                "department_ids": [],
                "acknowledge_restricted": True,
            },
        ),
        403,
        404,
    )
    checked(client.get(case.documents["private"].url, headers=case.employee.auth), 403, 404)
    checked(
        client.post(
            share,
            headers=case.chair.auth,
            json={
                "user_ids": [case.outsider.id],
                "department_ids": [],
                "acknowledge_restricted": True,
            },
        ),
        400,
        403,
        404,
        422,
    )

    shares = [
        row
        for row in read_list(client, case.admin, AUDIT_LOGS)
        if row["id"] not in initial_ids and row["action"] == SHARE_ACTION
    ]
    (grant,) = shares
    assert (grant["user_id"], grant["resource_id"]) == (case.chair.id, report_id)
    assert datetime.fromisoformat(grant["created_at"]).tzinfo is not None
    assert grant["diff"] == {
        "before": {"user_ids": [], "department_ids": []},
        "after": {"user_ids": [case.employee.id], "department_ids": []},
    }

    # 部门分享用第二份独立快照，验证分享后同部门与对照部门的真实可见差异。
    department_title = "部门回款留档"
    second_path, _ = save_run(case, department_title)
    assert second_path != path
    checked(
        client.post(
            f"{second_path}/share",
            headers=case.chair.auth,
            json={
                "user_ids": [],
                "department_ids": [case.sales],
                "acknowledge_restricted": True,
            },
        ),
        200,
        204,
    )
    assert read(client, case.manager.auth, second_path)["title"] == department_title
    assert read(client, case.dept_reader.auth, second_path)["title"] == department_title
    checked(client.get(second_path, headers=case.custom_reader.auth), 403, 404)
    checked(client.get(second_path, headers=case.outsider.auth), 403, 404)
    assert read(client, case.chair.auth, path)["snapshot"] == report["snapshot"]


@pytest.mark.parametrize("revoke", ["department", "role"])
@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_revocation_defeats_in_flight_report_share_to_an_earlier_account(
    playbook_case: PlaybookCase,
    revoke: str,
) -> None:
    case = playbook_case
    app = case.client.app
    assert isinstance(app, FastAPI)
    engine: Engine = app.state.session_factory.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("用 PostgreSQL 独立事务测试分享与组织撤权竞争")
    sender, recipient = case.employee, case.manager
    assert int(recipient.id) < int(sender.id)
    payload = run_analysis(case, sender, COLLECTION)
    saved = case.client.post(
        REPORTS,
        headers=sender.auth,
        json={
            "analysis_id": payload["analysis_id"],
            "title": "并发分享验证",
        },
    )
    checked(saved, 200, 201)
    report_id = saved.json()["id"]
    if revoke == "department":
        revoke_path = f"{DEPARTMENTS}/{case.sales}/disable"
    else:
        role_id = read(case.client, recipient.auth, f"{API}/auth/me")["role_ids"][0]
        revoke_path = f"{ROLES}/{role_id}/disable"
    ready, proceed = Event(), Event()

    def pause_share(_conn, _cursor, statement, _params, _context, _many) -> None:
        if "pg_advisory_xact_lock(73572100" in statement and not ready.is_set():
            ready.set()
            assert proceed.wait(8)

    event.listen(engine, "before_cursor_execute", pause_share)
    try:
        with ThreadPoolExecutor(max_workers=2) as requests:
            share = requests.submit(
                case.client.post,
                f"{REPORTS}/{report_id}/share",
                headers=sender.auth,
                json={
                    "user_ids": [recipient.id],
                    "department_ids": [],
                    "acknowledge_restricted": True,
                },
            )
            try:
                assert ready.wait(6)
                disabled = requests.submit(case.client.post, revoke_path, headers=case.admin)
                checked(disabled.result(timeout=5), 204)
            finally:
                proceed.set()
            checked(share.result(timeout=6), 401, 403, 404, 422)
    finally:
        event.remove(engine, "before_cursor_execute", pause_share)
    rows = read_list(case.client, case.admin, AUDIT_LOGS)
    assert all(row["action"] != SHARE_ACTION or row["resource_id"] != report_id for row in rows)
