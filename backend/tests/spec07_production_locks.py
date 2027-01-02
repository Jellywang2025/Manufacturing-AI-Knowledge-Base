"""独占的四服务验收库。仅显式运行，竞争双方分别经真实 HTTP 进入，观察者不改业务结果。"""

import asyncio
import json
import os
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import pytest
from httpx import Client, Response
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.modules.system.models import Workspace
from tests.spec07_production import Auth, Case, login, sign_in_admin
from tests.spec07_samples import PAIR, Samples, compete
from tests.test_mcp_enterprise_contract import PUBLICATION, READINESS, mcp_session, result_data
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_spec07_exploration_protected import DRAFTS
from tests.test_spec07_margin_protected import CLERK, DIRECTOR, EXPEDITE, HARNESS, ORDERS, costs
from tests.test_spec07_transfer_protected import EXPORTS, PREVIEWS
from tests.test_system_contract import (
    API,
    MCP_TOKENS,
    WORKSPACES,
    assert_status,
    headers,
    mcp_token_payload,
)


@dataclass(repr=False)
class Lab:
    client: Client
    admin: str
    db: sessionmaker[Session]
    folder: Path
    smoke: bool

    def seed(self) -> Case:
        code = f"lock07-{secrets.token_hex(6)}"
        result = self.client.post(f"{WORKSPACES}/sandbox/otc", headers=headers(self.admin), json={"code": code})
        assert_status(result, 201)
        data = result.json()
        with self.db() as db:
            assert db.scalar(select(Workspace.code).filter_by(id=data["workspace"]["id"])) == code
        return data

    def as_role(self, data: Case, role: str) -> Auth:
        row, = (account for account in data["accounts"] if account["role"] == role)
        token = login(self.client, row["username"], row["initial_password"])["access_token"]
        return headers(token, data["workspace"]["id"])

    def get(self, path: str, auth: Auth) -> Case:
        response = self.client.get(path, headers=auth)
        assert_status(response, 200)
        return response.json()


@pytest.fixture
def lab() -> Iterator[Lab]:
    mode = os.environ["MAKB_07_MODE"]
    assert mode in {"smoke", "sample"}
    base = os.environ["MAKB_07_URL"]
    endpoint = urlsplit(base)
    assert endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1" and endpoint.port
    url = make_url(os.environ["MAKB_07_OBSERVER"])
    assert url.host == "127.0.0.1" and url.drivername == "postgresql+psycopg" and url.port
    folder = Path(os.environ["MAKB_07_ARTIFACTS"])
    engine = create_engine(url)
    try:
        with Client(base_url=base, timeout=65, trust_env=False) as client:
            assert_status(client.get(f"{API}/health"), 200)
            with engine.connect() as conn:
                assert conn.scalar(text("SHOW server_version_num")).startswith("16")
            yield Lab(client, sign_in_admin(client), sessionmaker(engine), folder, mode == "smoke")
    finally:
        engine.dispose()


def one_effect(results: list[tuple[Response, float]], record: Case, success: int = 200) -> Case:
    record["http"] = [response.status_code for response, _ in results]
    assert sorted(record["http"]) == [success, 409]
    (winner, record["winner"]), = (item for item in results if item[0].status_code == success)
    (_, record["conflict"]), = (item for item in results if item[0].status_code == 409)
    return winner.json()


def test_margin_cost_and_stop(lab: Lab) -> None:
    seed = lab.seed()
    workspace = seed["workspace"]["id"]
    director, clerk = lab.as_role(seed, DIRECTOR), lab.as_role(seed, CLERK)
    path = f"{ORDERS}/{EXPEDITE}"
    before = lab.get(path, clerk)
    proposal = lab.get(path, director)["proposal_id"]
    card = f"{HARNESS}/proposals/{proposal}"
    version = lab.get(card, director)["version"]

    def hold(db: Session) -> None:
        assert db.scalar(text("""
            SELECT 1 FROM margin_cost WHERE workspace_id=:ws AND order_no=:no FOR UPDATE
        """), {"ws": workspace, "no": EXPEDITE}) == 1

    def submit() -> Response:
        return lab.client.put(f"{path}/costs", headers=clerk, json=form)

    pairs = Samples(lab.folder, "margin-cost", {
        "winner": PAIR, "conflict": PAIR, "visible": (1, 1.5, 2),
    }, smoke=lab.smoke)
    for index in range(pairs.count):
        amount = Decimal("249001.53") + index
        form = costs(before, cost=str(amount), expedite="47000", freight="8900", discount="6000")
        with pairs.trial(index) as sample:
            started = perf_counter()
            winner = one_effect(compete(lab.db, sample, hold, submit, submit), sample)
            current = lab.get(card, director)
            # 用提交前到可查的完整时间作上界，覆盖两次 HTTP 和中间的等锁时间。
            sample["visible"] = perf_counter() - started
            assert current["workspace_id"] == workspace and current["object_id"] == EXPEDITE
            assert current["status"] == "pending" and current["version"] == version + 1
            assert current["proposal_id"] == proposal
            version = current["version"]
            assert winner["fact_version"] != before["fact_version"]
            before = lab.get(path, clerk)
            assert before["fact_version"] == winner["fact_version"]
            assert Decimal(before["cost"]) == amount and Decimal(before["margin"]) == 247000 - amount
            sample.update(workspace=workspace, proposal=proposal, version=version)
    pairs.check()


def test_transfer_apply(lab: Lab) -> None:
    code = f"target07-{secrets.token_hex(6)}"
    created = lab.client.post(WORKSPACES, headers=headers(lab.admin), json={"code": code, "name": "隔离目标厂"})
    assert_status(created, 200, 201)
    workspace = created.json()["id"]
    auth = headers(lab.admin, workspace)

    def hold(db: Session) -> None:
        assert db.get_one(Workspace, workspace, with_for_update=True).code == code

    def submit() -> Response:
        return lab.client.post(f"{PREVIEWS}/{preview['id']}/apply", headers=auth, json={"version": preview["version"]})

    pairs = Samples(lab.folder, "transfer-apply", {"winner": PAIR, "conflict": PAIR}, smoke=lab.smoke)
    expected = set()
    for index in range(pairs.count):
        role = f"race-role-{index:03}"
        expected.add(role)
        config = {"schema_version": 1, "sections": {"roles": [{
            "code": role, "name": "质检查阅模板",
            "data_scope": "DEPT_ONLY", "permissions": ["knowledge:read"],
        }]}}
        response = lab.client.post(PREVIEWS, headers=auth, files={
            "file": ("factory.json", json.dumps(config).encode(), "application/json"),
        })
        assert_status(response, 201)
        preview = response.json()
        with pairs.trial(index) as sample:
            sample.update(workspace=workspace, preview=preview["id"])
            winner = one_effect(compete(lab.db, sample, hold, submit, submit), sample)
            assert winner["status"] == "applied"
    exported = lab.client.post(EXPORTS, headers=auth, json={"sections": ["roles"]})
    assert_status(exported, 201)
    roles = lab.get(f"{EXPORTS}/{exported.json()['id']}/download", auth)["sections"]["roles"]
    assert sorted(role["code"] for role in roles if role["code"].startswith("race-role-")) == sorted(expected)
    pairs.check()


def sample_orders(
    lab: Lab, seed: Case, count: int, prefix: str = "TEST", *, owner: str = "销售专员",
) -> list[str]:
    workspace = seed["workspace"]["id"]
    origin = lab.as_role(seed, owner)
    profile = lab.get(f"{API}/auth/me", origin)
    numbers = [f"SO-{prefix}-{i:04}" for i in range(count)]
    land_sheet(lab.client, headers(lab.admin, workspace), "sales_orders", [
        "sales_order_no", "contract_no", "opportunity_no", "customer_no", "product_code",
        "order_quantity", "order_amount", "promised_date", "owner_user_id", "department_id",
        "reference_letter_no", "reference_delivery_date", "reference_letter_effective", "consignee_name",
    ], [
        (number, "HX-HT001", "HX-CRM01", "HX-C01", "HX-P01", 35, 200,
         seed["business_date"], profile["user_id"], profile["dept_id"], None, None, None, None)
        for number in numbers
    ])
    return numbers


def test_web_mcp_same_draft(lab: Lab) -> None:
    seed = lab.seed()
    workspace = seed["workspace"]["id"]
    fde, actor = headers(lab.admin, workspace), lab.as_role(seed, "老板")
    user = next(a["user_id"] for a in seed["accounts"] if a["role"] == "老板")
    samples = Samples(lab.folder, "web-mcp", {
        "winner": PAIR, "replay": PAIR, "mcp_query": (2, 2.5, 3),
    }, smoke=lab.smoke)
    orders = sample_orders(lab, seed, samples.count)

    def hold(db: Session) -> None:
        # 两端在同一张草稿源表 INSERT 前等待。观测后释放，不串行化竞争双方。
        db.execute(text("LOCK TABLE exploration_stop IN SHARE MODE"))

    async def run(token: str) -> None:
        loop = asyncio.get_running_loop()
        async with mcp_session("http-sse", os.environ["MAKB_07_URL"], token) as assistant:
            async def create() -> Case:
                result = await assistant.call_tool("draft_stop", other)
                return result_data(result)

            def via_mcp() -> Case:
                return asyncio.run_coroutine_threadsafe(create(), loop).result(timeout=10)

            def via_web() -> Case:
                response = lab.client.post(DRAFTS, headers=actor, json=draft)
                assert_status(response, 201)
                return response.json()

            for index, number in enumerate(orders):
                with samples.trial(index) as sample:
                    form = {"question": f"起草 {number} 暂停发货 STOP 提案，请责任人核准。",
                            "business_date": seed["business_date"]}
                    started = perf_counter()
                    answer = await assistant.call_tool("explore_business", form)
                    sample["mcp_query"] = perf_counter() - started
                    draft = result_data(answer)["draft"]
                    assert draft["order_no"] == number and draft["action"] == "pause_shipment"
                    other = {**draft, "idempotency_key": f"mcp-sample-{index}"}
                    web, mcp = await asyncio.to_thread(compete, lab.db, sample, hold, via_web, via_mcp)
                    assert web[0] == mcp[0] and web[0]["status"] == "pending"
                    proposal = web[0]["proposal_id"]
                    with lab.db() as db:
                        row = db.execute(text("""
                            SELECT request_key, proposal_id, status FROM exploration_stop
                            WHERE workspace_id=:ws AND order_no=:no
                        """), {"ws": workspace, "no": number}).one()
                    assert row.proposal_id == proposal and row.status == "pending"
                    assert row.request_key in (draft["idempotency_key"], other["idempotency_key"])
                    won = row.request_key == other["idempotency_key"]
                    sample.update(workspace=workspace, proposal=proposal, channel="mcp" if won else "web",
                                  winner=mcp[1] if won else web[1], replay=web[1] if won else mcp[1])
                    card = lab.get(f"{HARNESS}/proposals/{proposal}", actor)
                    assert card["workspace_id"] == workspace and card["fact_version"] == draft["fact_version"]
                    assert card["assignee_id"] == user and card["status"] == "pending"

    gate = lab.get(READINESS, fde)
    assert gate["status"] in {"yellow", "green"}
    settings: Case = {"published": True}
    if gate["status"] == "yellow":
        settings.update(confirm_warnings=True, warning_revision=gate["warning_revision"])
    assert_status(lab.client.put(PUBLICATION, headers=fde, json=settings), 204)
    try:
        response = lab.client.post(MCP_TOKENS, headers=fde, json=mcp_token_payload(user))
        assert_status(response, 201)
        credential = response.json()
        try:
            asyncio.run(run(credential["plain_token"]))
        finally:
            assert_status(lab.client.post(f"{MCP_TOKENS}/{credential['id']}/revoke", headers=fde), 200, 204)
    finally:
        assert_status(lab.client.put(PUBLICATION, headers=fde, json={"published": False}), 204)
    samples.check()
