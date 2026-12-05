"""发布条件实时变化时，已连接的客户端也必须服从当前门禁。"""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import connect

import pytest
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
from tests.test_system_contract import AUDIT_LOGS, MCP_TOKENS, assert_status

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
            await assert_tool_denied(session, ORDERS, {})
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
    assert {"mcp.ping.denied", "mcp.initialize.denied", f"mcp.call.{ORDERS}.denied"} <= denied
