"""同一合成合同在 Web 和只读 MCP 中的原文、否定和修正。"""

import asyncio

import pytest

from tests.test_mcp_enterprise_contract import mcp_session, result_data, serve_http
from tests.test_spec07_confirmation_final import (
    DEFERRED,
    assert_confirm_save,
    assert_no_usable_decision,
    lookup,
)
from tests.test_spec07_contract_scope import (
    ASSETS,
    CONFIRM,
    DOCUMENTS,
    REVISION_NEW,
    REVISION_OLD,
    evidence,
    load_originals,
    query,
    source_form,
)
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import Site, get, sandbox
from tests.test_spec07_mcp_protected import EXPLORE, issue, publish
from tests.test_system_contract import OpenClient, admin_token, assert_status

pytestmark = [pytest.mark.slow, pytest.mark.sqlite_slow]


@pytest.mark.parametrize(("number", "matter", "allowed"), [
    pytest.param("QA-11", "不良品复检", True, marks=DEFERRED),
    pytest.param("QA-12", "入库复核", True, marks=DEFERRED),
    ("QA-11", "入库复核", False), ("QA-12", "不良品复检", False),
])
def test_number_first_selections(
    open_client: OpenClient, isolated_env: dict[str, str], number: str, matter: str, allowed: bool,
) -> None:
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-source-ordinal")
        finance = site.sign_in("财务总监")
        quote = ("PACT-163", "凭证号 QA-11、QA-12 分别对应不良品复检、入库复核。")
        result = lookup(site, finance, number, quote)
        operation = assert_confirm_save if allowed else assert_no_usable_decision
        operation(site, finance, result, quote, number, matter)


def test_following_revocation_without_repeating_number(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-source-amendment")
        finance = site.sign_in("财务总监")
        quote = ("PACT-164", "凭证号 RT-11 对应交接单复核。")
        seed_documents(site, [[
            "poc-a", "east", quote[0], "PACT-164:p1",
            f"合同编号：{quote[0]}\n{quote[1]}\n上述记载自 2026 年 12 月起作废。", quote[1], True,
        ]], plant="poc-a")
        response = query(site, finance, "查 PACT-164 的凭证号 RT-11 原文")
        assert_status(response, 200)
        assert_no_usable_decision(site, finance, response.json(), quote, "RT-11", "交接单复核")


@pytest.mark.skip(reason="e1285/e1293 延期初次和恢复授权后均需成功签发确认的历史链路")
def test_restoring_private_access_requires_a_fresh_review(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-source-grant")
        load_originals(site)
        finance = site.sign_in("财务总监")
        question = "查 PACT-049 的凭证号 RV-3 原文"
        result = query(site, finance, question).json()
        form, source = source_form(result, REVISION_NEW, "RV-3", "到货交接复核")
        assert source
        review = client.post(CONFIRM, headers=finance, json=form)
        assert_status(review, 201)
        guide = {"kind": "guide", "title": "收货依据", "follow_up": review.json()["follow_up"]}
        saved = client.post(ASSETS, headers=finance, json=guide)
        assert_status(saved, 201)
        private = f"{ASSETS}/{saved.json()['id']}"
        assert get(site, finance, private)["confirmation"] == review.json()["confirmation"]
        acl = f"{DOCUMENTS}/{source['document_id']}/acl"
        for permission in (
            {"scope_type": "UNSET"},
            {"scope_type": "USER", "user_grants": [
                {"user_id": site.account("财务总监")["user_id"], "access": "READ"},
            ]},
        ):
            revision = get(site, site.admin, acl)["revision"]
            assert_status(client.put(acl, headers=site.admin, json={**permission, "revision": revision}), 204)
        # 同一原件确已恢复可读，校验旧结论不能借重新授权继续生效。
        updated, fresh = source_form(query(site, finance, question).json(), REVISION_NEW, "RV-3", "到货交接复核")
        assert source["document_id"] == fresh["document_id"]
        statuses = [
            client.get(private, headers=finance).status_code,
            client.post(CONFIRM, headers=finance, json=form).status_code,
            client.post(ASSETS, headers=finance, json=guide).status_code,
        ]
        assert_status(client.post(CONFIRM, headers=finance, json=updated), 201)
        assert statuses == [409, 409, 409]


def test_authorized_source_by_number_and_keyword_is_read_only_in_mcp(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-source-channels")
        load_originals(site)
        publish(site)
        finance = site.sign_in("财务总监")
        for question in ("查 PACT-049 原文，关键词 到货交接复核", "查凭证号 RV-3 原文", "查 PACT-049 的 RV-3 原文"):
            response = query(site, finance, question)
            assert_status(response, 200)
            body = response.json()
            assert body["status"] == "partial" and "documents" not in body["saveable"]
            assert any(row["excerpt"] == REVISION_NEW[1] for row in evidence(body))
        for question in ("查 PACT-049 原文，关键词 RV", "查 PACT-049 凭证号 RV-31，关键词 到货交接复核"):
            response = query(site, finance, question)
            assert_status(response, 200)
            assert not evidence(response.json())
        check_channels(site)


def check_channels(site: Site) -> None:
    finance = issue(site, "财务总监")
    sales = issue(site, "销售专员")
    form = site.question("查 PACT-049 的凭证号 RV-3 原文", space_id=site.seed["knowledge_space_id"])

    async def probe(origin: str) -> None:
        async with mcp_session("http-sse", origin, finance) as session:
            tool = next(item for item in (await session.list_tools()).tools if item.name == EXPLORE)
            assert tool.annotations and tool.annotations.readOnlyHint
            result = result_data(await session.call_tool(EXPLORE, form))
            assert result["status"] == "partial"
            assert not any(result.get(key) for key in ("follow_up", "saveable", "confirmation", "draft"))
            rows = evidence(result)
            assert {str(item["excerpt"]) for item in rows} == {REVISION_NEW[1], REVISION_OLD[1]}
            for item in rows:
                assert item["contract"] == "PACT-049" and item["certificates"] == ["RV-3"]
                assert not item.get("confirmable")
                assert all(line in str(item["context"]) for line in (REVISION_OLD[1], REVISION_NEW[1]))
        async with mcp_session("http-sse", origin, sales) as session:
            denied = result_data(await session.call_tool(EXPLORE, form))
            assert not denied.get("evidence") and "ZXREV49" not in str(denied)

    with serve_http(sqlite_inline_worker=False) as origin:
        asyncio.run(probe(origin))
