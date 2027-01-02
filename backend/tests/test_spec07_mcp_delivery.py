"""结构化数值与 Web 等值，发布门禁警告仍随 MCP 可读文本一起交付。"""

import json

import pytest
from mcp.types import CallToolResult, TextContent

from app.modules.mcp_server.transport import tool_success


@pytest.mark.parametrize("tool", ["query_margin", "query_orders", "explore_business", "draft_stop"])
def test_structured_margin_keeps_publication_warning_in_text(tool: str) -> None:
    item = {"items": [{"order_no": "ORDER-1", "margin": "100.25"}]}
    if tool == "draft_stop":
        item = {"proposal_id": 17, "version": 1, "fact_version": "f1", "status": "pending"}
    envelope = {
        **item, "limitations": ["没有签收记录不能认定交付。"],
        "warnings": [{"code": "missing_receipt_date", "message": "未核对签收日"}],
    }
    result = tool_success(envelope, operation=f"call.{tool}").root
    assert isinstance(result, CallToolResult) and not result.isError
    assert result.structuredContent == (item if tool in {"query_margin", "draft_stop"} else envelope)
    (text,) = result.content
    assert isinstance(text, TextContent) and json.loads(text.text) == envelope
