"""发布条件实时变化时，已连接的客户端也必须服从当前门禁。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import connect
from urllib.parse import urljoin

import anyio
import httpx
import pytest
from httpx_sse import aconnect_sse
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.shared.exceptions import McpError

from tests import test_mcp_enterprise_contract as contract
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


@pytest.mark.parametrize("transport", ["http-sse", "stdio"])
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


@pytest.mark.parametrize("transport", ["http-sse", "stdio"])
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
