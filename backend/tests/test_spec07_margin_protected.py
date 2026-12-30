"""#61 AC-04：华兴真实原单、财务口径和 STOP 的公开保护契约。"""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from threading import Event
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.infra.worker_queue import Queue
from app.modules.harness.models import HistoryEntry, Outbox, Proposal
from app.modules.system.models import UserRole
from app.worker import execute
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.sqlite_case_template import PreparedAdminClient
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_system_contract import (
    API,
    ROLES,
    USERS,
    JsonObject,
    assert_status,
    create_workspace,
    headers,
    login,
)

MARGIN = f"{API}/margin"
ORDERS = f"{MARGIN}/orders"
POLICY = f"{MARGIN}/policy"
QUERY = f"{MARGIN}/query"
HARNESS = f"{API}/harness"
NORMAL, EXPEDITE, MISSING, RED = "SO-001", "HX-SO-CASH-A", "HX-SO-CASH-B", "SO-002"
DIRECTOR, CLERK, SALES, CHAIR = "财务总监", "财务专员", "销售专员", "老板"
type Auth = dict[str, str]


@dataclass(frozen=True)
class Huaxing:
    client: TestClient
    token: str
    seed: JsonObject

    @property
    def workspace(self) -> int:
        return self.seed["workspace"]["id"]

    @property
    def admin(self) -> Auth:
        return headers(self.token, self.workspace)

    @property
    def sessions(self) -> sessionmaker[Session]:
        app = self.client.app
        assert isinstance(app, FastAPI)
        return app.state.session_factory

    def account(self, role: str) -> JsonObject:
        return next(row for row in self.seed["accounts"] if row["role"] == role)

    def sign_in(self, role: str) -> Auth:
        account = self.account(role)
        session = login(self.client, account["username"], account["initial_password"])
        auth = headers(session["access_token"], self.workspace)
        profile = self.client.get(f"{API}/auth/me", headers=auth)
        assert_status(profile, 200)
        assert profile.json()["user_id"] == account["user_id"]
        return auth


def create_huaxing(client: TestClient, token: str, code: str) -> Huaxing:
    response = client.post(
        f"{API}/workspaces/sandbox/otc", headers=headers(token), json={"code": code},
    )
    assert_status(response, 201)
    return Huaxing(client, token, response.json())


@pytest.fixture(name="huaxing")
def huaxing_fixture(
    prepared_admin_client: PreparedAdminClient, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Huaxing]:
    # 本票只用已落仓原单和业务队列，资料识别在其他旅程验收。
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with prepared_admin_client() as (client, token):
        yield create_huaxing(client, token, "hx-red61")


def margin_work(case: Huaxing) -> None:
    app = case.client.app
    assert isinstance(app, FastAPI)
    queue = Queue(case.sessions)
    for _ in range(24):
        claim = queue.claim(kinds=("margin_recheck", "harness_event"))
        if claim is None:
            return
        execute(app, queue, claim)
    pytest.fail("本案毛利及提案即时队列未收敛")


def race_commits(
    factory: sessionmaker[Session], submit: Callable[[], Response],
) -> tuple[Response, Response]:
    held, release = Event(), Event()
    pids: list[int] = []

    def hold_before_commit(db: Session) -> None:
        if pids:
            return
        db.flush()
        pids.append(backend_pid(db))
        held.set()
        assert release.wait(10)

    # 暂停实际请求的提交并观测数据库锁等待，两个事务都从正式 HTTP 入口进入。
    with ThreadPoolExecutor(max_workers=2) as pool:
        event.listen(factory, "before_commit", hold_before_commit)
        try:
            first = pool.submit(submit)
            assert held.wait(10)
            second = pool.submit(submit)
            try:
                wait_for_blocked_session(factory, pids[0])
            finally:
                release.set()
            return first.result(timeout=10), second.result(timeout=10)
        finally:
            release.set()
            event.remove(factory, "before_commit", hold_before_commit)


def read(case: Huaxing, auth: Auth, path: str) -> JsonObject:
    response = case.client.get(path, headers=auth)
    assert_status(response, 200)
    return response.json()


def query(case: Huaxing, auth: Auth, **filters: Any) -> JsonObject:
    response = case.client.post(QUERY, headers=auth, json=filters)
    assert_status(response, 200)
    return response.json()


def order(case: Huaxing, auth: Auth, number: str) -> JsonObject:
    row = read(case, auth, f"{ORDERS}/{number}")
    assert row["order_no"] == number
    return row


def costs(
    row: JsonObject, *, cost: str | None, expedite: str, freight: str, discount: str,
    aligned: bool = True,
) -> JsonObject:
    return {
        "fact_version": row["fact_version"], "cost": cost, "expedite": expedite,
        "freight": freight, "discount": discount, "red_aligned": aligned,
        "evidence": f"华兴验收补录 {row['order_no']} 成本单与退货核对回执",
    }


def write_costs(case: Huaxing, auth: Auth, number: str, form: JsonObject) -> JsonObject:
    response = case.client.put(f"{ORDERS}/{number}/costs", headers=auth, json=form)
    assert_status(response, 200)
    row = response.json()
    assert row["order_no"] == number and row["fact_version"] != form["fact_version"]
    margin_work(case)
    return row


def money(row: JsonObject, field: str, expected: str) -> None:
    value = row[field]
    assert isinstance(value, str), f"{field} 须返回十进制文本"
    assert Decimal(value) == Decimal(expected)


def valid(row: JsonObject, revenue: str, margin: str, rate: str | None) -> None:
    assert row["status"] == "valid"
    money(row, "revenue", revenue)
    money(row, "margin", margin)
    if rate is None:
        assert row["margin_rate"] is None
    else:
        money(row, "margin_rate", rate)
    assert row["evidence"]
    assert all({"source", "record_id", "field"} <= point.keys() for point in row["evidence"])


def blocked_basis(row: JsonObject) -> None:
    assert row["status"] == "missing_basis" and row["reasons"]
    assert row["margin"] is row["margin_rate"] is row["proposal_id"] is None


def test_ac04_four_original_orders_refuse_missing_cost_and_unaligned_red(huaxing: Huaxing) -> None:
    case = huaxing
    director = case.sign_in(DIRECTOR)
    overview = read(case, case.admin, f"{API}/analysis/overview")
    assert {row["sales_order_no"] for row in overview["orders"]} == {
        NORMAL, EXPEDITE, MISSING, RED, "HX-SO-DELIVERY",
    }

    policy = read(case, director, POLICY)
    assert policy["basis"] == "contract" and policy["include_expedite"] is True
    assert policy["version"] > 0
    normal, urgent, missing, red = (
        order(case, director, number) for number in (NORMAL, EXPEDITE, MISSING, RED)
    )
    money(normal, "revenue", "1200000")
    money(urgent, "revenue", "300000")
    assert normal["status"] == urgent["status"] == "valid"
    assert normal["proposal_id"] is None
    assert missing["cost"] is None
    blocked_basis(missing)
    blocked_basis(red)
    assert set(missing["reasons"]) != set(red["reasons"])

    # 通过正式岗位授权取得销售单及其关联财务原单的补录权限。
    roles = case.client.get(ROLES, headers=case.admin)
    assert_status(roles, 200)
    sales_role = next(row for row in roles.json() if row["code"] == "sales-clerk")
    assert_status(case.client.put(f"{ROLES}/{sales_role['id']}", headers=case.admin, json={
        "code": sales_role["code"], "name": sales_role["name"],
        "data_scope": "ALL",
        "permissions": [*sales_role["permissions"], "margin:read", "margin:write"],
    }), 200)
    sales = case.sign_in(SALES)
    normal = write_costs(case, sales, NORMAL, costs(
        normal, cost="840000.00", expedite="12000.00", freight="7900.17", discount="12000.00",
    ))
    valid(normal, "1200000", "336000", "0.28")
    money(normal, "freight", "7900.17")
    red_form = costs(red, cost="126000.01", expedite="9000", freight="750", discount="9000",
                     aligned=False)
    still_red = write_costs(case, sales, RED, red_form)
    money(still_red, "cost", "126000.01")
    blocked_basis(still_red)
    repaired = write_costs(case, sales, RED, {
        **red_form, "fact_version": still_red["fact_version"], "red_aligned": True,
    })
    money(repaired, "revenue", "180000.01")
    money(repaired, "margin", "36000.00")
    assert repaired["status"] == "valid" and repaired["reasons"] == []


def test_ac04_calculates_from_authorized_amounts_before_paging_and_preserves_zero(
    huaxing: Huaxing,
) -> None:
    case = huaxing
    clerk = case.sign_in(CLERK)
    director = case.sign_in(DIRECTOR)
    urgent = order(case, clerk, EXPEDITE)
    policy = read(case, director, POLICY)
    updated = write_costs(case, clerk, EXPEDITE, costs(
        urgent, cost="240000.00", expedite="48000.00", freight="9135.27", discount="6000.00",
    ))
    valid(updated, "300000", "6000", "0.02")
    money(updated, "expedite", "48000")
    money(updated, "freight", "9135.27")
    money(updated, "discount", "6000")

    # 华兴合成收款原单 HX-PAY-AC03-2 的显式金额为 0。
    for basis, include, revenue, margin, rate in (
        ("contract", True, "300000", "6000", "0.02"),
        ("contract", False, "300000", "54000", "0.18"),
        ("invoice", True, "300000", "6000", "0.02"),
        ("received", True, "0", "-294000", None),
    ):
        result = query(case, clerk, order_no=EXPEDITE, basis=basis, include_expedite=include)
        assert (result["total"], result["valid_count"], result["missing_count"]) == (1, 1, 0)
        (row,) = result["items"]
        assert row["order_no"] == EXPEDITE
        assert row["basis"] == basis and row["include_expedite"] is include
        valid(row, revenue, margin, rate)
        money(result, "margin", margin)
        if rate is None:
            assert result["margin_rate"] is None
        else:
            money(result, "margin_rate", rate)
        assert result["breakdown"]
        assert all({"code", "label", "value"} <= item.keys() for item in result["breakdown"])
    assert read(case, director, POLICY) == policy

    pending = query(case, clerk, limit=1)
    assert (pending["total"], pending["valid_count"], pending["missing_count"]) == (2, 1, 1)
    money(pending, "margin", "6000")
    money(pending, "margin_rate", "0.02")
    missing = order(case, clerk, MISSING)
    blocked_basis(missing)
    zero = write_costs(case, clerk, MISSING, costs(
        missing, cost="0.00", expedite="0", freight="130.19", discount="5000.00",
    ))
    money(zero, "cost", "0")
    valid(zero, "200000", "195000", "0.975")
    orders = []
    for offset in (0, 1):
        result = query(case, clerk, limit=1, offset=offset)
        assert (result["total"], result["valid_count"], result["missing_count"]) == (2, 2, 0)
        assert (result["limit"], result["offset"]) == (1, offset)
        money(result, "margin", "201000")
        money(result, "margin_rate", "0.402")
        (row,) = result["items"]
        orders.append(row["order_no"])
    assert set(orders) == {EXPEDITE, MISSING}


def test_ac04_three_revenue_bases_use_different_landed_records(huaxing: Huaxing) -> None:
    case = huaxing
    clerk = case.sign_in(CLERK)
    day = case.seed["business_date"]
    land_sheet(case.client, case.admin, "invoices", [
        "invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount",
    ], [("HX-INV-RED61", "HX-HT-CASH-A", EXPEDITE, day, "75000.00")])
    land_sheet(case.client, case.admin, "payments", [
        "payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount",
    ], [("HX-PAY-RED61", "HX-INV-AC03-2", "HX-HT-CASH-A", day, "245000.00")])

    urgent = order(case, clerk, EXPEDITE)
    write_costs(case, clerk, EXPEDITE, costs(
        urgent, cost="240000", expedite="48000", freight="9135.27", discount="6000",
    ))
    for basis, revenue, margin, rate in (
        ("contract", "300000", "6000", "0.02"),
        ("invoice", "375000", "81000", "0.216"),
        ("received", "245000", "-49000", "-0.2"),
    ):
        result = query(case, clerk, order_no=EXPEDITE, basis=basis)
        (row,) = result["items"]
        assert row["basis"] == basis and row["order_no"] == EXPEDITE
        valid(row, revenue, margin, rate)
        money(result, "margin_rate", rate)


def test_ac04_east_months_have_evidence_for_the_golden_case_decline(huaxing: Huaxing) -> None:
    case = huaxing
    director = case.sign_in(DIRECTOR)
    business_day = date.fromisoformat(case.seed["business_date"])
    last = (business_day.replace(day=1) - timedelta(days=1)).replace(day=1)
    prior = (last - timedelta(days=1)).replace(day=1)
    rates: list[Decimal] = []
    for month in (last, prior):
        result = query(case, director, region="华东", period=month.isoformat())
        assert result["valid_count"] > 0 and result["evidence"]
        assert all({"source", "record_id", "field"} <= point.keys() for point in result["evidence"])
        rates.append(Decimal(result["margin_rate"]))
    assert rates[0] < rates[1]


def test_ac04_operation_and_original_scope_are_rechecked_after_role_removal(
    huaxing: Huaxing,
) -> None:
    case = huaxing
    director, clerk, sales = (case.sign_in(role) for role in (DIRECTOR, CLERK, SALES))
    initial = read(case, director, POLICY)
    command = {**initial, "basis": "invoice", "include_expedite": False}
    assert_status(case.client.put(POLICY, headers=clerk, json=command), 403)
    assert_status(case.client.put(POLICY, headers=case.admin, json=command), 403)
    assert_status(case.client.put(POLICY, headers=director, json=command), 200)
    saved = read(case, director, POLICY)
    assert saved["basis"] == "invoice" and saved["include_expedite"] is False
    assert saved["version"] > initial["version"]
    assert_status(case.client.put(POLICY, headers=director, json=command), 409)
    assert read(case, director, POLICY) == saved

    visible, forbidden = (order(case, director, number) for number in (EXPEDITE, NORMAL))
    assert order(case, clerk, EXPEDITE)["fact_version"] == visible["fact_version"]
    page = read(case, clerk, f"{ORDERS}?order_no={EXPEDITE}&limit=1")
    assert page["total"] == 1 and [item["order_no"] for item in page["items"]] == [EXPEDITE]
    assert_status(case.client.get(ORDERS, headers=sales), 403)
    assert_status(case.client.post(QUERY, json={"order_no": EXPEDITE}), 401)
    assert_status(case.client.get(f"{ORDERS}/{NORMAL}", headers=clerk), 404)
    response = case.client.post(QUERY, headers=clerk, json={"order_no": NORMAL})
    assert_status(response, 404)
    assert NORMAL not in response.text
    form = costs(forbidden, cost="1", expedite="0", freight="0", discount="0")
    assert_status(case.client.put(f"{ORDERS}/{NORMAL}/costs", headers=clerk, json=form), 404)
    assert order(case, director, NORMAL) == forbidden

    outside = create_workspace(case.client, case.token, "margin-outside", "隔离探针厂")["id"]
    cross = {**director, "X-Workspace-Id": str(outside)}
    assert_status(case.client.get(f"{ORDERS}/{EXPEDITE}", headers=cross), 403)
    assert_status(case.client.post(QUERY, headers=director,
                                   json={"order_no": EXPEDITE, "workspace_id": outside}), 422)
    form = costs(visible, cost="240000", expedite="48000", freight="9135.27", discount="6000")
    assert_status(case.client.put(f"{ORDERS}/{EXPEDITE}/costs", headers=director, json=form), 403)
    written = write_costs(case, clerk, EXPEDITE, form)
    user = case.account(CLERK)["user_id"]
    assert_status(case.client.put(f"{USERS}/{user}", headers=case.admin, json={"role_ids": []}), 200)
    target = f"{ORDERS}/{EXPEDITE}/costs"
    retry = {**form, "fact_version": written["fact_version"], "cost": "1"}
    assert_status(case.client.put(target, headers=clerk, json=retry), 401, 403)
    assert_status(case.client.put(target, headers=case.sign_in(CLERK), json=retry), 403)
    assert order(case, director, EXPEDITE)["fact_version"] == written["fact_version"]


def low_margin_card(case: Huaxing, director: Auth) -> JsonObject:
    urgent = order(case, director, EXPEDITE)
    if urgent["proposal_id"] is None:
        margin_work(case)
        urgent = order(case, director, EXPEDITE)
    identifier = urgent["proposal_id"]
    assert isinstance(identifier, int) and identifier > 0
    card = read(case, director, f"{HARNESS}/proposals/{identifier}")
    assert card["proposal_id"] == identifier
    assert card["object_id"] == EXPEDITE and card["workspace_id"] == case.workspace
    assert card["assignee_id"] == case.account(DIRECTOR)["user_id"]
    assert card["status"] == "pending" and set(card["actions"]) == {"approve", "reject"}
    return card


def decision_request(card: JsonObject) -> JsonObject:
    return {"version": card["version"], "fact_version": card["fact_version"], "action": "approve"}


def test_ac04_redline_keeps_one_stop_for_the_order_and_refuses_stale_decision(
    huaxing: Huaxing,
) -> None:
    case = huaxing
    director = case.sign_in(DIRECTOR)
    clerk = case.sign_in(CLERK)
    sales = case.sign_in(SALES)
    first = low_margin_card(case, director)
    identifier = first["proposal_id"]
    pending = read(case, director, f"{HARNESS}/inbox?kind=proposal&status=pending")
    stop_ids = [item["proposal_id"] for item in pending["items"] if item["object_id"] == EXPEDITE]
    assert stop_ids == [identifier]

    # 对照查询去掉加急费但不落策略，也不能撤回原卡。
    urgent = order(case, clerk, EXPEDITE)
    comparison = query(case, director, order_no=EXPEDITE, include_expedite=False)
    (without_expedite,) = comparison["items"]
    assert Decimal(without_expedite["margin"]) > Decimal(urgent["margin"])
    assert low_margin_card(case, director) == first
    neighbors = {number: order(case, director, number) for number in (NORMAL, MISSING, RED)}
    change = costs(urgent, cost="258000.24", expedite="60000", freight="9135.27", discount="5950")
    write_costs(case, clerk, EXPEDITE, change)
    assert_status(case.client.put(f"{ORDERS}/{EXPEDITE}/costs", headers=clerk, json=change), 409)
    latest = low_margin_card(case, director)
    assert latest["proposal_id"] == identifier
    assert latest["version"] > first["version"]
    assert latest["fact_version"] != first["fact_version"]
    pending = read(case, director, f"{HARNESS}/inbox?kind=proposal&status=pending")
    assert [item["proposal_id"] for item in pending["items"] if item["object_id"] == EXPEDITE] == [
        identifier,
    ]
    assert {number: order(case, director, number) for number in neighbors} == neighbors

    path = f"{HARNESS}/proposals/{identifier}/decisions"
    assert_status(case.client.post(path, headers=sales, json=decision_request(latest)), 403, 404)
    assert_status(case.client.post(path, headers=case.admin, json=decision_request(latest)), 403, 404)
    assert_status(case.client.post(path, headers=director, json=decision_request(first)), 409)
    accepted = case.client.post(path, headers=director, json=decision_request(latest))
    assert_status(accepted, 200)
    assert accepted.json()["status"] == "approved" and accepted.json()["event_id"]
    assert_status(case.client.post(path, headers=director, json=decision_request(latest)), 409)


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac04_pg_same_cost_version_writes_only_once(huaxing: Huaxing) -> None:
    case = huaxing
    factory = case.sessions
    if factory.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    director, clerk = case.sign_in(DIRECTOR), case.sign_in(CLERK)
    first = low_margin_card(case, director)
    urgent = order(case, clerk, EXPEDITE)
    form = costs(urgent, cost="249001.53", expedite="47000", freight="8900", discount="6000")
    target = f"{ORDERS}/{EXPEDITE}/costs"
    winner, loser = race_commits(factory, lambda: case.client.put(target, headers=clerk, json=form))
    assert_status(winner, 200)
    assert_status(loser, 409)
    margin_work(case)
    saved = order(case, clerk, EXPEDITE)
    assert saved["fact_version"] == winner.json()["fact_version"] != urgent["fact_version"]
    money(saved, "cost", "249001.53")
    money(saved, "margin", "-2001.53")
    latest = low_margin_card(case, director)
    assert latest["proposal_id"] == first["proposal_id"]
    assert latest["version"] == first["version"] + 1


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("revoke_role", [False, True], ids=["double-submit", "revoke-in-lock-wait"])
def test_ac04_pg_stop_submission_rechecks_authority_and_commits_once(
    huaxing: Huaxing, revoke_role: bool,
) -> None:
    case = huaxing
    if case.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    director = case.sign_in(DIRECTOR)
    card = low_margin_card(case, director)
    identifier = card["proposal_id"]
    path = f"{HARNESS}/proposals/{identifier}/decisions"
    payload = decision_request(card)
    if revoke_role:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with case.sessions.begin() as holder:
                row = holder.get(Proposal, identifier, with_for_update=True)
                assert row is not None and row.workspace_id == case.workspace
                pending = pool.submit(case.client.post, path, headers=director, json=payload)
                wait_for_blocked_session(case.sessions, backend_pid(holder))
                # 保留同一个有效 Web 会话，仅撤回岗位，单独验证等锁后的授权重查。
                holder.execute(delete(UserRole).where(UserRole.user_id == card["assignee_id"]))
            assert_status(pending.result(timeout=10), 403, 404)
    else:
        winner, loser = race_commits(
            case.sessions, lambda: case.client.post(path, headers=director, json=payload),
        )
        assert_status(winner, 200)
        assert_status(loser, 409)
    with case.sessions() as db:
        row = db.get_one(Proposal, identifier)
        assert row.status == ("pending" if revoke_role else "approved")
        assert db.scalar(select(func.count()).select_from(HistoryEntry).where(
            HistoryEntry.proposal_id == identifier, HistoryEntry.action == "approve",
        )) == (0 if revoke_role else 1)
        assert db.scalar(select(func.count()).select_from(Outbox).where(
            Outbox.workspace_id == case.workspace, Outbox.proposal_id == identifier,
            Outbox.event_type == "proposal.approved",
        )) == (0 if revoke_role else 1)
