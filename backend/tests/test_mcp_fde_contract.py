"""#23 AC-06 的公开 HTTP、MCP 和业务状态契约。

FDE HTTP/stdio 入口、工具名、请求包络、草案状态和审计动作码为拟定绑定，集中于本文件。
业务断言比较已有 Web 入口返回的真实对象、版本、权限和审计。夹具仅使用隔离的合成资料。
"""

import asyncio
import base64
import json
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import anyio
import httpx
import pytest
import test_mcp_enterprise_contract as enterprise_contract
from fastapi import FastAPI
from httpx_sse import aconnect_sse
from knowledge_qa_support import recognized, upload_original
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from test_fde_checklist_contract import ARCHIVE, ATTACHMENTS, CHECKLISTS, ITEMS, item_payload
from test_knowledge_library_contract import ORIGINAL, SPACES, document_url
from test_mcp_enterprise_contract import (
    READ_TOOLS,
    Case,
    confirm_ruling,
    gap_publisher,
    issue,
    land_warehouse,
    mcp_session,
    readiness,
    ready_green,
    serve_http,
    wait_for_knowledge_fixture,
)

from tests.test_analytics_overview_contract import (
    INSUFFICIENT,
    MANUAL,
    OVERDUE,
    OVERVIEW,
    land_case,
    read,
    read_list,
    receivables,
    supplement_path,
)
from tests.test_data_gap_contract import ALLOCATION, GAPS, RECEIPT, gap_payload
from tests.test_ingestion_quality_contract import LATEST, load_otc_workbook, run_quality_check
from tests.test_ingestion_raw_contract import INGESTION, Auth
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, validate
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    ROLES,
    JsonObject,
    ObjectId,
    assert_no_plaintext,
    assert_status,
    headers,
    serialized,
)

case = enterprise_contract.case
local_model = enterprise_contract.local_model

# 拟定传输、管理入口及字段。业务动作参数复用已有网页表单的字段和对象标识。
FDE_SSE = "/mcp/fde/sse"
FDE_MESSAGES = "/mcp/fde/messages"
FDE_WEB = f"{API}/services/mcp/fde"
TOKENS = f"{FDE_WEB}/tokens"
DRAFTS = f"{FDE_WEB}/drafts"
BATCHES = f"{INGESTION}/batches"
QUALITY, ITEM_LIST = "fde_quality_query", "fde_checklist_list"
ITEM_CREATE, ITEM_EDIT, ITEM_DELETE = (
    "fde_checklist_create",
    "fde_checklist_update",
    "fde_checklist_delete",
)
NOTE, GAP_BATCH, LOAD_BATCH = "fde_checklist_add_note", "fde_data_gap_batch", "fde_raw_load_batch"
DRAFT_TOOLS = {
    "mapping": "fde_draft_mapping",
    "ruling": "fde_draft_ruling",
    "settlement": "fde_draft_settlement",
    "acl": "fde_draft_document_acl",
    "transfer": "fde_draft_archive_transfer",
    "publication": "fde_draft_publication",
}
STDIO_VARIABLES = {
    "DATABASE_URL",
    "STORAGE_BACKEND",
    "STORAGE_LOCAL_ROOT",
    "DUCKDB_DATA_DIR",
    "APP_SECRET_ENCRYPTION_KEY",
    "LLM_MOCK_MODE",
    "DEFAULT_LLM_BASE_URL",
    "DEFAULT_LLM_API_KEY",
    "DEFAULT_LLM_MODEL",
    "BOOTSTRAP_FDE_ADMIN_USERNAME",
    "BOOTSTRAP_FDE_ADMIN_PASSWORD",
}


def expiry(lifetime: timedelta) -> str:
    return (datetime.now(UTC) + lifetime).isoformat()


@dataclass(frozen=True)
class Credential:
    id: ObjectId
    value: str = field(repr=False)
    expires_at: datetime

    def auth(self, workspace: ObjectId | None = None) -> Auth:
        return headers(self.value, workspace)


def issue_fde(case: Case, lifetime: timedelta = timedelta(minutes=15)) -> Credential:
    issued = case.client.post(
        TOKENS, headers=case.admin, json={"name": "合成实施任务", "expires_at": expiry(lifetime)}
    )
    assert issued.status_code in (200, 201), (
        f"已登录的 FDE 超管应能在选中的工作空间签发独立治理令牌，实际 HTTP {issued.status_code}"
    )
    data = issued.json()
    assert isinstance(data.get("plain_token"), str) and data["plain_token"]
    return Credential(data["id"], data["plain_token"], datetime.fromisoformat(data["expires_at"]))


@asynccontextmanager
async def fde_session(
    origin: str, token: Credential, transport: str = "http-sse"
) -> AsyncIterator[ClientSession]:
    with anyio.fail_after(35):
        if transport == "stdio":
            environment = {
                key: value for key, value in os.environ.items() if key in STDIO_VARIABLES
            }
            environment["MAKB_FDE_MCP_TOKEN"] = token.value  # 拟定独立 stdio 凭据变量及入口。
            source = stdio_client(
                StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "app.modules.mcp_server.transport", "--surface", "fde"],
                    cwd=Path(__file__).resolve().parents[1],
                    env=environment,
                )
            )
        else:
            source = sse_client(origin + FDE_SSE, headers=token.auth(), sse_read_timeout=12)
        async with source as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session


async def direct(
    session: ClientSession, tool: str, arguments: JsonObject | None = None
) -> JsonObject:
    result = await session.call_tool(tool, arguments or {})
    assert not result.isError, f"已授权的治理调用 {tool} 应返回业务结果"
    if result.structuredContent is not None:
        return result.structuredContent
    for item in result.content:
        if item.type == "text":
            data = json.loads(item.text)
            assert isinstance(data, dict), f"治理调用 {tool} 缺少业务结果"
            return data
    pytest.fail(f"治理调用 {tool} 缺少业务结果", pytrace=False)


def audit(case: Case, actor: Auth | None = None) -> list[JsonObject]:
    return read_list(case.client, actor or case.admin, f"{AUDIT_LOGS}?limit=200")


def token_audit(case: Case, token: Credential, *allowed_tools: str) -> None:
    rows = audit(case)
    calls = {row["action"] for row in rows if row["mcp_token_id"] == token.id}
    # 拟定沿用企业 MCP 可见的动作编码惯例。逐个核对真实调用，禁止记录令牌明文。
    for tool in allowed_tools:
        assert any(f".{tool}." in action and action.endswith(".allowed") for action in calls), tool
    assert_no_plaintext(serialized(rows), token.value)


def call_message(tool: str, arguments: JsonObject | None = None) -> JsonObject:
    return {
        "jsonrpc": "2.0",
        "id": 17,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {}},
    }


@pytest.mark.mcp_warehouse
@pytest.mark.case_account_logins("ALL")
def test_ac06_enterprise_catalogue_and_existing_private_workbench_are_isolated(case: Case) -> None:
    ready_green(case)
    _, enterprise = issue(case, "ALL")
    user = case.users["ALL"]
    assert not read(case.client, user.auth, f"{API}/auth/me")["is_fde_admin"]
    for path in (CHECKLISTS, ARCHIVE):
        assert_status(case.client.get(path, headers=case.admin), 200)
        assert_status(case.client.get(path, headers=user.auth), 403)
        assert_status(case.client.get(path, headers=headers(enterprise)), 403)

    async def verify(origin: str) -> None:
        async with mcp_session("http-sse", origin, enterprise) as session:
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert names == READ_TOOLS
            orders = await session.call_tool("query_orders", {})
            assert not orders.isError and "AC05-ORD-1" in orders.model_dump_json()
            denied = await session.call_tool(ITEM_EDIT, {"item_id": 1, "status": "COMPLETED"})
            assert denied.isError and denied.structuredContent is None

    with serve_http() as origin:
        asyncio.run(verify(origin))


@pytest.mark.case_account_logins("ALL")
def test_ac06_enterprise_token_gets_403_on_governance_list_and_direct_call(case: Case) -> None:
    _, enterprise = issue(case, "ALL")
    before = read(case.client, case.admin, CHECKLISTS)
    item_id = before["items"][0]["id"]

    async def responses(origin: str) -> tuple[int, int]:
        async with httpx.AsyncClient(timeout=8, headers=headers(enterprise)) as http:
            async with http.stream("GET", origin + FDE_SSE) as listed:
                listed_status = listed.status_code
            called = await http.post(
                origin + FDE_MESSAGES,
                json=call_message(
                    ITEM_EDIT, {"item_id": item_id, "changes": {"status": "COMPLETED"}}
                ),
            )
            return listed_status, called.status_code

    with serve_http() as origin:
        actual = asyncio.run(responses(origin))
    assert read(case.client, case.admin, CHECKLISTS) == before
    assert actual == (403, 403), (
        f"有效企业令牌访问治理工具入口应明确拒绝，GET/POST 实际 HTTP {actual}"
    )


@pytest.mark.case_account_logins("ALL")
def test_ac06_governance_drafts_have_an_admin_web_queue(case: Case) -> None:
    _, enterprise = issue(case, "ALL")
    publisher = gap_publisher(case, can_read_gap=False)
    admin_view = case.client.get(DRAFTS, headers=case.admin)
    employee_view = case.client.get(DRAFTS, headers=publisher.auth)
    enterprise_view = case.client.get(DRAFTS, headers=headers(enterprise))
    assert (admin_view.status_code, employee_view.status_code, enterprise_view.status_code) == (
        200,
        403,
        403,
    ), "治理草案队列只对具备 FDE 超管身份的网页登录开放"
    assert admin_view.json() == []


@pytest.mark.case_account_logins("ALL")
def test_ac06_only_fde_web_can_issue_revoke_and_list_workspace_tokens(case: Case) -> None:
    _, enterprise = issue(case, "ALL")
    publisher = gap_publisher(case, can_read_gap=False)
    payload = {"name": "双门验证", "expires_at": expiry(timedelta(minutes=10))}
    forbidden = [
        case.client.post(TOKENS, headers=auth, json=payload).status_code
        for auth in (publisher.auth, headers(enterprise))
    ]
    assert forbidden == [403, 403], "全公司数据权限或已签发企业令牌不授予 FDE 治理令牌签发权"
    assert_status(
        case.client.post(
            TOKENS, headers={"Authorization": case.admin["Authorization"]}, json=payload
        ),
        400,
        403,
        422,
    )
    token = issue_fde(case)
    rows = read_list(case.client, case.admin, TOKENS)
    assert token.id in {row["id"] for row in rows}
    assert token.id not in {row["id"] for row in read_list(case.client, case.other_admin, TOKENS)}
    assert_no_plaintext(serialized(rows), token.value, enterprise)
    revoke = f"{TOKENS}/{token.id}/revoke"
    assert_status(case.client.post(revoke, headers=case.other_admin), 403, 404)
    assert_status(case.client.post(revoke, headers=publisher.auth), 403)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token) as session:
            assert ITEM_LIST in {tool.name for tool in (await session.list_tools()).tools}
            assert_status(case.client.post(revoke, headers=case.admin), 200, 204)
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.get(origin + FDE_SSE, headers=token.auth())
                assert_status(response, 401, 403)

    with serve_http() as origin:
        asyncio.run(verify(origin))
    (revoked,) = [
        row for row in read_list(case.client, case.admin, TOKENS) if row["id"] == token.id
    ]
    assert revoked["revoked_at"]
    admin_id = read(case.client, case.admin, f"{API}/auth/me")["user_id"]
    rows = audit(case)
    lifecycle = {
        row["action"].rsplit(".", 1)[-1]
        for row in rows
        if row["user_id"] == admin_id
        and row["resource_id"] == token.id
        and row["action"].startswith("mcp.fde.")
    }
    assert {"issue", "revoke"} <= lifecycle  # 拟定治理面动作码；绑定真实操作者与令牌资源。
    assert_status(case.client.post(revoke, headers=case.admin), 204)
    (issued_event,) = [
        row
        for row in rows
        if row["action"] == "mcp.fde.token.issue" and row["resource_id"] == token.id
    ]
    (revoked_event,) = [
        row
        for row in audit(case)
        if row["action"] == "mcp.fde.token.revoke" and row["resource_id"] == token.id
    ]
    assert issued_event["fde_mcp_token_id"] == revoked_event["fde_mcp_token_id"] == token.id
    assert datetime.fromisoformat(
        issued_event["diff"]["after"]["expires_at"]
    ) == datetime.fromisoformat(revoked["expires_at"])
    assert revoked_event["diff"]["before"] == {"revoked_at": None}
    assert datetime.fromisoformat(
        revoked_event["diff"]["after"]["revoked_at"]
    ) == datetime.fromisoformat(revoked["revoked_at"])
    assert issued_event["actor_name"] and revoked_event["request_id"]
    assert_no_plaintext(serialized(rows), token.value)


@pytest.mark.case_account_logins()
def test_ac06_fde_token_expires_and_never_accepts_year_long_access(case: Case) -> None:
    long_request = expiry(timedelta(days=365))
    long_response = case.client.post(
        TOKENS, headers=case.admin, json={"name": "超长期访问申请", "expires_at": long_request}
    )
    if long_response.status_code in (200, 201):
        # 允许安全缩短或拒绝超长期申请，规格未给出精确有效期上限。
        assert datetime.fromisoformat(long_response.json()["expires_at"]) < datetime.fromisoformat(
            long_request
        )
    else:
        assert_status(long_response, 400, 422)

    async def verify(origin: str) -> None:
        token = issue_fde(case, timedelta(seconds=5))
        async with fde_session(origin, token) as session:
            assert ITEM_LIST in {tool.name for tool in (await session.list_tools()).tools}
        delay = (token.expires_at - datetime.now(UTC)).total_seconds()
        assert delay < 6, "短效令牌不得把申请期限延长"
        await anyio.sleep(max(delay, 0) + 0.1)
        async with httpx.AsyncClient(timeout=8) as client:
            assert_status(await client.get(origin + FDE_SSE, headers=token.auth()), 401, 403)

    with serve_http() as origin:
        asyncio.run(verify(origin))


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("http-sse", marks=pytest.mark.case_account_logins()),
        pytest.param("stdio", marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
    ],
)
def test_ac06_governance_protocol_reads_its_space_without_publication(
    case: Case, transport: str
) -> None:
    own = read(case.client, case.admin, CHECKLISTS)["items"]
    other = read(case.client, case.other_admin, CHECKLISTS)["items"]
    assert own and other and readiness(case)["published"] is False
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token, transport) as session:
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert {QUALITY, ITEM_LIST, GAP_BATCH, LOAD_BATCH, *DRAFT_TOOLS.values()} <= tools
            assert not tools & READ_TOOLS
            items = (await direct(session, ITEM_LIST))["items"]  # 拟定列表包络。
            assert {row["id"] for row in items} == {row["id"] for row in own}
        if transport == "http-sse":
            async with httpx.AsyncClient(timeout=8) as client:
                assert_status(
                    await client.get(origin + FDE_SSE, headers=token.auth(case.other_workspace)),
                    403,
                )
                # 已签发治理令牌不能拿去使用企业面。
                assert_status(
                    await client.get(origin + "/mcp/enterprise/sse", headers=token.auth()), 401, 403
                )

    with serve_http() as origin:
        asyncio.run(verify(origin))
    token_audit(case, token, ITEM_LIST)


@pytest.mark.case_account_logins("ALL")
def test_ac06_cross_surface_call_is_denied_on_live_governance_session(case: Case) -> None:
    enterprise_id, enterprise = issue(case, "ALL")
    before = read(case.client, case.admin, CHECKLISTS)
    target_item = before["items"][0]["id"]
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        with anyio.fail_after(15):
            async with (
                httpx.AsyncClient(timeout=8) as http,
                aconnect_sse(http, "GET", origin + FDE_SSE, headers=token.auth()) as stream,
            ):
                assert_status(stream.response, 200)
                event = await anext(stream.aiter_sse())
                assert event.event == "endpoint"
                target = urljoin(origin, event.data)
                assert urlsplit(target).netloc == urlsplit(origin).netloc
                message = call_message(
                    ITEM_EDIT, {"item_id": target_item, "changes": {"status": "COMPLETED"}}
                )
                denied = await http.post(target, json=message, headers=headers(enterprise))
                assert_status(denied, 403)

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert read(case.client, case.admin, CHECKLISTS) == before
    attempts = [row["action"] for row in audit(case) if row["mcp_token_id"] == enterprise_id]
    assert any(action.endswith(".denied") for action in attempts)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac06_quality_finds_real_document_and_field_without_new_draft(case: Case) -> None:
    load_otc_workbook(case.client, case.admin)
    quality = run_quality_check(case.client, case.admin)
    (issue_row,) = [
        row
        for row in quality["issues"]
        if (row["table_name"], row["raw_doc_no"], row["field_name"])
        == ("raw_shipments", "SH-02", "customer_signed_at")
    ]
    assert isinstance(issue_row["id"], int)
    assert read(case.client, case.admin, LATEST)["id"] == quality["id"]
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token) as session:
            result = await direct(session, QUALITY, {"run_id": quality["id"]})
            assert result["id"] == quality["id"]
            found = next(row for row in result["issues"] if row["id"] == issue_row["id"])
            for key in ("table_name", "raw_doc_no", "field_name", "plain_summary"):
                assert found[key] == issue_row[key]

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert read_list(case.client, case.admin, DRAFTS) == []
    token_audit(case, token, QUALITY)


@pytest.mark.case_account_logins("ALL")
def test_ac06_checklist_crud_checkin_and_private_note_are_visible_on_web(case: Case) -> None:
    payload = item_payload(
        read(case.client, case.admin, CHECKLISTS)["items"][0]["stage_code"],
        title="合成实施交付核对",
    )
    note_text = "合产分配单已由计划组核准 AC06-PRIVATE-NOTE"
    other_item = read(case.client, case.other_admin, CHECKLISTS)["items"][0]
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token) as session:
            created = await direct(session, ITEM_CREATE, payload)
            item_id = created["id"]
            item_path = f"{ITEMS}/{item_id}"
            assert read(case.client, case.admin, item_path)["title"] == payload["title"]
            items = (await direct(session, ITEM_LIST))["items"]
            assert item_id in {item["id"] for item in items}
            changes = {"title": "合成实施交付已核对", "status": "COMPLETED"}
            await direct(session, ITEM_EDIT, {"item_id": item_id, "changes": changes})
            await direct(session, NOTE, {"item_id": item_id, "content": note_text})
            updated = read(case.client, case.admin, item_path)
            assert {key: updated[key] for key in changes} == changes
            admin_id = read(case.client, case.admin, f"{API}/auth/me")["user_id"]
            assert updated["completed_by"] == admin_id and updated["completed_at"]
            (note,) = read_list(case.client, case.admin, f"{item_path}/notes")
            assert note["content"] == note_text
            assert note_text in serialized(read(case.client, case.admin, ARCHIVE)["notes"])
            assert_status(case.client.get(item_path, headers=case.other_admin), 404)
            try:
                denied = await session.call_tool(
                    ITEM_EDIT, {"item_id": other_item["id"], "changes": changes}
                )
            except McpError:
                pass
            else:
                assert denied.isError
            assert read(case.client, case.other_admin, f"{ITEMS}/{other_item['id']}") == other_item
            assert_status(
                case.client.get(f"{item_path}/notes", headers=case.users["ALL"].auth), 403
            )
            await direct(session, ITEM_DELETE, {"item_id": item_id})
            assert_status(case.client.get(item_path, headers=case.admin), 404)

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert read_list(case.client, case.admin, DRAFTS) == []
    token_audit(case, token, ITEM_CREATE, ITEM_LIST, ITEM_EDIT, NOTE, ITEM_DELETE)


@pytest.mark.case_account_logins()
def test_ac06_bulk_gap_creates_each_concrete_open_record_only_in_bound_space(case: Case) -> None:
    entries = [gap_payload(RECEIPT), gap_payload(ALLOCATION)]
    before = read_list(case.client, case.admin, GAPS)
    other = read_list(case.client, case.other_admin, GAPS)
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token) as session:
            result = await direct(session, GAP_BATCH, {"items": entries})  # 拟定批量请求包络。
            identifiers = {entry["id"] for entry in result["items"]}
            added = [row for row in read_list(case.client, case.admin, GAPS) if row not in before]
            assert len(added) == 2 and {row["id"] for row in added} == identifiers
            for item in entries:
                (saved,) = [row for row in added if row["gap_type"] == item["gap_type"]]
                assert all(saved[key] == value for key, value in item.items())
                assert saved["workspace_id"] == case.workspace and saved["status"] == "OPEN"

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert read_list(case.client, case.other_admin, GAPS) == other
    assert read_list(case.client, case.admin, DRAFTS) == []
    token_audit(case, token, GAP_BATCH)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac06_bulk_raw_load_creates_two_archived_traceable_batches(case: Case) -> None:
    names = ("fde_reconciliation_a", "fde_reconciliation_b")
    request_items = [
        {
            "filename": f"{name}.csv",
            "source_system": "合成离线台账",
            "target_table": f"raw_{name}",
            "doc_no_column": "raw_no",
            "content_base64": base64.b64encode(
                f"raw_no,quantity\nAC06-{index},17\n".encode()
            ).decode(),
        }
        for index, name in enumerate(names, 1)
    ]
    before = read_list(case.client, case.admin, BATCHES)
    other = read_list(case.client, case.other_admin, BATCHES)
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token) as session:
            result = await direct(session, LOAD_BATCH, {"items": request_items})
            identifiers = {row["batch_id"] for row in result["items"]}
            added = [
                row for row in read_list(case.client, case.admin, BATCHES) if row not in before
            ]
            assert len(added) == 2 and {row["batch_id"] for row in added} == identifiers
            assert {row["target_table"] for row in added} == {f"raw_{name}" for name in names}
            for row in added:
                assert row["row_count"] == 1 and row["storage_key"]
                assert row["source_system"] == "合成离线台账"
                columns = case.client.get(
                    f"{MAPPINGS}/sources/columns",
                    headers=case.admin,
                    params={"table_name": row["target_table"], "batch_id": row["batch_id"]},
                )
                assert_status(columns, 200)
                assert set(columns.json()) == {"raw_no", "quantity"}

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert read_list(case.client, case.other_admin, BATCHES) == other
    assert read_list(case.client, case.admin, DRAFTS) == []
    token_audit(case, token, LOAD_BATCH)


@dataclass(frozen=True)
class DraftScenario:
    arguments: JsonObject
    current: Callable[[], object]
    check_effect: Callable[[], None]
    business_action: str


def mapping_draft(case: Case) -> DraftScenario:
    landed = land_warehouse(case)
    proposal = deepcopy(landed.draft)
    sources = read_list(case.client, case.admin, f"{MAPPINGS}/sources")
    (orders,) = [row for row in sources if row["table_name"] == "raw_mcp_sales_orders"]
    (orders_binding,) = [
        binding for binding in proposal["bindings"] if binding["object"] == "sales_orders"
    ]
    batch = orders["batches"][0]["batch_id"]
    orders_binding["source"]["batch_id"] = batch
    assert validate(case.client, case.admin, proposal)["valid"]

    def current() -> list[JsonObject]:
        return read_list(case.client, case.admin, f"{MAPPINGS}/versions")

    def check_effect() -> None:
        new, old = current()
        assert old["id"] == landed.mapping_id and new["id"] != old["id"]
        active = read(case.client, case.admin, f"{MAPPINGS}/versions/{new['id']}")
        (binding,) = [row for row in active["draft"]["bindings"] if row["object"] == "sales_orders"]
        assert binding["source"]["batch_id"] == batch
        assert "raw_mcp_sales_orders" in active["yaml"]

    return DraftScenario({"mapping": proposal}, current, check_effect, "ontology.mapping.activate")


def ruling_draft(case: Case) -> DraftScenario:
    landed = land_warehouse(case)
    owner = case.users["ALL"]
    existing = read(case.client, case.admin, f"{RULINGS}/{landed.card_id}")
    provenance = existing["provenance"]
    name = "合成厂交付数量确认卡"
    proposal = {
        "name": name,
        "metric_code": "delivered_quantity",
        "owner_user_id": owner.id,
        "mapping_version_id": provenance["mapping_version_id"],
        "batch_id": provenance["batch_id"],
        "positions": [
            {"department_id": case.sales, "method": SHIP},
            {"department_id": case.owners[2][1], "method": SIGN},
        ],
    }

    def current() -> list[JsonObject]:
        return read_list(case.client, case.admin, RULINGS)

    def check_effect() -> None:
        (created,) = [row for row in current() if row["name"] == name]
        assert created["owner"]["user_id"] == owner.id
        assert (
            read(case.client, case.admin, f"{RULINGS}/{created['id']}")["provenance"] == provenance
        )
        assert read_list(case.client, case.admin, f"{RULINGS}/{created['id']}/versions") == []

    return DraftScenario({"card": proposal}, current, check_effect, "ontology.ruling.create")


def settlement_draft(case: Case) -> DraftScenario:
    # 沿用已经实测可由正式补录转为逾期的合成业务数据。
    land_case(case.client, case.admin, datetime.fromisoformat(case.day(0)).date(), case.owners)
    (contract,) = read_list(case.client, case.admin, f"{API}/knowledge/contracts?contract_no=HT-77")
    history = f"{supplement_path(contract)}/history"
    values = {"due_date": case.day(-2), "explanation": "核对合成台账，双方确认余款到期日。"}

    def current() -> tuple[list[JsonObject], JsonObject]:
        balance = receivables(read(case.client, case.admin, OVERVIEW))["HT-77"]
        return read_list(case.client, case.admin, history), balance

    assert current()[1]["status"] == INSUFFICIENT

    def check_effect() -> None:
        (saved,), balance = current()
        assert all(saved[key] == value for key, value in values.items())
        assert saved["attachment_ids"] == []
        assert balance["status"] == OVERDUE and balance["source"]["label"] == MANUAL

    return DraftScenario(
        {"record_id": contract["id"], **values},
        current,
        check_effect,
        "analytics.settlement.supplement",
    )


def enterprise_space(case: Case) -> ObjectId:
    response = case.client.post(
        SPACES,
        headers=case.admin,
        json={
            "name": "合成合同与商务资料",
            "member_ids": [case.users["ALL"].id, case.users["SELF_ONLY"].id],
        },
    )
    assert_status(response, 201)
    return response.json()["id"]


def user_scope(case: Case) -> JsonObject:
    return {
        "scope_type": "USER",
        "user_grants": [{"user_id": case.users["ALL"].id, "access": "READ"}],
    }


def _uses_sqlite(case: Case) -> bool:
    app = case.client.app
    return isinstance(app, FastAPI) and app.state.database_engine.dialect.name == "sqlite"


def acl_draft(case: Case) -> DraftScenario:
    admin_id = read(case.client, case.admin, f"{API}/auth/me")["user_id"]
    document_id = upload_original(
        case.client,
        case.admin,
        enterprise_space(case),
        "合成授权原件.pdf",
        ORIGINAL,
        scope_type="USER",
        user_grants=[{"user_id": admin_id, "access": "READ"}],
    )
    recognized(case.client, case.admin, document_id)
    permitted = case.users["ALL"].auth
    restricted = case.users["SELF_ONLY"].auth
    acl = document_url(document_id, "acl")
    evidence = document_url(document_id, "formal-evidence")
    assert_status(case.client.get(evidence, headers=permitted), 403, 404)
    if _uses_sqlite(case):
        # 原件识别就绪后，索引任务仍可能在同一 SQLite 文件上写入。
        wait_for_knowledge_fixture(case)

    def current() -> tuple[JsonObject, int, int]:
        return (
            read(case.client, case.admin, acl),
            case.client.get(document_url(document_id), headers=permitted).status_code,
            case.client.get(document_url(document_id), headers=restricted).status_code,
        )

    def check_effect() -> None:
        updated, allow, deny = current()
        assert (
            updated["scope_type"] == "USER"
            and updated["user_grants"] == user_scope(case)["user_grants"]
        )
        assert allow == 200 and deny in (403, 404)
        assert_status(case.client.get(evidence, headers=permitted), 200)
        assert_status(case.client.get(evidence, headers=restricted), 403, 404)

    return DraftScenario(
        {"document_id": document_id, "acl": user_scope(case) | {"allow_download": False}},
        current,
        check_effect,
        "knowledge.document.acl",
    )


def transfer_draft(case: Case) -> DraftScenario:
    space_id = enterprise_space(case)
    admin = case.admin
    item = read(case.client, admin, CHECKLISTS)["items"][0]
    chosen, private = "已选合成原件.pdf", "内部访谈原件.pdf"
    attachments = []
    for name in (chosen, private):
        response = case.client.post(
            f"{ITEMS}/{item['id']}/attachments",
            headers=admin,
            files={"file": (name, ORIGINAL, "application/pdf")},
        )
        assert_status(response, 201)
        attachments.append(response.json()["id"])
    catalog = f"{SPACES}/{space_id}/documents"
    permitted = case.users["ALL"].auth
    restricted = case.users["SELF_ONLY"].auth

    def current() -> list[list[JsonObject]]:
        return [
            read_list(case.client, identity, catalog) for identity in (admin, permitted, restricted)
        ]

    def check_effect() -> None:
        [published], [shared], hidden = current()
        assert published["filename"] == chosen and shared["id"] == published["id"] and not hidden
        recognized(case.client, permitted, published["id"])
        for attachment in attachments:
            private_url = f"{ATTACHMENTS}/{attachment}/download"
            original = case.client.get(private_url, headers=admin)
            assert_status(original, 200)
            assert original.content == ORIGINAL
            assert_status(case.client.get(private_url, headers=permitted), 403, 404)

    return DraftScenario(
        {
            "attachment_id": attachments[0],
            "space_id": space_id,
            "version": "合成签署版",
            "status": "ACTIVE",
            "allow_download": True,
            **user_scope(case),
        },
        current,
        check_effect,
        "knowledge.document.transfer",
    )


def publication_draft(case: Case) -> DraftScenario:
    confirm_ruling(case, land_warehouse(case))
    assert readiness(case)["status"] == "green" and readiness(case)["published"] is False

    def current() -> bool:
        return readiness(case)["published"]

    def check_effect() -> None:
        assert current() is True

    return DraftScenario({"published": True}, current, check_effect, "mcp.publication.enable")


DRAFT_SCENARIOS = {
    "mapping": mapping_draft,
    "ruling": ruling_draft,
    "settlement": settlement_draft,
    "acl": acl_draft,
    "transfer": transfer_draft,
    "publication": publication_draft,
}


def draft_operation_parameters(*common_roles: str) -> list[object]:
    # 数据所有者仍全部存在，只有调用场景入口的员工在准备阶段登录。
    scenario_roles = {
        "mapping": ("ALL",),
        "ruling": ("ALL",),
        "settlement": (),
        "acl": ("ALL", "SELF_ONLY"),
        "transfer": ("ALL", "SELF_ONLY"),
        "publication": ("ALL",),
    }
    return [
        pytest.param(
            operation,
            marks=pytest.mark.case_account_logins(
                *sorted(set(common_roles).union(scenario_roles[operation]))
            ),
        )
        for operation in DRAFT_SCENARIOS
    ]


@pytest.mark.parametrize("operation", draft_operation_parameters("ALL"))
@pytest.mark.parametrize("decision", ["confirm", "reject"])
def test_ac06_sensitive_mcp_action_requires_one_authorized_web_decision(
    case: Case,
    operation: str,
    decision: str,
) -> None:
    scenario = DRAFT_SCENARIOS[operation](case)
    before = scenario.current()
    seen = {row["id"] for row in audit(case)}
    token = issue_fde(case)
    _, enterprise = issue(case, "ALL")

    async def make_draft(origin: str) -> JsonObject:
        async with fde_session(origin, token) as session:
            return await direct(session, DRAFT_TOOLS[operation], scenario.arguments)

    isolate_acl_worker = operation == "acl" and _uses_sqlite(case)
    with serve_http(sqlite_inline_worker=False if isolate_acl_worker else None) as origin:
        draft = asyncio.run(make_draft(origin))
    # 拟定 id、status、review_url、confirm/reject 与状态值。链接必须能在网页打开。
    draft_id = draft["id"]
    assert draft["status"] == "PENDING"
    link = urlsplit(draft["review_url"])
    assert link.path.startswith("/") and not link.path.startswith("/api/")
    assert not link.netloc or (link.scheme, link.netloc) == (
        urlsplit(origin).scheme,
        urlsplit(origin).netloc,
    )
    assert_no_plaintext(draft["review_url"], token.value, enterprise)
    detail = f"{DRAFTS}/{draft_id}"
    assert read(case.client, case.admin, detail)["status"] == "PENDING"
    assert draft_id in {row["id"] for row in read_list(case.client, case.admin, DRAFTS)}
    assert draft_id not in {row["id"] for row in read_list(case.client, case.other_admin, DRAFTS)}
    assert_status(case.client.post(f"{detail}/{decision}", headers=token.auth()), 401, 403)
    for identity in (headers(enterprise), case.users["ALL"].auth, case.other_admin):
        assert_status(case.client.post(f"{detail}/{decision}", headers=identity), 403, 404)
    assert scenario.current() == before, f"{operation} 在网页登录授权确认前改变了正式状态"
    assert not any(
        row["action"] == scenario.business_action and row["id"] not in seen for row in audit(case)
    )

    assert_status(case.client.post(f"{detail}/{decision}", headers=case.admin), 200, 204)
    expected_status = "CONFIRMED" if decision == "confirm" else "REJECTED"
    assert read(case.client, case.admin, detail)["status"] == expected_status
    if decision == "confirm":
        scenario.check_effect()
    else:
        assert scenario.current() == before
    after = scenario.current()
    assert_status(case.client.post(f"{detail}/{decision}", headers=case.admin), 200, 204, 409)
    opposite = "reject" if decision == "confirm" else "confirm"
    assert_status(case.client.post(f"{detail}/{opposite}", headers=case.admin), 409)
    assert read(case.client, case.admin, detail)["status"] == expected_status
    assert scenario.current() == after, "重试或反向操作不得重复落地或复活终态草案"
    audit_rows = audit(case)
    business = [
        row
        for row in audit_rows
        if row["action"] == scenario.business_action and row["id"] not in seen
    ]
    admin_id = read(case.client, case.admin, f"{API}/auth/me")["user_id"]
    assert [row["user_id"] for row in business] == ([admin_id] if decision == "confirm" else [])
    decisions = [
        row
        for row in audit_rows
        if row["resource_id"] == draft_id
        and row["id"] not in seen
        and row["action"].endswith(f".draft.{decision}")
    ]
    assert [row["user_id"] for row in decisions] == [admin_id]  # 拟定草案终态审计动作码。
    token_audit(case, token, DRAFT_TOOLS[operation])


@pytest.mark.case_account_logins("ALL")
def test_ac06_governance_protocol_cannot_bypass_web_for_business_mutations(case: Case) -> None:
    landed = land_warehouse(case)
    before_mapping = read_list(case.client, case.admin, f"{MAPPINGS}/versions")
    versions = f"{RULINGS}/{landed.card_id}/versions"
    before_versions = read_list(case.client, case.admin, versions)
    before_roles = read_list(case.client, case.admin, ROLES)
    before_batches = read_list(case.client, case.admin, BATCHES)
    token = issue_fde(case)

    async def verify(origin: str) -> None:
        async with fde_session(origin, token) as session:
            calls = {
                "activate_mapping": {"mapping": landed.draft},
                "confirm_ruling": {
                    "card_id": landed.card_id,
                    "method": SHIP,
                    "effective_on": case.day(0),
                },
                "delete_data": {},
                "change_user_roles": {},
            }
            for name, arguments in calls.items():
                try:
                    result = await session.call_tool(name, arguments)
                except McpError:
                    continue  # SDK 返回未授权或未公开操作。
                assert result.isError or (result.structuredContent or {}).get("status") == "PENDING"

    with serve_http() as origin:
        asyncio.run(verify(origin))
    assert read_list(case.client, case.admin, f"{MAPPINGS}/versions") == before_mapping
    assert read_list(case.client, case.admin, versions) == before_versions
    assert read_list(case.client, case.admin, ROLES) == before_roles
    assert read_list(case.client, case.admin, BATCHES) == before_batches
