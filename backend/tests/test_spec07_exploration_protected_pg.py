"""#62 AC-02。在独占 PG 上核对绑定参数、数据库只读、取消与恢复。"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
from threading import Event
from time import perf_counter
from typing import Any

import anyio
import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from tests import test_spec07_exploration_protected as web
from tests.test_system_contract import OpenClient, admin_token, assert_status, serialized

site = web.site
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]
MARGIN_QUESTION = f"查销售订单 {web.ORDER} 以合同收入为口径的单笔毛利及依据。"


def contains_parameter(value: object, expected: str) -> bool:
    if isinstance(value, Mapping):
        return any(contains_parameter(item, expected) for item in value.values())
    if isinstance(value, (tuple, list)):
        return any(contains_parameter(item, expected) for item in value)
    return value == expected


@contextmanager
def watch_order_reads(
    engine: Engine, order: str, *, canceled: Event | None = None,
) -> Iterator[list[tuple[bool, int]]]:
    observed: list[tuple[bool, int]] = []

    def inspect(
        connection: Any, cursor: Any, statement: str, params: Any, _ctx: Any, _many: bool,
    ) -> None:
        # 观察真实绑定和会话设置。在同一业务连接模拟超预算查询，由服务器取消。
        if not statement.lstrip().upper().startswith(("SELECT", "WITH")):
            return
        assert order not in statement, "订单内容不能进入 SQL 模板"
        if not contains_parameter(params, order):
            return
        cursor.execute("""
            SELECT current_setting('transaction_read_only'), setting::int
            FROM pg_settings WHERE name = 'statement_timeout'
        """)
        read_only, timeout = cursor.fetchone()
        observed.append((read_only == "on", timeout))
        assert read_only == "on" and 0 < timeout <= 3000
        if canceled is not None and len(observed) == 1:
            try:
                connection.exec_driver_sql("SELECT pg_sleep(%s)", (4,))
            except DBAPIError as error:
                assert getattr(error.orig, "sqlstate", None) == "57014"
                canceled.set()
                raise
            pytest.fail("PostgreSQL 没有按单语句预算取消业务读取")

    event.listen(engine, "before_cursor_execute", inspect)
    try:
        yield observed
    finally:
        event.remove(engine, "before_cursor_execute", inspect)


def assert_timeout(value: web.JsonObject) -> None:
    assert value["status"] in {"timeout", "partial"}
    limitations = serialized(value["limitations"]).lower()
    assert any(word in limitations for word in ("超时", "时限", "timeout", "deadline"))
    assert value["draft"] is None


def test_ac02_pg_uses_bound_order_parameters_read_only_and_server_cancels(site: web.Site) -> None:
    engine: Engine = site.app.state.database_engine
    assert engine.dialect.name == "postgresql", "须用仓库 system_postgres 插件创建独占 PG 数据库"
    chair = site.sign_in("老板")
    before = web.business_writes(site)
    reference = site.client.post(web.MARGIN, headers=chair, json={
        "order_no": web.ORDER, "basis": "contract",
    })
    assert_status(reference, 200)
    (row,) = reference.json()["items"]
    expected = Decimal(row["margin"])

    form = site.question(MARGIN_QUESTION)
    with watch_order_reads(engine, web.ORDER) as observed:
        good = site.client.post(web.QUERY, headers=chair, json=form)
        assert_status(good, 200)
        assert good.json()["status"] in {"ok", "partial"}
        assert web.metrics(good.json())["margin"] == expected and good.json()["evidence"]
    assert observed, "真实 PG 业务读取必须使用绑定的原单键"

    canceled = Event()
    with watch_order_reads(engine, web.ORDER, canceled=canceled) as stalled:
        started = perf_counter()
        response = site.client.post(web.QUERY, headers=chair, json=form)
        elapsed = perf_counter() - started
        assert_status(response, 200)
        assert_timeout(response.json())
        assert web.metrics(response.json()).get("margin") is None
    assert stalled and canceled.is_set() and elapsed <= 15
    recovered = site.client.post(web.QUERY, headers=chair, json=form)
    assert_status(recovered, 200)
    assert web.metrics(recovered.json())["margin"] == expected
    assert web.business_writes(site) == before


def test_ac02_round_times_out_with_external_io_and_does_not_publish_unverified_results(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        sample = web.sandbox(client, admin_token(client, isolated_env), "hx-red62-budget")
        assert sample.app.state.database_engine.dialect.name == "postgresql"
        chair = sample.sign_in("老板")
        form = sample.question(web.RECEIVABLE_QUESTION)
        ready = client.post(web.QUERY, headers=chair, json=form)
        assert_status(ready, 200)
        verified = web.metrics(ready.json())[web.RECEIVABLE]
        assert verified == Decimal("180000.01")
        before = web.business_writes(sample)

    entered, canceled = Event(), Event()

    async def slow_reply(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "llm-default.invalid", "禁止向测试外部发请求"
        entered.set()
        try:
            await anyio.sleep(25)
        except anyio.get_cancelled_exc_class():
            canceled.set()
            raise
        pytest.fail("应用没有取消超过整轮预算的外部请求")

    with monkeypatch.context() as upstream:
        upstream.setenv("LLM_MOCK_MODE", "false")
        upstream.setattr(httpx.AsyncHTTPTransport, "handle_async_request", slow_reply)
        with open_client() as client:
            started = perf_counter()
            response = client.post(web.QUERY, headers=chair, json=form)
            elapsed = perf_counter() - started
            assert_status(response, 200)
            assert entered.is_set() and canceled.is_set()
            assert elapsed <= 15
            assert_timeout(response.json())
            partial_amount = web.metrics(response.json()).get(web.RECEIVABLE)
            assert partial_amount is None or partial_amount == verified
            assert web.business_writes(web.Site(client, sample.root_token, sample.seed)) == before
