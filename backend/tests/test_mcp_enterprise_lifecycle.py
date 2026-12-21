"""发布条件实时变化时，已连接的客户端也必须服从当前门禁。"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing, suppress
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from sqlite3 import connect
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import urljoin

import anyio
import httpx
import pytest
from anyio.streams.memory import MemoryObjectSendStream
from fastapi import FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials
from httpx_sse import aconnect_sse
from mcp import types
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.infra.worker_queue import Task
from app.modules.analytics import playbook_service
from app.modules.ingestion.models import IngestionBatch
from app.modules.mcp_server.transport import (
    EnterpriseRequest,
    run_protocol,
)
from app.modules.system.models import AuditLog
from tests import test_mcp_enterprise_contract as contract
from tests.raw_warehouse_support import raw_at
from tests.test_mcp_enterprise_contract import (
    ORDERS,
    PUBLICATION,
    Case,
    assert_tool_denied,
    confirm_ruling,
    issue,
    land_warehouse,
    mcp_session,
    publish,
    read_list,
    readiness,
    register_gap,
    result_data,
    serve_http,
)
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_system_contract import AUDIT_LOGS, MCP_TOKENS, assert_status, headers

case = contract.case
local_model = contract.local_model


@pytest.mark.case_account_logins("ALL")
def test_batch_releases_warehouse_before_publication_can_see_completion(
    case: Case, isolated_env: dict[str, str],
) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    old_revision = contract.warning_revision(readiness(case))
    applied = contract.publication_audit_ids(case)
    app = case.client.app
    assert isinstance(app, FastAPI)
    factory = app.state.session_factory
    release_observations: list[bool] = []
    marker = "AC05-发布前刚落仓的出库单"

    def observe_completed_batch(db: Session) -> None:
        batch = next((
            row for row in db.identity_map.values()
            if isinstance(row, IngestionBatch)
            and row.workspace_id == case.workspace
            and row.target_table == "raw_mcp_shipments"
            and row.status == "completed"
        ), None)
        if batch is None:
            return
        # 独立连接仅在元数据提交后才能共同见到原始数据和回执。
        with raw_at(isolated_env, case.workspace) as raw:
            release_observations.append(
                list(raw.rows(batch.target_table, ("raw_doc_no",), (batch.id,))) == [(marker,)]
            )

    event.listen(factory, "after_commit", observe_completed_batch)
    try:
        batch_id = land_sheet(
            case.client,
            case.admin,
            "mcp_shipments",
            [
                "shipment_no", "sales_order_no", "shipped_quantity", "shipped_date",
                "customer_signed_at", "signed_quantity",
            ],
            [(marker, f"{contract.ORD}1", 3, case.day(-2), None, None)],
        )
    finally:
        event.remove(factory, "after_commit", observe_completed_batch)

    refused = case.client.put(PUBLICATION, headers=case.admin, json={
        "published": True, "confirm_warnings": True, "warning_revision": old_revision,
    })
    assert_status(refused, 409)
    assert "重新查看" in refused.json()["detail"]
    current = readiness(case)
    assert not current["published"]
    assert contract.warning_revision(current) != old_revision
    assert marker in contract.serialized(current["warnings"])
    assert contract.publication_audit_ids(case) == applied
    assert_status(publish(case, confirm=True), 204)
    assert readiness(case)["published"]
    assert len(contract.publication_audit_ids(case) - applied) == 1
    completion = [
        row for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["action"] == "ingestion.batch.completed" and row["resource_id"] == batch_id
    ]
    assert len(completion) == 1
    assert release_observations == [True], "正式批次与原始行未能同时可见"


def test_protocol_closes_transport_writer_after_input_eof() -> None:
    async def close_session() -> None:
        client_writer, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
        writer, client_reader = anyio.create_memory_object_stream[SessionMessage](0)
        async with writer, client_reader:
            await client_writer.aclose()
            await run_protocol(reader, writer)
            with pytest.raises(anyio.EndOfStream):
                client_reader.receive_nowait()

    asyncio.run(close_session())


@asynccontextmanager
async def protocol_stream(token: str):
    """Publishes requests and observes only MCP transport input, output and EOF."""
    from app.main import create_app

    app = create_app()
    action = EnterpriseRequest(
        Request({"type": "http", "app": app, "headers": [], "query_string": b""}),
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
    )
    send, reader = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    writer, receive = anyio.create_memory_object_stream[SessionMessage](0)
    try:
        with anyio.fail_after(15):
            async with send, receive, anyio.create_task_group() as tasks:
                tasks.start_soon(run_protocol, reader, writer, action)
                await protocol_send(
                    send,
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "会话退出回归", "version": "1"},
                        },
                    },
                )
                initialized = (await receive.receive()).message.root
                assert isinstance(initialized, types.JSONRPCResponse) and initialized.id == 0
                await protocol_send(send, {"jsonrpc": "2.0", "method": "notifications/initialized"})
                yield send, receive, writer, app
                await send.aclose()
    finally:
        app.state.model_gateway.close_observations()
        app.state.database_engine.dispose()


async def protocol_send(
    send: MemoryObjectSendStream[SessionMessage | Exception], message: dict
) -> None:
    await send.send(SessionMessage(types.JSONRPCMessage.model_validate(message)))


async def query_orders(send: MemoryObjectSendStream[SessionMessage | Exception], key: int) -> None:
    await protocol_send(
        send,
        {
            "jsonrpc": "2.0",
            "id": key,
            "method": "tools/call",
            "params": {"name": ORDERS, "arguments": {}},
        },
    )


async def observe_waiting_output(writer: MemoryObjectSendStream[SessionMessage]) -> None:
    while not writer.statistics().tasks_waiting_send:
        await anyio.sleep(0.01)


def order_result(message: object, key: int) -> types.CallToolResult:
    assert isinstance(message, types.JSONRPCResponse) and message.id == key
    return types.CallToolResult.model_validate(message.result)


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_input_eof_drains_the_last_accepted_business_response(case: Case) -> None:
    contract.ready_green(case)
    _, token = issue(case, "ALL")

    async def close_input() -> None:
        async with protocol_stream(token) as (send, receive, writer, _):
            await query_orders(send, 1)
            await observe_waiting_output(writer)
            await send.aclose()
            last = (await receive.receive()).message.root
            assert result_data(order_result(last, 1))["rows"]
            with pytest.raises(anyio.EndOfStream):
                await receive.receive()

    asyncio.run(close_input())


@pytest.mark.parametrize("change", ["revoke", "unpublish"])
@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_queued_business_response_rechecks_authority_at_handoff(case: Case, change: str) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")

    def recorded_calls() -> list[dict]:
        path = f"{AUDIT_LOGS}?category=enterprise_mcp_calls"
        return [
            row
            for row in read_list(case.client, case.admin, path)
            if row["mcp_token_id"] == token_id
        ]

    async def probe() -> None:
        async with protocol_stream(token) as (send, receive, writer, app):
            await query_orders(send, 1)
            await observe_waiting_output(writer)
            await query_orders(send, 2)
            # The next input is received only once the preceding request reaches the SDK.
            await protocol_send(send, {"jsonrpc": "2.0", "id": 3, "method": "ping"})
            before = await asyncio.to_thread(recorded_calls)
            assert [row["action"] for row in before] == ["mcp.call.query_orders.allowed"]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://loopback",
            ) as client:
                if change == "revoke":
                    response = await client.post(
                        f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin
                    )
                else:
                    response = await client.put(
                        PUBLICATION, headers=case.admin, json={"published": False}
                    )
            assert_status(response, 204)
            first = (await receive.receive()).message.root
            assert result_data(order_result(first, 1))["rows"]
            answers = [(await receive.receive()).message.root for _ in range(2)]
            second = next(answer for answer in answers if getattr(answer, "id", None) == 2)
            refused = order_result(second, 2)
            assert refused.isError and refused.structuredContent is None

    asyncio.run(probe())
    calls = recorded_calls()
    assert [row["action"] for row in calls] == [
        "mcp.call.query_orders.denied",
        "mcp.call.query_orders.allowed",
    ]
    assert all(
        row["user_id"] == case.users["ALL"].id and row["resource_id"] is None for row in calls
    )


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_failed_delivery_audit_withholds_response_and_records_denial(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")
    allowed = "mcp.call.query_orders.allowed"
    failed = False
    commit = Session.commit

    def fail_once(db: Session) -> None:
        nonlocal failed
        if not failed and any(
            isinstance(row, AuditLog) and row.action == allowed for row in db.new
        ):
            failed = True
            raise RuntimeError("模拟审计事务在提交前失败")
        commit(db)

    monkeypatch.setattr(Session, "commit", fail_once)

    async def probe(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            refused = await session.call_tool(ORDERS, {})
            if not refused.isError or refused.structuredContent is not None:
                pytest.fail("审计未提交的调用不应交付业务响应")
            assert result_data(await session.call_tool(ORDERS, {}))["rows"]

    with serve_http() as origin:
        asyncio.run(probe(origin))

    calls = [
        row for row in read_list(case.client, case.admin, f"{AUDIT_LOGS}?category=enterprise_mcp_calls")
        if row["mcp_token_id"] == token_id
    ]
    assert failed
    assert [row["action"] for row in calls] == [allowed, "mcp.call.query_orders.denied"]
    assert len({row["id"] for row in calls}) == 2


@pytest.fixture
def received_model_headers() -> Event:
    return Event()


@pytest.fixture
def waiting_model(
    case: Case, monkeypatch: pytest.MonkeyPatch, received_model_headers: Event,
) -> Iterator[tuple[Event, Event, Event]]:
    received, respond, unavailable = Event(), Event(), Event()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            received_model_headers.set()
            return True

        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            payload = self.rfile.read(length)
            if len(payload) != length:
                return
            request = json.loads(payload)
            received.set()
            respond.wait(12)
            if unavailable.is_set():
                self.send_error(503)
                return
            if "messages" in request:
                answer = {"choices": [{"message": {"content": "已核对"}}]}
            else:
                answer = {
                    "data": [
                        {"index": index, "embedding": [1.0, 0.0]}
                        for index, _ in enumerate(request["input"])
                    ]
                }
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as model:
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", f"http://127.0.0.1:{model.server_port}/v1")
        monkeypatch.setenv("DEFAULT_LLM_API_KEY", "")
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            yield received, respond, unavailable
        finally:
            respond.set()
            model.shutdown()
            thread.join()


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_ac01_unpublished_enterprise_analysis_never_sends_model_headers(
    case: Case, waiting_model: tuple[Event, Event, Event], received_model_headers: Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract.ready_green(case)
    _, token = issue(case, "ALL")
    handle = httpx.AsyncHTTPTransport.handle_async_request
    unpublished, headers_checked = Event(), Event()

    async def intercept(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            check = request.extensions["trace"]

            async def trace(event, info):
                if event == "connection.connect_tcp.complete" and not unpublished.is_set():
                    revoked = case.client.put(
                        PUBLICATION, headers=case.admin, json={"published": False},
                    )
                    assert revoked.status_code == 204
                    unpublished.set()
                if event == "http11.send_request_headers.started":
                    headers_checked.set()
                await check(event, info)

            request.extensions["trace"] = trace
        return await handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)

    async def verify(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            await assert_tool_denied(session, contract.ANALYZE, {
                "scene": "receivables", "business_date": case.day(0),
            })

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert unpublished.is_set() and headers_checked.is_set()
    assert not received_model_headers.is_set() and not waiting_model[0].is_set()


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_ac01_enterprise_model_header_has_one_joint_authorization_transaction(
    case: Case, waiting_model: tuple[Event, Event, Event], received_model_headers: Event,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract.ready_green(case)
    _, token = issue(case, "ALL")
    got_body, respond, _ = waiting_model
    respond.set()
    handle = httpx.AsyncHTTPTransport.handle_async_request
    lock_mapping = playbook_service.lock_mapping
    inside_wire_guard, split_guard, headers_authorized = Event(), Event(), Event()

    def observe_mapping_lock(db: Session, workspace: int, *, write: bool = False) -> None:
        if inside_wire_guard.is_set():
            # 旧独立配置事务开始前提交取消发布，检验已释放的首个事务是否留空窗。
            revoked = case.client.put(
                PUBLICATION, headers=case.admin, json={"published": False},
            )
            assert revoked.status_code == 204
            split_guard.set()
        lock_mapping(db, workspace, write=write)

    async def intercept(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            check = request.extensions["trace"]

            async def trace(event, info):
                if event != "http11.send_request_headers.started":
                    await check(event, info)
                    return
                inside_wire_guard.set()
                try:
                    await check(event, info)
                    headers_authorized.set()
                finally:
                    inside_wire_guard.clear()

            request.extensions["trace"] = trace
        return await handle(transport, request)

    monkeypatch.setattr(playbook_service, "lock_mapping", observe_mapping_lock)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)

    async def verify(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            result = await session.call_tool(contract.ANALYZE, {
                "scene": "receivables", "business_date": case.day(0),
            })
            assert not split_guard.is_set()
            assert not result.isError

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert headers_authorized.is_set()
    assert received_model_headers.is_set() and got_body.is_set()


def wait_for_knowledge_fixture(case: Case) -> None:
    # 识别 READY 后索引还在异步提交。先收齐准备任务，再用另一个进程或连接做协议竞态。
    app = case.client.app
    assert isinstance(app, FastAPI)
    factory = app.state.session_factory
    deadline = monotonic() + 12
    while monotonic() < deadline:
        with factory() as db:
            unfinished = db.scalar(
                select(Task.id)
                .where(
                    Task.kind.in_(("recognize", "index_recognition")),
                    Task.state.in_(("QUEUED", "RUNNING")),
                )
                .limit(1)
            )
        if unfinished is None:
            return
        sleep(0.04)
    pytest.fail("协议用例的知识夹具未完成后台准备")


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("http-sse", marks=pytest.mark.case_account_logins("ALL", "SELF_ONLY")),
        pytest.param("stdio", marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
    ],
)
@pytest.mark.mcp_warehouse
def test_sdk_cancelled_tool_has_one_terminal_audit(
    case: Case, waiting_model: tuple[Event, Event, Event], transport: str
) -> None:
    contract.ready_green(case)
    documents = contract.create_documents(case)
    wait_for_knowledge_fixture(case)
    token_id, token = issue(case, "ALL")
    received, respond, _ = waiting_model
    private_input = "不应进入工具审计的合成检索词"
    private_reason = "不应进入工具审计的合成取消备注"

    def audited_calls() -> list[dict]:
        return [
            row
            for row in read_list(case.client, case.admin, AUDIT_LOGS)
            if row["mcp_token_id"] == token_id and row["action"].startswith("mcp.call.")
        ]

    async def use_session(origin: str) -> None:
        async with mcp_session(transport, origin, token) as session:
            # SDK 1.30 的初始化请求使用编号 0，这是该会话随后发出的第一条请求。
            pending = asyncio.create_task(
                session.call_tool(
                    contract.SEARCH, {"space_id": documents.space, "query": private_input}
                )
            )
            try:
                assert await asyncio.to_thread(received.wait, 12)
                await session.send_notification(
                    types.ClientNotification(
                        types.CancelledNotification(
                            params=types.CancelledNotificationParams(
                                requestId=1, reason=private_reason
                            )
                        )
                    )
                )
                with pytest.raises(McpError) as error:
                    await asyncio.wait_for(pending, 5)
                assert error.value.error.message == "Request cancelled"
                # SDK 可先回取消错误。等独立审计事务提交后再从另一连接撤权，
                # 此时仍扣住模型响应，检查调用结束没有遗留业务锁。
                with anyio.fail_after(5):
                    while not await asyncio.to_thread(audited_calls):
                        await anyio.sleep(0.02)
                revoked = await asyncio.wait_for(
                    asyncio.to_thread(
                        case.client.post, f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin
                    ),
                    5,
                )
                assert_status(revoked, 204)
            finally:
                respond.set()

    if transport == "http-sse":
        with serve_http(sqlite_inline_worker=False) as origin:
            asyncio.run(use_session(origin))
    else:
        asyncio.run(use_session(""))

    visible = read_list(case.client, case.admin, AUDIT_LOGS)
    calls = audited_calls()
    assert [row["action"] for row in calls] == ["mcp.call.search_documents.cancelled"]
    assert calls[0]["user_id"] == case.users["ALL"].id
    assert calls[0]["resource_id"] is None
    assert not any(
        row["mcp_token_id"] == token_id
        for row in read_list(case.client, case.other_admin, AUDIT_LOGS)
    )
    response = contract.serialized(visible)
    assert all(marker not in response for marker in (private_input, private_reason, token))


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_sdk_cancellation_before_handoff_records_one_cancelled_audit(case: Case) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")

    def audited_calls() -> list[dict]:
        return [
            row
            for row in read_list(case.client, case.admin, AUDIT_LOGS)
            if row["mcp_token_id"] == token_id and row["action"].startswith("mcp.call.")
        ]

    async def use_session() -> None:
        async with protocol_stream(token) as (send, receive, writer, _):
            await query_orders(send, 1)
            await observe_waiting_output(writer)
            await query_orders(send, 2)
            assert [row["action"] for row in await asyncio.to_thread(audited_calls)] == [
                "mcp.call.query_orders.allowed"
            ]
            await protocol_send(
                send,
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 2},
                },
            )
            # 发送下一个输入，证明取消通知已被入口接收，再放行队首响应。
            await protocol_send(send, {"jsonrpc": "2.0", "id": 5, "method": "ping"})
            assert result_data(order_result((await receive.receive()).message.root, 1))["rows"]
            answers = [(await receive.receive()).message.root for _ in range(2)]
            cancelled = next(answer for answer in answers if getattr(answer, "id", None) == 2)
            assert isinstance(cancelled, types.JSONRPCError) and cancelled.id == 2
            assert cancelled.error.message == "Request cancelled"
            await query_orders(send, 3)
            assert result_data(order_result((await receive.receive()).message.root, 3))["rows"]
            await protocol_send(
                send,
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 3},
                },
            )
            await protocol_send(send, {"jsonrpc": "2.0", "id": 4, "method": "ping"})
            ping = (await receive.receive()).message.root
            assert isinstance(ping, types.JSONRPCResponse) and ping.id == 4

    asyncio.run(use_session())
    assert [row["action"] for row in audited_calls()] == [
        "mcp.call.query_orders.allowed",
        "mcp.call.query_orders.cancelled",
        "mcp.call.query_orders.allowed",
    ]


@pytest.mark.slow
@pytest.mark.system_postgres
def test_cancellation_received_during_denial_audit_keeps_only_cancelled_terminal(case: Case) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")
    audit_started, release = Event(), Event()

    def wait_at_commit(db: Session, _flush: object, _instances: object) -> None:
        if any(
            isinstance(row, AuditLog)
            and row.mcp_token_id == token_id
            and row.action == "mcp.call.query_orders.denied"
            for row in db.new
        ):
            audit_started.set()
            assert release.wait(7), "协议取消未按时进入已接纳的工具请求"

    async def probe() -> None:
        async with protocol_stream(token) as (send, receive, _, _):
            await protocol_send(send, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": ORDERS, "arguments": {"unexpected_parameter": True}},
            })
            try:
                assert await asyncio.to_thread(audit_started.wait, 7), "请求未到达拒绝审计提交点"
                await protocol_send(send, {
                    "jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1},
                })
                await protocol_send(send, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            finally:
                release.set()
            for request_id in (1, 2):
                answer = (await receive.receive()).message.root
                if request_id == 1:
                    assert isinstance(answer, types.JSONRPCError) and answer.id == 1
                    assert answer.error.message == "Request cancelled"
                else:
                    assert isinstance(answer, types.JSONRPCResponse) and answer.id == 2

    event.listen(Session, "before_flush", wait_at_commit)
    try:
        asyncio.run(probe())
    finally:
        event.remove(Session, "before_flush", wait_at_commit)
    assert audit_started.is_set()
    rows = read_list(case.client, case.admin, f"{AUDIT_LOGS}?category=enterprise_mcp_calls")
    assert [row["action"] for row in rows if row["mcp_token_id"] == token_id] == [
        "mcp.call.query_orders.cancelled"
    ]


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize(
    ("lost_at", "committed", "cancel"),
    [
        ("allowed", True, True),
        ("allowed", False, True),
        ("allowed", True, False),
        ("allowed", False, False),
        ("denied", True, False),
        ("denied", False, False),
    ],
)
def test_recovers_terminal_audit_after_commit_reply_is_lost(
    case: Case, lost_at: str, committed: bool, cancel: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")
    ready, release = Event(), Event()
    commit = Session.commit

    def lose_reply(db: Session) -> None:
        if not ready.is_set() and any(
            isinstance(row, AuditLog)
            and row.mcp_token_id == token_id
            and row.action == f"mcp.call.query_orders.{lost_at}"
            for row in db.new
        ):
            ready.set()
            assert release.wait(7), "等待取消通知时审计提交超时"
            if committed:
                commit(db)
            else:
                db.rollback()
            raise DBAPIError(None, None, RuntimeError("合成提交回执丢失"), connection_invalidated=True)
        commit(db)

    async def probe() -> None:
        async with protocol_stream(token) as (send, receive, _, _):
            if lost_at == "allowed":
                await query_orders(send, 1)
            else:
                await protocol_send(send, {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": ORDERS, "arguments": {"unexpected_parameter": True}},
                })
            try:
                assert await asyncio.to_thread(ready.wait, 7), "工具未到达审计提交点"
                if cancel:
                    await protocol_send(send, {
                        "jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1},
                    })
                await protocol_send(send, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            finally:
                release.set()
            response = (await receive.receive()).message.root
            ping = (await receive.receive()).message.root
            if cancel:
                assert isinstance(response, types.JSONRPCError) and response.id == 1
                assert response.error.message == "Request cancelled"
            else:
                refusal = order_result(response, 1)
                assert refusal.isError and refusal.structuredContent is None
            assert isinstance(ping, types.JSONRPCResponse) and ping.id == 2

    with monkeypatch.context() as scoped:
        scoped.setattr(Session, "commit", lose_reply)
        asyncio.run(probe())
    rows = read_list(case.client, case.admin, f"{AUDIT_LOGS}?category=enterprise_mcp_calls")
    terminal = "cancelled" if cancel else "denied"
    assert [row["action"] for row in rows if row["mcp_token_id"] == token_id] == [
        f"mcp.call.query_orders.{terminal}"
    ]


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_closed_connection_marks_undelivered_call_aborted(
    case: Case, waiting_model: tuple[Event, Event, Event]
) -> None:
    contract.ready_green(case)
    documents = contract.create_documents(case)
    wait_for_knowledge_fixture(case)
    token_id, token = issue(case, "ALL")
    received, respond, _ = waiting_model

    def audited_calls() -> list[dict]:
        return [
            row for row in read_list(case.client, case.admin, f"{AUDIT_LOGS}?category=enterprise_mcp_calls")
            if row["mcp_token_id"] == token_id
        ]

    async def use_session(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            assert result_data(await session.call_tool(ORDERS, {}))["rows"]
            pending = asyncio.create_task(
                session.call_tool(contract.SEARCH, {"space_id": documents.space, "query": "合成检索"})
            )
            try:
                assert await asyncio.to_thread(received.wait, 10)
            finally:
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
        with anyio.move_on_after(3):
            while len(await asyncio.to_thread(audited_calls)) != 2:
                await asyncio.sleep(0.02)

    try:
        with serve_http(sqlite_inline_worker=False) as origin:
            asyncio.run(use_session(origin))
    finally:
        respond.set()
    calls = audited_calls()
    assert {row["action"] for row in calls} == {
        "mcp.call.query_orders.allowed", "mcp.call.search_documents.aborted"
    }
    assert all(row["user_id"] == case.users["ALL"].id and row["resource_id"] is None for row in calls)


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_model_exception_keeps_one_denied_tool_audit(
    case: Case, waiting_model: tuple[Event, Event, Event]
) -> None:
    contract.ready_green(case)
    documents = contract.create_documents(case)
    wait_for_knowledge_fixture(case)
    token_id, token = issue(case, "ALL")
    received, respond, unavailable = waiting_model
    unavailable.set()
    respond.set()

    async def use_session(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            result = await session.call_tool(
                contract.SEARCH, {"space_id": documents.space, "query": "验收检索"}
            )
            assert result.isError and result.structuredContent is None

    with serve_http(sqlite_inline_worker=False) as origin:
        asyncio.run(use_session(origin))
    assert received.is_set()
    calls = [
        row["action"]
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["mcp_token_id"] == token_id and row["action"].startswith("mcp.call.")
    ]
    assert calls == ["mcp.call.search_documents.denied"]


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_enterprise_call_audit_filters_before_limit_and_keeps_workspace_permissions(
    case: Case,
) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")

    async def query_orders(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            assert result_data(await session.call_tool(ORDERS, {}))["rows"]

    with serve_http() as origin:
        asyncio.run(query_orders(origin))

    assert isinstance(case.client.app, FastAPI)
    with case.client.app.state.session_factory() as db:
        db.add_all(
            AuditLog(workspace_id=case.workspace, action="review.sample") for _ in range(199)
        )
        db.add(AuditLog(workspace_id=case.workspace, action="mcp.call.query_orders.other_job"))
        db.commit()

    latest = read_list(case.client, case.admin, f"{AUDIT_LOGS}?limit=200")
    assert len(latest) == 200 and all(row["mcp_token_id"] is None for row in latest)

    calls_path = f"{AUDIT_LOGS}?category=enterprise_mcp_calls&limit=1"
    calls = read_list(case.client, case.admin, calls_path)
    assert [(row["action"], row["mcp_token_id"]) for row in calls] == [
        ("mcp.call.query_orders.allowed", token_id)
    ]
    assert read_list(case.client, case.other_admin, calls_path) == []
    assert_status(case.client.get(calls_path, headers=case.users["ALL"].auth), 403)


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("http-sse", marks=pytest.mark.case_account_logins("ALL")),
        pytest.param("stdio", marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
    ],
)
def test_open_session_revalidates_publication_and_token(case: Case, transport: str) -> None:
    landed = land_warehouse(case)
    confirm_ruling(case, landed)
    assert_status(publish(case), 204)
    token_id, token = issue(case, "ALL")

    async def use_session(origin: str) -> tuple[int, str]:
        async with mcp_session(transport, origin, token) as session:
            await session.send_ping()
            assert ORDERS in {tool.name for tool in (await session.list_tools()).tools}
            assert result_data(await session.call_tool(ORDERS, {}))["rows"]
            gap = register_gap(case)
            state = readiness(case)
            revision = state["warning_revision"]
            assert not state["published"] and revision
            assert state["gap_basis"][0]["title"] == gap["title"]
            await assert_tool_denied(session, ORDERS, {})
            confirmation = {"published": True, "confirm_warnings": True}
            assert_status(case.client.put(PUBLICATION, headers=case.admin, json=confirmation), 409)
            assert_status(
                case.client.put(
                    PUBLICATION,
                    headers=case.admin,
                    json=confirmation | {"warning_revision": revision},
                ),
                204,
            )
            assert result_data(await session.call_tool(ORDERS, {}))["limitations"]
            assert_status(
                case.client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin), 204
            )
            try:
                await assert_tool_denied(session, ORDERS, {})
            except (anyio.EndOfStream, anyio.BrokenResourceError, httpx.HTTPStatusError):
                assert transport == "http-sse"
            if transport == "stdio":
                with pytest.raises(McpError):
                    await session.send_ping()
                with pytest.raises(McpError):
                    await session.initialize()
        return gap["id"], revision

    if transport == "http-sse":
        with serve_http() as origin:
            gap_id, revision = asyncio.run(use_session(origin))
    else:
        gap_id, revision = asyncio.run(use_session(""))

    calls = [
        row["action"]
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["mcp_token_id"] == token_id and row["action"].startswith("mcp.call.")
    ]
    assert calls.count(f"mcp.call.{ORDERS}.allowed") == 2
    assert calls.count(f"mcp.call.{ORDERS}.denied") == 2

    assert_status(
        case.client.patch(
            f"{contract.GAPS}/{gap_id}",
            headers=case.admin,
            json={"degradation_strategy": "按重新核对后的有效签收统计"},
        ),
        200,
    )
    current = readiness(case)
    assert not current["published"] and current["warning_revision"] != revision
    assert_status(
        case.client.put(
            PUBLICATION,
            headers=case.admin,
            json={"published": True, "confirm_warnings": True, "warning_revision": revision},
        ),
        409,
    )
    assert_status(
        case.client.put(
            PUBLICATION,
            headers=case.admin,
            json={"published": True, "confirm_warnings": True, "warning_revision": ""},
        ),
        409,
    )
    current_revision = current["warning_revision"]
    assert_status(
        case.client.patch(
            f"{contract.GAPS}/{gap_id}",
            headers=case.admin,
            json={"status": "RESOLVED"},
        ),
        200,
    )
    assert readiness(case)["status"] == "green"
    assert_status(
        case.client.put(
            PUBLICATION,
            headers=case.admin,
            json={
                "published": True,
                "confirm_warnings": True,
                "warning_revision": current_revision,
            },
        ),
        409,
    )
    assert_status(publish(case), 204)

    duplicate_orders = [(*row[:4], 50, *row[5:]) for row in landed.order_rows]
    land_sheet(case.client, case.admin, "mcp_sales_orders", landed.order_columns, duplicate_orders)
    assert readiness(case)["status"] == "red"
    assert_status(case.client.put(PUBLICATION, headers=case.admin, json={"published": False}), 204)
    assert not readiness(case)["enabled"]


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("http-sse", marks=pytest.mark.case_account_logins("ALL")),
        pytest.param("stdio", marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
    ],
)
@pytest.mark.mcp_warehouse
def test_expired_credential_is_rejected_by_existing_sdk_session(
    case: Case, tmp_path: Path, transport: str
) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")

    async def use_session(origin: str) -> None:
        async with mcp_session(transport, origin, token) as session:
            await session.send_ping()
            # 只推进隔离夹具的失效时间。两种传输仍由真实 SDK、凭据校验及审计处理。
            expired = (datetime.now(UTC) - timedelta(minutes=1)).replace(tzinfo=None)
            with closing(connect(tmp_path / "test.db")) as db:
                db.execute(
                    "UPDATE sys_mcp_token SET expires_at = ? WHERE id = ?",
                    (expired.isoformat(sep=" "), token_id),
                )
                db.commit()
            if transport == "http-sse":
                try:
                    await assert_tool_denied(session, ORDERS, {})
                except (anyio.EndOfStream, anyio.BrokenResourceError, httpx.HTTPStatusError):
                    pass
            else:
                with pytest.raises(McpError):
                    await session.send_ping()
                with pytest.raises(McpError):
                    await session.initialize()
                await assert_tool_denied(session, ORDERS, {})

    if transport == "http-sse":
        with serve_http() as origin:
            asyncio.run(use_session(origin))
    else:
        asyncio.run(use_session(""))
    denied = {
        row["action"]
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["mcp_token_id"] == token_id and row["action"].endswith(".denied")
    }
    assert f"mcp.call.{ORDERS}.denied" in denied
    if transport == "stdio":
        assert {"mcp.ping.denied", "mcp.initialize.denied"} <= denied


@pytest.mark.parametrize(
    "routing",
    ["standard", "invalid-workspace", "oversized-body", "revoke-during-body", "reopen-sse"],
)
@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_revoked_sse_request_returns_401_and_ends_bound_stream(case: Case, routing: str) -> None:
    contract.ready_green(case)
    token_id, token = issue(case, "ALL")

    async def verify(origin: str) -> None:
        with anyio.fail_after(15):
            async with (
                httpx.AsyncClient(timeout=8) as client,
                aconnect_sse(
                    client, "GET", origin + contract.SSE, headers=headers(token)
                ) as source,
            ):
                stream = source.aiter_sse()
                endpoint = await anext(stream)
                assert source.response.status_code == 200 and endpoint.event == "endpoint"
                target = urljoin(origin, endpoint.data)
                request_headers = headers(token)
                message = {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": ORDERS, "arguments": {}},
                }

                def revoke() -> None:
                    response = case.client.post(
                        f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin
                    )
                    assert_status(response, 204)

                if routing != "revoke-during-body":
                    revoke()
                if routing == "invalid-workspace":
                    request_headers["X-Workspace-Id"] = "invalid"
                if routing == "reopen-sse":
                    denied = await client.get(origin + contract.SSE, headers=request_headers)
                elif routing == "oversized-body":
                    denied = await client.post(
                        target,
                        headers=request_headers,
                        content=b" " * (DEFAULT_MAX_REQUEST_BODY_SIZE + 1),
                    )
                elif routing == "revoke-during-body":
                    entered = anyio.Event()
                    resume = anyio.Event()
                    results: list[httpx.Response] = []

                    async def body() -> AsyncIterator[bytes]:
                        encoded = contract.serialized(message).encode()
                        yield encoded[:10]
                        entered.set()
                        await resume.wait()
                        yield encoded[10:]

                    async def post() -> None:
                        results.append(
                            await client.post(
                                target,
                                headers=request_headers | {"Content-Type": "application/json"},
                                content=body(),
                            )
                        )

                    async with anyio.create_task_group() as tasks:
                        tasks.start_soon(post)
                        await entered.wait()
                        # 确认服务已完成首轮鉴权，再吊销并放行剩余请求体。
                        while True:
                            audits = read_list(case.client, case.admin, AUDIT_LOGS)
                            if sum(
                                row["action"] == "mcp.authenticate"
                                and row["mcp_token_id"] == token_id
                                for row in audits
                            ) >= 3:
                                break
                            await anyio.sleep(0.02)
                        revoke()
                        resume.set()
                    (denied,) = results
                else:
                    denied = await client.post(
                        target,
                        headers=request_headers,
                        json=message,
                    )
                assert denied.status_code == 401
                assert denied.headers["WWW-Authenticate"].startswith("Bearer")
                with pytest.raises(StopAsyncIteration):
                    await anext(stream)

    with serve_http() as origin:
        asyncio.run(verify(origin))
    recognized = {"mcp.message.denied", "mcp.connect.denied", f"mcp.call.{ORDERS}.denied"}
    calls = [
        row["action"]
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["mcp_token_id"] == token_id
        and (row["action"].startswith("mcp.call.") or row["action"] in recognized)
    ]
    expected = {
        "oversized-body": "mcp.message.denied",
        "reopen-sse": "mcp.connect.denied",
    }
    assert calls == [expected.get(routing, f"mcp.call.{ORDERS}.denied")]
