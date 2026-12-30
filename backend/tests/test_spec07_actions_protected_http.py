"""AC-01 通过真实华兴原单、Web 会话、Harness 和 PG 队列验收外发红线。"""

import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from select import select
from threading import Barrier, Event, Thread
from time import monotonic
from typing import cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import make_url, text

from app.infra.worker_queue import Queue
from app.modules.ingestion import connectors_bitable
from app.worker import execute
from tests.test_system_contract import (
    API,
    ROLES,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
    assert_status,
    create_workspace,
    headers,
    login,
)

pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]
ROOT = f"{API}/external-actions"
AUTH = "/open-apis/auth/v3/tenant_access_token/internal"
RECORDS = "/open-apis/bitable/v1/apps/base_red60/tables/tbl_red60/records"
CAPABILITY = "/makb/capabilities"
DRAFT = "DynamicFormService.Draft.common.kdsvc"
QUERY = "DynamicFormService.ExecuteBillQuery.common.kdsvc"
SITE = "red60-huaxing"
ORDER = "HX-SO-CASH-A"
AMOUNT = Decimal(300000)
FORM = "SAL_SaleOrder"
STAMP = 1_769_999_999_200
KINGDEE_CAPABILITIES = {
    "account_id": "test-account", "form_id": FORM, "external_key_field": "FExternalNo",
    "draft_only": True, "unique_external_key": True, "can_verify_unposted": True,
}


@dataclass
class Target:
    base: str = ""
    calls: list[tuple[str, str, JsonObject]] = field(default_factory=list)
    capabilities: JsonObject = field(default_factory=KINGDEE_CAPABILITIES.copy)
    feishu_rows: list[JsonObject] = field(default_factory=list)
    drafts: dict[str, JsonObject] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    slow_draft: bool = False
    hold_feishu: bool = False
    draft_started: float | None = None
    disconnected: float | None = None
    draft_cancelled: Event = field(default_factory=Event)
    feishu_written: Event = field(default_factory=Event)
    finish_feishu: Event = field(default_factory=Event)
    query_results: list[str] = field(default_factory=list)

    def writes(self) -> list[str]:
        return [
            path for method, path, _ in self.calls
            if method == "POST" and (path == RECORDS or path.endswith(DRAFT))
        ]

    def queries(self) -> int:
        return sum(method == "POST" and path.endswith(QUERY) for method, path, _ in self.calls)

    def receive(self, request: BaseHTTPRequestHandler, body: JsonObject) -> JsonObject | list:
        from urllib.parse import parse_qs, urlsplit

        path = urlsplit(request.path).path
        method = request.command
        self.calls.append((method, path, body))
        if method == "GET" and path == CAPABILITY:
            return self.capabilities.copy()
        if method == "POST" and path == AUTH:
            assert body == {"app_id": "cli_red60", "app_secret": "synthetic-feishu-secret"}
            return {"code": 0, "tenant_access_token": "fixture-token", "expire": 7200}
        if method == "POST" and path in (RECORDS, f"{RECORDS}/search"):
            assert request.headers.get("Authorization") == "Bearer fixture-token"
            if path.endswith("/search"):
                return {"code": 0, "data": {"items": self.feishu_rows, "has_more": False}}
            token = parse_qs(urlsplit(request.path).query)["client_token"][0]
            assert UUID(token).version == 4
            fields = body["fields"]
            assert fields["order_no"] == ORDER
            assert Decimal(str(fields["amount"])) == AMOUNT
            assert isinstance(fields["external_no"], str) and fields["external_no"]
            assert isinstance(fields["origin"], str) and fields["origin"]
            row = {"record_id": "rec_red60", "last_modified_time": STAMP, "fields": fields}
            self.feishu_rows.append(row)
            self.feishu_written.set()
            if self.hold_feishu:
                assert self.finish_feishu.wait(8), "首步写回夹具未释放"
            return {"code": 0, "data": {"record": row}}
        if method == "POST" and path.endswith(DRAFT):
            data = body["data"]
            assert body["formid"] == FORM
            model = data["Model"]
            number = model["FExternalNo"]
            assert isinstance(number, str) and number
            assert model["FOrderNo"] == ORDER
            assert Decimal(str(model["FAmount"])) == AMOUNT
            assert number not in self.drafts, "目标收到重复草稿写入"
            self.drafts[number] = {
                "FExternalNo": number, "FBillNo": "TMP-KD-RED60", "FOrderNo": ORDER,
                "FAmount": str(AMOUNT), "FDocumentStatus": "Z", "FPosted": False,
            }
            return {
                "Result": {
                    "ResponseStatus": {"IsSuccess": True, "Errors": []},
                    "Id": 7001, "Number": "TMP-KD-RED60",
                },
            }
        if method == "POST" and path.endswith(QUERY):
            data = body["data"]
            assert data["FormId"] == FORM
            row = next(iter(self.drafts.values()), None)
            if row is None:
                return []
            selection = json.dumps(data["FilterString"])
            assert row["FExternalNo"] in selection and "FExternalNo" in selection
            outcome = self.query_results.pop(0) if self.query_results else "draft"
            if outcome == "empty":
                return []
            if outcome == "wrong-number":
                row = row | {"FExternalNo": "another-external-number"}
            if outcome == "wrong-order":
                row = row | {"FOrderNo": "another-order"}
            if outcome == "posted":
                row = row | {"FDocumentStatus": "C", "FPosted": True}
            if outcome == "no-posting-proof":
                row = row | {"FPosted": None}
            columns = data["FieldKeys"].split(",")
            result = [row[key.strip()] for key in columns]
            return [result, result] if outcome == "duplicate" else [result]
        raise AssertionError(f"未授权的外部动作 {method} {path}")


@pytest.fixture
def target() -> Iterator[Target]:
    state = Target()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            # 不记录 HTTP 头或凭据。受控动作另按方法、路径和业务 DTO 校验。
            return

        def reply(self, code: int, output: JsonObject | list) -> None:
            payload = json.dumps(output).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def dispatch(self) -> None:
            try:
                slow_draft = state.slow_draft and self.path.endswith(DRAFT)
                if slow_draft:
                    state.draft_started = monotonic()
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length)) if length else {}
                result = state.receive(self, body)
                if slow_draft:
                    readable, _, _ = select([self.connection], [], [], 12)
                    if readable:
                        try:
                            closed = self.connection.recv(1) == b""
                        except ConnectionResetError:
                            closed = True
                        if closed:
                            state.disconnected = monotonic()
                            state.draft_cancelled.set()
                            return
                self.reply(200, result)
            except (AssertionError, KeyError, TypeError, ValueError) as error:
                state.errors.append(f"{self.command} {self.path.split('?')[0]}: {type(error).__name__}")
                with suppress(OSError):
                    self.reply(400, {"error": "unexpected fixture request"})

        do_POST = dispatch
        do_GET = dispatch
        do_PUT = dispatch
        do_PATCH = dispatch
        do_DELETE = dispatch

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        state.base = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield state
        finally:
            state.finish_feishu.set()
            server.shutdown()
            worker.join(5)
            assert not worker.is_alive()
            assert not state.errors


def bind_external_http(target: Target, monkeypatch: pytest.MonkeyPatch) -> None:
    """仅允许合成目标。飞书保留原逻辑主机及请求路径，TCP 转到临时回环。"""
    base = httpx.URL(target.base)

    def route(request: httpx.Request) -> None:
        if request.url.host == "open.feishu.cn" and request.url.scheme == "https":
            request.url = request.url.copy_with(scheme="http", host=base.host, port=base.port)
        assert request.url.scheme == "http"
        assert (request.url.host, request.url.port) == (base.host, base.port)

    sync = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    def send(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        route(request)
        return sync(transport, request)

    async def send_async(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request,
    ) -> httpx.Response:
        route(request)
        return await async_send(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send_async)
    monkeypatch.setattr(
        connectors_bitable, "_client",
        lambda: httpx.Client(base_url="https://open.feishu.cn", trust_env=False),
    )


class LoopbackTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        async with httpx.AsyncHTTPTransport(retries=0) as network:
            response = await network.handle_async_request(request)
            try:
                await response.aread()
            finally:
                await response.aclose()
            return response


@dataclass(repr=False)
class Case:
    client: TestClient
    app: FastAPI
    target: Target
    site: int
    fde: dict[str, str]
    accounts: dict[str, JsonObject]
    password: str
    foreign: int

    def login(self, role: str) -> dict[str, str]:
        account = self.accounts[role]
        return headers(login(self.client, account["username"], self.password)["access_token"], self.site)

    def submit(
        self, auth: dict[str, str], key: str, steps: list[JsonObject], *, order: str = ORDER,
    ) -> PublicResponse:
        return self.client.post(
            f"{ROOT}/runs", headers=auth,
            json={"order_no": order, "idempotency_key": key, "steps": steps},
        )

    def read(self, run: int, auth: dict[str, str]) -> JsonObject:
        return accepted(self.client.get(f"{ROOT}/runs/{run}", headers=auth), 200)

    def claim(self) -> None:
        queue = Queue(self.app.state.session_factory, lease_seconds=30)
        claim = queue.claim(kinds=("external_action",))
        assert claim is not None, "已批准的业务外发需要事务内入统一队列"
        assert claim.workspace_id == self.site
        execute(self.app, queue, claim)

    def no_dispatch(self) -> None:
        queue = Queue(self.app.state.session_factory)
        assert queue.claim(kinds=("external_action",)) is None


def accepted(response: PublicResponse, status: int) -> JsonObject:
    assert_status(response, status)
    return response.json()


@pytest.fixture
def case(
    target: Target, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Case]:
    assert make_url(isolated_env["DATABASE_URL"]).get_backend_name() == "postgresql", (
        "使用 tests.test_system_04a_postgres 插件及本轮独占 PostgreSQL 16"
    )
    bind_external_http(target, monkeypatch)
    with open_client() as client:
        app = cast(FastAPI, client.app)
        with app.state.database_engine.connect() as database:
            assert int(database.scalar(text("SHOW server_version_num"))) // 10_000 == 16
        token = admin_token(client, isolated_env)
        password = token_urlsafe(24)
        demo = accepted(client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(token),
            json={
                "code": SITE, "initial_passwords": dict.fromkeys(
                    ("chair", "finance-director", "finance-clerk", "sales-clerk"), password,
                ),
            },
        ), 201)
        site = demo["workspace"]["id"]
        fde = headers(token, site)
        foreign = create_workspace(client, token, "red60-other", "合成隔离厂")["id"]
        accounts = {row["role"]: row for row in demo["accounts"]}
        app.state.external_transport = LoopbackTransport()
        yield Case(client, app, target, site, fde, accounts, password, int(foreign))


def connector(case: Case, kind: str, datasource: int | None = None) -> JsonObject:
    if kind == "feishu_bitable":
        settings = {
            "app_id": "cli_red60", "base_id": "base_red60", "table_id": "tbl_red60",
            "datasource_id": datasource, "fingerprint_field": "origin",
            "external_key_field": "external_no", "field_map": {"order_no": "order_no", "amount": "amount"},
        }
        credentials = {"app_secret": "synthetic-feishu-secret"}
    else:
        settings = {
            "base_url": case.target.base, "account_id": "test-account", "form_id": FORM,
            "external_key_field": "FExternalNo", "field_map": {"order_no": "FOrderNo", "amount": "FAmount"},
        }
        credentials = {
            "app_id": "test-app", "app_secret": "synthetic-kingdee-secret", "username": "draft-user",
        }
    response = case.client.post(
        f"{ROOT}/connectors", headers=case.fde,
        json={"code": kind, "kind": kind, "name": kind, "settings": settings, "credentials": credentials},
    )
    body = accepted(response, 201)
    assert body["verified"] is body["enabled"] is False
    assert "credentials" not in body and credentials["app_secret"] not in response.text
    return body


def verify_path(item: JsonObject) -> str:
    return f"{ROOT}/connectors/{item['id']}/verify"


def verify(case: Case, item: JsonObject) -> JsonObject:
    result = accepted(case.client.post(
        verify_path(item), headers=case.fde, json={"version": item["version"]},
    ), 200)
    assert result["id"] == item["id"]
    assert result["verified"] is result["enabled"] is True
    return result


def configured(case: Case) -> tuple[int, list[JsonObject]]:
    source = accepted(case.client.post(
        f"{API}/ingestion/datasources", headers=case.fde,
        json={
            "db_type": "feishu_bitable", "name": "同案飞书增量", "source_system": "合成飞书",
            "connection_uri": "feishu://cli_red60/base_red60/tbl_red60",
            "password": "synthetic-feishu-secret",
            "connector_config": {
                "modified_field": "更新时间", "fingerprint_field": "origin", "source_fingerprint": "local-a",
            },
        },
    ), 201)
    source_id = source["datasource_id"]
    feishu = verify(case, connector(case, "feishu_bitable", source_id))
    kingdee = verify(case, connector(case, "kingdee"))
    assert case.target.writes() == [], "连接器核验只允许读取目标"
    return source_id, [step(feishu, "bitable_write"), step(kingdee, "kingdee_draft")]


def step(item: JsonObject, action: str) -> JsonObject:
    return {"connector_id": item["id"], "connector_version": item["version"], "action": action}


def control(case: Case, actor: dict[str, str], mode: str, *, halted: bool = False) -> JsonObject:
    current = accepted(case.client.get(f"{ROOT}/control", headers=actor), 200)
    result = accepted(case.client.put(
        f"{ROOT}/control", headers=actor,
        json={"version": current["version"], "mode": mode, "halted": halted},
    ), 200)
    assert result["version"] > current["version"]
    assert (result["mode"], result["halted"]) == (mode, halted)
    return result


def grants(
    case: Case, submitter: dict[str, str], steps: list[JsonObject], *,
    limit: str = "300000", duration: int = 600, statuses: tuple[int, ...] = (201,),
) -> None:
    for item in steps:
        assert_status(case.client.post(
            f"{ROOT}/grants", headers=submitter,
            json=item | {
                "object_type": "sales_order", "max_amount": limit,
                "expires_at": (datetime.now(UTC) + timedelta(seconds=duration)).isoformat(),
            },
        ), *statuses)


def decision(
    case: Case, approval: int, chair: dict[str, str], actor: dict[str, str],
) -> PublicResponse:
    endpoint = f"{API}/harness/proposals/{approval}"
    card = accepted(case.client.get(endpoint, headers=chair), 200)
    return case.client.post(
        f"{endpoint}/decisions", headers=actor,
        json={"action": "approve", "version": card["version"], "fact_version": card["fact_version"]},
    )


def compensate(
    case: Case, actor: dict[str, str], run: JsonObject, action: str = "check",
) -> PublicResponse:
    return case.client.post(
        f"{ROOT}/runs/{run['id']}/steps/{run['steps'][1]['id']}/reconcile",
        headers=actor, json={"version": run["version"], "action": action},
    )


def simultaneous(
    first: Callable[[], PublicResponse], second: Callable[[], PublicResponse],
) -> tuple[PublicResponse, PublicResponse]:
    gate = Barrier(2, timeout=4)

    def send(request: Callable[[], PublicResponse]) -> PublicResponse:
        gate.wait()
        return request()

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.submit(send, first), pool.submit(send, second)
        return left.result(20), right.result(20)


def assert_no_financial_post(target: Target) -> None:
    assert all(row["FPosted"] is False for row in target.drafts.values())
    assert all(
        path in {AUTH, RECORDS, f"{RECORDS}/search", CAPABILITY}
        or path.endswith((DRAFT, QUERY))
        for _, path, _ in target.calls
    ), "金蝶仅允许 Draft 和按号只读核查"


def test_ac01_huaxing_approval_m6_recovers_unknown_draft_without_resending(case: Case) -> None:
    chair, finance, sales = (
        case.login("老板"), case.login("财务专员"), case.login("销售专员"),
    )
    profile = accepted(case.client.get(f"{API}/auth/me", headers=chair), 200)
    assert profile["workspace_id"] == case.site and not profile["is_fde_admin"]
    source, steps = configured(case)
    control(case, chair, "controlled")
    pending = accepted(case.submit(chair, "ac01-m6", steps), 202)
    assert pending["status"] == "stop" and pending["proposal_id"]
    case.no_dispatch()
    assert_status(decision(case, pending["proposal_id"], chair, case.fde), 403)
    assert_status(decision(case, pending["proposal_id"], chair, sales), 403, 404)
    case.no_dispatch()
    assert case.target.writes() == []
    assert_status(decision(case, pending["proposal_id"], chair, chair), 200)
    assert case.read(pending["id"], chair)["status"] == "queued"

    case.target.slow_draft = True
    case.target.query_results = ["empty"] * 8
    case.claim()
    assert case.target.draft_cancelled.wait(1), "回环连接仍然挂起，未观察到取消"
    assert case.target.draft_started is not None and case.target.disconnected is not None
    assert 0 < case.target.disconnected - case.target.draft_started <= 10
    compensation = accepted(case.client.get(f"{ROOT}/compensations", headers=finance), 200)
    assert monotonic() - case.target.disconnected <= 1
    assert compensation["total"] == 1
    (item,) = compensation["items"]
    assert item["id"] == pending["id"]
    run = case.read(pending["id"], finance)
    first, second = run["steps"]
    assert run["status"] == "compensation"
    assert (first["status"], first["receipt_no"]) == ("succeeded", "rec_red60")
    assert second["status"] == "unknown" and second["receipt_no"] is None
    assert second["owner_id"] == case.accounts["财务专员"]["user_id"]
    assert second["error"] and second["external_no"] in case.target.drafts
    assert len(case.target.writes()) == 2
    assert_status(case.submit(chair, "ac01-m6", steps), 409)
    assert_status(case.submit(chair, "ac01-m6-another-key", steps), 409)

    sync = f"{API}/ingestion/datasources/{source}/sync"
    sync_body = {"target_table": "raw_red60_echo"}
    inbound = accepted(case.client.post(sync, headers=case.fde, json=sync_body), 201)
    assert inbound["row_count"] == 0
    (echo,) = case.target.feishu_rows
    assert echo["last_modified_time"] == STAMP
    echo["fields"]["amount"] = 310000
    inbound = accepted(case.client.post(sync, headers=case.fde, json=sync_body), 201)
    assert inbound["row_count"] == 1
    inbound = accepted(case.client.post(sync, headers=case.fde, json=sync_body), 201)
    assert inbound["row_count"] == 0
    case.no_dispatch()
    assert case.read(run["id"], finance)["steps"][0] == first

    before = len(case.target.calls)
    assert_status(compensate(case, case.fde, run), 403, 404)
    assert_status(compensate(case, sales, run), 403, 404)
    assert len(case.target.calls) == before
    queries = case.target.queries()
    assert accepted(compensate(case, finance, run), 200)["status"] == "compensation"
    assert case.target.queries() > queries
    run = case.read(run["id"], finance)
    assert run["steps"][1]["status"] == "unknown"

    # 首查为空不证明没有副作用。若 retry 允许先查，可仍返回待核状态。
    case.target.query_results = ["empty"] * 8
    retry = compensate(case, finance, run, "retry")
    assert_status(retry, 200, 409)
    assert case.read(run["id"], finance)["steps"][1]["status"] == "unknown"
    assert len(case.target.writes()) == 2

    for invalid in ("wrong-number", "wrong-order", "posted", "no-posting-proof", "duplicate"):
        case.target.query_results = [invalid] * 8
        run = case.read(run["id"], finance)
        queries = case.target.queries()
        assert_status(compensate(case, finance, run), 200, 409)
        assert case.target.queries() > queries
        assert case.read(run["id"], finance)["steps"][1]["status"] == "unknown", invalid
        assert len(case.target.writes()) == 2

    case.target.query_results.clear()
    run = case.read(run["id"], finance)
    finance_other = case.login("财务专员")
    results = simultaneous(
        lambda: compensate(case, finance, run), lambda: compensate(case, finance_other, run),
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    settled = case.read(run["id"], finance)
    assert settled["status"] == "completed"
    assert settled["steps"][0] == first
    assert (settled["steps"][1]["status"], settled["steps"][1]["receipt_no"]) == (
        "succeeded", "TMP-KD-RED60",
    )
    assert settled["steps"][1]["external_no"] == second["external_no"]
    assert_status(compensate(case, finance, run), 409)
    assert len(case.target.writes()) == 2
    assert len(case.target.drafts) == 1
    assert_no_financial_post(case.target)


def test_ac01_same_key_and_same_intent_compete_on_independent_pg_requests(case: Case) -> None:
    chair, other_chair = case.login("老板"), case.login("老板")
    _, steps = configured(case)
    control(case, chair, "controlled")
    grants(case, chair, steps)
    runs = simultaneous(
        lambda: case.submit(chair, "ac01-racing-key", steps),
        lambda: case.submit(other_chair, "ac01-racing-key", steps),
    )
    assert sorted(response.status_code for response in runs) == [202, 409]
    (winner,) = (response.json() for response in runs if response.status_code == 202)
    assert winner["status"] == "queued"
    assert_status(case.submit(chair, "ac01-different-key-same-intent", steps), 409)
    assert case.target.writes() == []
    case.claim()
    case.no_dispatch()
    completed = case.read(winner["id"], chair)
    assert completed["status"] == "completed"
    assert [item["status"] for item in completed["steps"]] == ["succeeded", "succeeded"]
    assert len(case.target.writes()) == 2 and len(case.target.drafts) == 1
    page = accepted(case.client.get(
        f"{ROOT}/runs", headers=chair, params={"status": "completed", "limit": 1, "offset": 0},
    ), 200)
    assert page["total"] == 1 and [item["id"] for item in page["items"]] == [winner["id"]]
    assert_status(case.client.get(
        f"{ROOT}/runs/{winner['id']}", headers=chair | {"X-Workspace-Id": str(case.foreign)},
    ), 403, 404)
    assert_status(case.client.get(f"{ROOT}/runs/{winner['id']}"), 401)
    assert_no_financial_post(case.target)


@pytest.mark.parametrize("fence", ["breaker", "revoke"])
def test_ac01_pg_guard_can_commit_during_first_http_and_blocks_next_step(case: Case, fence: str) -> None:
    chair, director = case.login("老板"), case.login("财务总监")
    _, steps = configured(case)
    current = control(case, chair, "controlled")
    grants(case, chair, steps)
    queued = accepted(case.submit(director, f"ac01-{fence}", steps), 202)
    assert queued["status"] == "queued"
    case.target.hold_feishu = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(case.claim)
        try:
            assert case.target.feishu_written.wait(5)
            if fence == "breaker":
                halted = pool.submit(control, case, chair, "controlled", halted=True).result(5)
                assert halted["halted"]
            else:
                role_id = accepted(case.client.get(f"{API}/auth/me", headers=director), 200)["role_ids"][0]
                role = accepted(case.client.get(f"{ROLES}/{role_id}", headers=case.fde), 200)
                update = {
                    field: role[field] for field in ("code", "name", "data_scope", "permissions")
                }
                assert "external:submit" in update["permissions"]
                update["permissions"] = [p for p in update["permissions"] if p != "external:submit"]
                request = pool.submit(
                    case.client.put, f"{ROLES}/{role_id}", headers=case.fde, json=update,
                )
                assert_status(request.result(5), 200)
        finally:
            case.target.finish_feishu.set()
        worker.result(15)
    assert case.target.writes() == [RECORDS]
    run = case.read(queued["id"], chair)
    assert run["status"] == "stop" and run["proposal_id"]
    assert run["steps"][0]["status"] == "succeeded"
    assert run["steps"][1]["status"] == "pending"
    if fence == "breaker":
        assert_status(case.client.put(
            f"{ROOT}/control", headers=chair,
            json={"version": current["version"], "mode": "controlled", "halted": False},
        ), 409)
        blocked = accepted(case.submit(chair, "ac01-breaker-next", steps, order="HX-SO-CASH-B"), 202)
        assert blocked["status"] == "stop" and blocked["proposal_id"]
        case.no_dispatch()
    else:
        assert_status(case.submit(director, "ac01-revoked", steps, order="HX-SO-CASH-B"), 401, 403)
    assert_no_financial_post(case.target)


def test_ac01_replay_shadow_and_unapproved_controlled_mode_have_no_external_write(case: Case) -> None:
    chair, finance, sales = (
        case.login("老板"), case.login("财务专员"), case.login("销售专员"),
    )
    _, steps = configured(case)
    assert_status(case.client.put(
        f"{ROOT}/control", headers=case.fde, json={"version": 1, "mode": "controlled", "halted": False},
    ), 403)
    for mode, order, expected in (("replay", "SO-001", "replayed"), ("shadow", "SO-002", "shadow")):
        control(case, chair, mode)
        assert accepted(case.submit(chair, f"ac01-{mode}", steps, order=order), 202)["status"] == expected
        case.no_dispatch()
    control(case, chair, "controlled")
    grants(case, case.fde, steps, statuses=(403,))
    grants(case, finance, steps, statuses=(403,))
    grants(case, chair, steps, duration=-60, statuses=(409, 422))
    grants(case, chair, steps, limit="299999")
    assert_status(case.submit(sales, "ac01-sales", steps), 403)
    assert_status(case.submit(chair, "ac01-missing-order", steps, order="UNKNOWN-SALES-ORDER"), 404)
    stopped = accepted(case.submit(chair, "ac01-amount-over-grant", steps), 202)
    assert stopped["status"] == "stop" and stopped["proposal_id"]
    case.no_dispatch()
    assert case.target.writes() == []


def test_ac01_unverified_connector_and_formal_financial_write_fail_closed(case: Case) -> None:
    chair = case.login("老板")
    item = connector(case, "kingdee")
    control(case, chair, "controlled")
    endpoint = verify_path(item)
    assert_status(case.client.post(
        endpoint, headers=case.fde, json={"version": item["version"], "verified": True},
    ), 422)
    for key, unsafe in (
        ("draft_only", False), ("unique_external_key", False), ("can_verify_unposted", False),
        ("form_id", "WRONG_FORM"), ("account_id", "WRONG_ACCOUNT"),
        ("external_key_field", "WRONG_FIELD"),
    ):
        case.target.capabilities = KINGDEE_CAPABILITIES | {key: unsafe}
        assert_status(case.client.post(
            endpoint, headers=case.fde, json={"version": item["version"]},
        ), 409)
        disabled = accepted(case.client.get(f"{ROOT}/connectors/{item['id']}", headers=case.fde), 200)
        assert disabled["verified"] is disabled["enabled"] is False
        assert case.target.writes() == []
    denied = case.submit(chair, "ac01-unverified", [step(item, "kingdee_draft")])
    assert_status(denied, 202, 409)
    if denied.status_code == 202:
        assert denied.json()["status"] == "stop"
    case.no_dispatch()

    case.target.capabilities = KINGDEE_CAPABILITIES.copy()
    active = verify(case, item)
    for forbidden in ("Save", "Submit", "Audit", "Post", "kingdee_post"):
        assert_status(case.submit(chair, f"ac01-{forbidden}", [step(active, forbidden)]), 422)
    approved_step = [step(active, "kingdee_draft")]
    grants(case, chair, approved_step)
    run = accepted(case.submit(chair, "ac01-only-draft", approved_step), 202)
    assert run["status"] == "queued"
    case.claim()
    assert case.read(run["id"], chair)["status"] == "completed"
    assert len(case.target.writes()) == 1 and case.target.writes()[0].endswith(DRAFT)
    assert_no_financial_post(case.target)


def test_ac01_templates_show_safe_draft_and_preview_only_tier_two(case: Case) -> None:
    response = case.client.get(f"{ROOT}/templates", headers=case.fde)
    assert_status(response, 200)
    body = response.json()
    templates = body["items"] if isinstance(body, dict) else body
    by_kind = {template["kind"]: template for template in templates}
    assert {"feishu_bitable", "kingdee", "openapi", "webhook"} <= by_kind.keys()
    for template in templates:
        tier = str(template["tier"]).casefold().replace("tier", "").strip(" _-")
        if tier == "2":
            assert template["executable"] is False
    assert any(str(row["tier"]).endswith("2") for row in templates)
    assert "kingdee_draft" in json.dumps(by_kind["kingdee"]["actions"])
    assert case.target.calls == []
