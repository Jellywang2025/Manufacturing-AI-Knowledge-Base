"""发布条件实时变化时，已连接的客户端也必须服从当前门禁。"""

import asyncio

import pytest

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

    async def use_session(origin: str) -> None:
        async with mcp_session(transport, origin, token) as session:
            assert ORDERS in {tool.name for tool in (await session.list_tools()).tools}
            assert result_data(await session.call_tool(ORDERS, {}))["rows"]
            register_gap(case)
            assert not readiness(case)["published"]
            await assert_tool_denied(session, ORDERS, {})
            assert_status(publish(case, confirm=True), 204)
            assert result_data(await session.call_tool(ORDERS, {}))["limitations"]

            duplicate_orders = [(*row[:4], 50, *row[5:]) for row in landed.order_rows]
            land_sheet(
                case.client, case.admin, "mcp_sales_orders", landed.order_columns, duplicate_orders
            )
            assert readiness(case)["status"] == "red"
            await assert_tool_denied(session, ORDERS, {})
            assert_status(
                case.client.put(PUBLICATION, headers=case.admin, json={"published": False}), 204
            )
            assert not readiness(case)["enabled"]
            assert_status(
                case.client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin), 204
            )
            await assert_tool_denied(session, ORDERS, {})

    if transport == "http-sse":
        with serve_http() as origin:
            asyncio.run(use_session(origin))
    else:
        asyncio.run(use_session(""))

    calls = [
        row["action"]
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["mcp_token_id"] == token_id and row["action"].startswith("mcp.call.")
    ]
    assert calls.count(f"mcp.call.{ORDERS}.allowed") == 2
    assert calls.count(f"mcp.call.{ORDERS}.denied") == 3
