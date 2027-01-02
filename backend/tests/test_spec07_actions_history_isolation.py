"""通过授权台账历史出口回放旧快照，审计来自独立事务。"""

from collections.abc import Iterator
from copy import deepcopy
from secrets import token_urlsafe
from typing import cast

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.modules.external_actions.models import RunEvent, Step
from tests.test_spec07_actions_protected_http import (
    ORDER,
    ROOT,
    Case,
    LoopbackTransport,
    Target,
    accepted,
    bind_external_http,
    case,
    target,
)
from tests.test_spec07_actions_slice import configured, install_when_isolated
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    OpenClient,
    admin_token,
    create_workspace,
    headers,
)

__all__ = ["case", "install_when_isolated", "target"]

UNAVAILABLE = {"detail": "暂时无法读取落仓台账，请稍后重试"}


@pytest.fixture
def sqlite_history_case(
    open_client: OpenClient, isolated_env: dict[str, str],
    target: Target, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Case]:
    assert make_url(isolated_env["DATABASE_URL"]).get_backend_name() == "sqlite"
    bind_external_http(target, monkeypatch)
    with open_client() as client:
        app = cast(FastAPI, client.app)
        admin = admin_token(client, isolated_env)
        password = token_urlsafe(24)
        demo = accepted(client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(admin),
            json={"code": "history-boundary", "initial_passwords": dict.fromkeys(
                ("chair", "finance-clerk"), password,
            )},
        ), 201)
        site = demo["workspace"]["id"]
        foreign = create_workspace(client, admin, "history-other", "历史隔离对照厂")["id"]
        app.state.external_transport = LoopbackTransport()
        yield Case(
            client, app, target, site, headers(admin, site),
            {account["role"]: account for account in demo["accounts"]}, password, foreign,
        )


def history_refusals(case: Case) -> list[dict]:
    response = case.client.get(AUDIT_LOGS, headers=case.fde, params={
        "action": "external.ledger.unavailable",
    })
    assert response.status_code == 200
    return response.json()


def check_old_cross_workspace_snapshot(case: Case) -> None:
    _, steps = configured(case)
    run = accepted(case.submit(case.login("老板"), "history-old-cross-workspace", steps), 202)
    finance = case.login("财务专员")
    root = f"{ROOT}/runs/{run['id']}"
    history = f"{root}/history"
    global_events = f"{API}/workspaces/{case.site}/history?kind=external_run_event&q={ORDER}"
    original = accepted(case.client.get(history, headers=finance), 200)["items"][0]
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        event = db.get_one(RunEvent, original["id"])
        snapshot = deepcopy(event.snapshot)
        first = db.get_one(Step, run["steps"][0]["id"])
        foreign = Step(
            workspace_id=case.foreign, run_id=event.run_id, position=2,
            connector_id=first.connector_id, connector_version=first.connector_version,
            action=first.action, external_no="history-outbound-other", status="succeeded",
            receipt_no="history-receipt-other", attempt=1,
        )
        db.add(foreign)
        db.flush()
        after = deepcopy(snapshot)
        after["version"] = 2
        next_event = RunEvent(
            run_id=event.run_id, version=2, status=event.status, event="receipt",
            snapshot=after, step_id=first.id,
        )
        db.add(next_event)
        db.flush()
        next_id = next_event.id
        polluted = deepcopy(snapshot)
        polluted["steps"].append({
            **polluted["steps"][0], "id": foreign.id,
            "external_no": foreign.external_no, "receipt_no": foreign.receipt_no,
        })
        event.snapshot = polluted

    urls = [history, f"{history}/{original['id']}", f"{history}/{next_id}", global_events]
    responses = [case.client.get(url, headers=finance) for url in urls]
    print("旧快照列表 / 事件详情 / 前值 / 全站事件:", [r.status_code for r in responses])
    assert [response.status_code for response in responses] == [503] * len(urls)
    assert all(response.json() == UNAVAILABLE for response in responses)
    audits = history_refusals(case)
    assert len(audits) == len(urls)
    assert all(row["resource_id"] is None for row in audits)
    assert "history-receipt-other" not in str(audits)

    with sessions.begin() as db:
        event = db.get_one(RunEvent, original["id"])
        assert event.snapshot == polluted
        assert db.scalar(select(Step.receipt_no).where(Step.id == foreign.id)) == "history-receipt-other"
        event.snapshot = snapshot
        event.step_id = foreign.id
    refused = case.client.get(history, headers=finance)
    assert refused.status_code == 503 and refused.json() == UNAVAILABLE
    with sessions.begin() as db:
        event = db.get_one(RunEvent, original["id"])
        event.step_id = None
        altered = deepcopy(snapshot)
        altered["steps"][0]["receipt_no"] = "history-receipt-other"
        event.snapshot = altered
    refused = case.client.get(f"{history}/{next_id}", headers=finance)
    assert refused.status_code == 503 and refused.json() == UNAVAILABLE
    assert len(history_refusals(case)) == len(urls) + 2
    with sessions.begin() as db:
        db.get_one(RunEvent, original["id"]).snapshot = snapshot

    page = accepted(case.client.get(history, headers=finance), 200)
    assert [item["id"] for item in page["items"]] == [next_id, original["id"]]
    assert page["items"][1] == original
    detail = accepted(case.client.get(f"{history}/{next_id}", headers=finance), 200)
    assert detail["before"] == snapshot and detail["snapshot"] == after
    assert accepted(case.client.get(global_events, headers=finance), 200)["total"] == 2


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_sqlite_old_cross_workspace_snapshot(
    sqlite_history_case: Case,
) -> None:
    check_old_cross_workspace_snapshot(sqlite_history_case)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_postgres_old_cross_workspace_snapshot(case: Case) -> None:
    check_old_cross_workspace_snapshot(case)
