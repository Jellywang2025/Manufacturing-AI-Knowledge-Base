"""#62 AC-02/03。企业令牌经官方 MCP 客户端访问同一华兴原单和 STOP 收件箱。"""

import asyncio
from decimal import Decimal

import anyio
import httpx
import pytest
from mcp.shared.exceptions import McpError
from sqlalchemy import select

from app.modules.harness.models import Outbox
from tests import test_spec07_exploration_protected as web
from tests.test_mcp_enterprise_contract import (
    GOVERNANCE_TOOL,
    METRICS,
    ORDERS,
    PUBLICATION,
    READ_TOOLS,
    READINESS,
    WRITE_TOOL,
    assert_tool_denied,
    mcp_session,
    result_data,
    serve_http,
)
from tests.test_system_contract import (
    MCP_TOKENS,
    ROLES,
    JsonObject,
    assert_status,
    headers,
    mcp_token_payload,
    serialized,
)

site = web.site
EXPLORE, MARGIN, DRAFT = "explore_business", "query_margin", "draft_stop"


def publish(site: web.Site) -> str:
    readiness = web.get(site, site.admin, READINESS)
    status = readiness["status"]
    assert status in {"green", "yellow"}
    body: JsonObject = {"published": True}
    if status == "yellow":
        body.update(confirm_warnings=True, warning_revision=readiness["warning_revision"])
    assert_status(site.client.put(PUBLICATION, headers=site.admin, json=body), 204)
    assert web.get(site, site.admin, READINESS)["published"] is True
    return status


def issue(site: web.Site, account: str) -> str:
    reply = site.client.post(MCP_TOKENS, headers=site.admin, json=mcp_token_payload(
        site.account(account)["user_id"],
    ))
    assert_status(reply, 201)
    return reply.json()["plain_token"]


def test_ac02_mcp_and_web_share_operating_facts_and_keep_the_five_legacy_tools(site: web.Site) -> None:
    gate = publish(site)
    chair = site.sign_in("老板")
    token = issue(site, "老板")
    sales_token = issue(site, "销售专员")
    form = site.question(web.RECEIVABLE_QUESTION)
    orders_before = web.get(site, chair, web.OVERVIEW)["orders"]
    expected_orders = {row["sales_order_no"] for row in orders_before}
    initial = web.business_writes(site)

    async def probe(origin: str) -> None:
        async with mcp_session("http-sse", origin, token) as session:
            listing = {item.name: item for item in (await session.list_tools()).tools}
            assert READ_TOOLS <= listing.keys()
            for name in READ_TOOLS:
                annotations = listing[name].annotations
                assert annotations and annotations.readOnlyHint
            old = result_data(await session.call_tool(ORDERS, {}))
            assert {row["sales_order_no"] for row in old["rows"]} == expected_orders
            legacy = result_data(await session.call_tool(METRICS, {}))
            [legacy_amount] = [item["value"] for item in legacy["metrics"]
                               if item["code"] == "overdue_receivables"]
            assert Decimal(legacy_amount) == Decimal("180000.01")
            await assert_tool_denied(session, WRITE_TOOL, {})
            await assert_tool_denied(session, GOVERNANCE_TOOL, {})

            value = result_data(await session.call_tool(EXPLORE, form))
            result = site.client.post(web.QUERY, headers=chair, json=form)
            assert_status(result, 200)
            via_web = result.json()
            assert value["status"] == via_web["status"] and value["status"] in {"ok", "partial"}
            assert web.metrics(value) == web.metrics(via_web)
            assert web.metrics(value)[web.RECEIVABLE] == Decimal("180000.01")
            assert value["evidence"] == via_web["evidence"] and value["evidence"]
            assert value["draft"] is None and via_web["draft"] is None

            for order in (web.ORDER, "HX-SO-CASH-B"):
                params = {"order_no": order, "basis": "contract"}
                mcp = result_data(await session.call_tool(MARGIN, params))
                margin = site.client.post(web.MARGIN, headers=chair, json=params)
                assert_status(margin, 200)
                assert mcp == margin.json()
                (row,) = mcp["items"]
                assert row["order_no"] == order
                if order == web.ORDER:
                    assert row["status"] == "valid" and row["evidence"]
                    assert Decimal(row["margin"]) == (
                        Decimal(row["revenue"]) - Decimal(row["cost"])
                        - Decimal(row["expedite"]) - Decimal(row["discount"])
                    )
                else:
                    assert row["status"] == "missing_basis" and row["margin"] is None
                    assert row["margin_rate"] is None and row["reasons"]
            await assert_tool_denied(session, EXPLORE, {
                **form, "workspace_id": site.id, "role_ids": [1],
            })

            assert site.client.post(web.QUERY, headers=headers(token, site.id), json=form).status_code in {
                401, 403,
            }
            annotations = listing[DRAFT].annotations
            assert annotations and annotations.readOnlyHint is False
            assert set(listing) == READ_TOOLS | {EXPLORE, MARGIN, DRAFT}
            if gate == "yellow":
                assert old["warnings"] and old["limitations"]
        async with mcp_session("http-sse", origin, sales_token) as session:
            listing = {item.name for item in (await session.list_tools()).tools}
            assert EXPLORE in listing and DRAFT not in listing and MARGIN not in listing
            await assert_tool_denied(session, MARGIN, {"order_no": web.ORDER})

    with serve_http(sqlite_inline_worker=False) as origin:
        asyncio.run(probe(origin))
    assert web.business_writes(site) == initial


def test_ac02_mcp_checks_current_role_and_other_workspace_inside_live_session(site: web.Site) -> None:
    other = web.sandbox(site.client, site.root_token, "hx-red62-mcp-other")
    publish(site)
    publish(other)
    chair = site.sign_in("老板")
    main_token, other_token = issue(site, "老板"), issue(other, "老板")
    form = site.question(web.RECEIVABLE_QUESTION, space_id=site.seed["knowledge_space_id"])
    foreign_form = other.question(web.RECEIVABLE_QUESTION, space_id=other.seed["knowledge_space_id"])
    before = web.business_writes(site)

    async def probe(origin: str) -> None:
        async with mcp_session("http-sse", origin, other_token) as foreign:
            allowed = result_data(await foreign.call_tool(EXPLORE, foreign_form))
            assert web.metrics(allowed)[web.RECEIVABLE] == Decimal("180000.01")
        async with mcp_session("http-sse", origin, main_token) as session:
            allowed = result_data(await session.call_tool(EXPLORE, form))
            assert web.metrics(allowed)[web.RECEIVABLE] == Decimal("180000.01")
            rejected = await session.call_tool(EXPLORE, foreign_form)
            if not rejected.isError:
                web.assert_restricted(result_data(rejected))

            # 角色授权变化会轮换原凭据。随后以新凭据核对其余旧读能力仍正常。
            response = site.client.get(ROLES, headers=site.admin)
            assert_status(response, 200)
            (role,) = (row for row in response.json() if row["code"] == "chair")
            form_keys = ("code", "name", "data_scope", "custom_dept_ids")
            permissions = set(role["permissions"])
            assert "exploration:read" in permissions
            updated = site.client.put(f"{ROLES}/{role['id']}", headers=site.admin, json={
                **{key: role[key] for key in form_keys},
                "permissions": sorted(permissions - {"exploration:read"}),
            })
            assert_status(updated, 200)
            try:
                await assert_tool_denied(session, EXPLORE, form)
            except (anyio.EndOfStream, httpx.HTTPStatusError):
                pass
            assert_status(site.client.post(web.QUERY, headers=chair, json=form), 401)

        try:
            async with mcp_session("http-sse", origin, main_token) as old:
                await assert_tool_denied(old, EXPLORE, form)
        except (McpError, anyio.EndOfStream, httpx.HTTPStatusError):
            pass
        except ExceptionGroup as errors:
            rejected_connection, unexpected = errors.split(
                (McpError, anyio.EndOfStream, httpx.HTTPStatusError)
            )
            if unexpected is not None or rejected_connection is None:
                raise

        current_chair = site.sign_in("老板")
        current_token = issue(site, "老板")
        async with mcp_session("http-sse", origin, current_token) as session:
            await assert_tool_denied(session, EXPLORE, form)
            assert EXPLORE not in {item.name for item in (await session.list_tools()).tools}
            assert result_data(await session.call_tool(ORDERS, {}))["rows"]
            assert_status(site.client.post(web.QUERY, headers=current_chair, json=form), 403)
            assert web.get(site, current_chair, web.OVERVIEW)["orders"]

    with serve_http(sqlite_inline_worker=False) as origin:
        asyncio.run(probe(origin))
    assert web.business_writes(site) == before


def test_ac03_authorized_mcp_draft_is_visible_as_pending_in_web_harness(site: web.Site) -> None:
    publish(site)
    chair = site.sign_in("老板")
    token = issue(site, "老板")
    initial = web.business_writes(site)
    form = site.question(f"请起草 {web.ORDER} 标记高危的 STOP 提案并等待人工确认。")

    async def submit(origin: str) -> tuple[JsonObject, JsonObject]:
        async with mcp_session("http-sse", origin, token) as session:
            value = result_data(await session.call_tool(EXPLORE, form))
            draft = value["draft"]
            assert draft["order_no"] == web.ORDER and draft["action"] == "mark_high_risk"
            assert web.business_writes(site) == initial
            await assert_tool_denied(session, DRAFT, {**draft, "actor_id": 123})
            return draft, result_data(await session.call_tool(DRAFT, draft))

    with serve_http(sqlite_inline_worker=False) as origin:
        draft, receipt = asyncio.run(submit(origin))
    web.assert_pending(site, chair, receipt, draft)
    actual = web.business_writes(site)
    assert actual[1] - initial[1] == {receipt["proposal_id"]}
    assert actual[2] == initial[2] and actual[4] == initial[4]


@pytest.mark.parametrize("dialect", [
    "sqlite",
    pytest.param("postgresql", marks=[pytest.mark.slow, pytest.mark.system_postgres]),
])
def test_ac03_cross_channel_concurrent_stop_has_one_pending_card(
    site: web.Site, dialect: str,
) -> None:
    assert site.app.state.database_engine.dialect.name == dialect
    publish(site)
    chair = site.sign_in("老板")
    chair_token, restricted_token = issue(site, "老板"), issue(site, "销售专员")
    initial = web.business_writes(site)
    overview = web.get(site, chair, web.OVERVIEW)
    form = site.question(f"起草 {web.ORDER} 暂停发货 STOP 提案，请责任人核准。")

    async def race(origin: str) -> JsonObject:
        async with mcp_session("http-sse", origin, chair_token) as assistant:
            # 正常协议查询可返回意图，且在用户明确提交之前不落草稿。
            preview = result_data(await assistant.call_tool(EXPLORE, form))
            proposed = preview["draft"]
            assert proposed["order_no"] == web.ORDER and proposed["action"] == "pause_shipment"
            assert web.business_writes(site) == initial
            async with mcp_session("http-sse", origin, restricted_token) as sales:
                assert result_data(await sales.call_tool(ORDERS, {}))["rows"]
                await assert_tool_denied(sales, DRAFT, proposed)
            await assert_tool_denied(assistant, DRAFT, {**proposed, "approved": True})
            await assert_tool_denied(assistant, DRAFT, {**proposed, "action": "execute"})
            await assert_tool_denied(assistant, DRAFT, {**proposed, "fact_version": "red62-stale"})
            assert web.business_writes(site) == initial

            # 两端并发访问同一个服务。建数用的 TestClient 属于另一实例，
            # 直接用它提交会让两个独立的 SQLite 会话锁同时保护同一文件。
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                via_web, via_mcp = await asyncio.gather(
                    client.post(web.DRAFTS, headers=chair, json=proposed),
                    assistant.call_tool(DRAFT, {**proposed, "idempotency_key": "red62-mcp-race"}),
                )
            assert_status(via_web, 201, 409)
            receipts: list[JsonObject] = []
            if via_web.status_code == 201:
                receipts.append(via_web.json())
            if not via_mcp.isError:
                receipts.append(result_data(via_mcp))
            assert receipts, "至少一端必须通过真实授权创建 STOP 草稿"
            winner = receipts[0]
            assert all(item == winner for item in receipts)
            again = await assistant.call_tool(DRAFT, {**proposed, "idempotency_key": "red62-mcp-race"})
            if not again.isError:
                assert result_data(again) == winner
            return winner

    with serve_http(sqlite_inline_worker=False) as origin:
        receipt = asyncio.run(race(origin))
    web.assert_pending(site, chair, receipt, {"order_no": web.ORDER, "fact_version": receipt["fact_version"]})
    after = web.get(site, chair, web.OVERVIEW)
    for section in ("orders", "receivables", "monitored_receivables"):
        assert after[section] == overview[section]
    gaps, proposals, decisions, _, followups = web.business_writes(site)
    assert proposals - initial[1] == {receipt["proposal_id"]}
    assert gaps == initial[0] and decisions == initial[2] and followups == initial[4]
    with site.app.state.session_factory() as db:
        event_types = db.scalars(select(Outbox.event_type).where(
            Outbox.workspace_id == site.id, Outbox.proposal_id == receipt["proposal_id"],
        )).all()
    assert event_types.count("proposal.created") == 1
    assert "proposal.approved" not in event_types
    assert web.ORDER in serialized(web.get(site, chair, web.INBOX + "?kind=proposal"))
