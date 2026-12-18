"""AC-02 正式 CSV/Excel 上传与经营、MCP 查询并发的 PostgreSQL 验证。"""

import asyncio
import csv
import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO
from threading import Event
from time import perf_counter

import httpx
import pytest
import sqlalchemy as sa
from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from openpyxl import Workbook
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_mcp_enterprise_contract import (
    CON,
    ORDERS,
    Case,
    case,  # noqa: F401
    issue,
    local_model,  # noqa: F401
    mcp_session,
    ready_green,
    result_data,
    serve_http,
    web_overview,
)

from app.core.policy import get_permission_context
from app.infra.raw_warehouse import RawWorkspace
from app.modules.analytics.sql_guard import QueryAccess, checked_select
from tests.raw_warehouse_support import raw_at, rows_at
from tests.test_analytics_overview_contract import OVERVIEW
from tests.test_ingestion_raw_contract import UPLOADS
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import assert_status

pytestmark = [
    pytest.mark.usefixtures("warehouse_database"),
    pytest.mark.skipif(
        not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"),
        reason="需要独占持久卷 PostgreSQL 16",
    ),
]
ROW_COUNT = 100_000
TABLE = "raw_mcp_sales_orders"
HEADER = (
    "sales_order_no",
    "contract_no",
    "product_code",
    "order_quantity",
    "order_amount",
    "promised_date",
    "经办人",
    "归属班组",
)


def upload_payload(
    suffix: str, headers: tuple[str, ...], rows: Iterable[tuple[object, ...]]
) -> bytes:
    if suffix == ".csv":
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        return output.getvalue().encode()
    buffer = BytesIO()
    book = Workbook(write_only=True)
    page = book.create_sheet("订单")
    page.append(headers)
    for row in rows:
        page.append(row)
    book.save(buffer)
    book.close()
    return buffer.getvalue()


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_copy_overlaps_actual_web_and_mcp_queries_without_ddl_blocking(
    request: pytest.FixtureRequest,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    fixture: Case = request.getfixturevalue("case")
    ready_green(fixture)
    _, token = issue(fixture, "DEPT_ONLY")
    expected = {item["sales_order_no"] for item in web_overview(fixture, "DEPT_ONLY")["orders"]}
    assert expected
    denied_owner, denied_dept = fixture.owners[-1]
    expand = suffix == ".xlsx"
    extra = ("工" * 22 + "甲", "工" * 22 + "乙") if expand else ()
    payload = upload_payload(
        suffix,
        (*HEADER, *extra),
        (
            (f"MASS-{i}", f"{CON}4", "P-01", 1, 3, fixture.day(2), denied_owner, denied_dept)
            + (("甲值", "乙值") if expand else ())
            for i in range(ROW_COUNT)
        ),
    )
    observed = Event()
    release = Event()
    timing: dict[str, float] = {}
    writer_pid = 0
    copy_columns: tuple[str, ...] = ()
    native_copy = RawWorkspace.copy

    def observe_copy(
        warehouse: RawWorkspace,
        table: sa.Table,
        names: list[str],
        rows: Iterable[tuple[object, ...]],
    ) -> None:
        nonlocal writer_pid, copy_columns
        driver = warehouse.connection.connection.driver_connection
        assert driver is not None
        writer_pid = driver.info.backend_pid
        copy_columns = tuple(names)

        def checkpoint():
            for index, row in enumerate(rows, start=1):
                yield row
                if index == 4096:
                    timing["copy_active"] = perf_counter()
                    observed.set()
                    if not release.wait(15):
                        raise TimeoutError("验收读请求未释放 COPY")

        timing["copy_enter"] = perf_counter()
        native_copy(warehouse, table, names, checkpoint())
        timing["copy_exit"] = perf_counter()

    monkeypatch.setattr(RawWorkspace, "copy", observe_copy)

    def upload(origin: str) -> dict:
        timing["upload_enter"] = perf_counter()
        result = httpx.post(
            origin + UPLOADS,
            headers=fixture.admin,
            data={
                "source_system": "隔离验收",
                "target_table": TABLE,
                "doc_no_column": "sales_order_no",
            },
            files={"file": ("批量订单" + suffix, payload, "application/octet-stream")},
            timeout=80,
            trust_env=False,
        )
        timing["upload_exit"] = perf_counter()
        assert_status(result, 201)
        return result.json()

    def query_web(origin: str) -> dict:
        timing["app_enter"] = perf_counter()
        response = httpx.get(
            origin + OVERVIEW,
            headers=fixture.users["DEPT_ONLY"].auth,
            timeout=5,
            trust_env=False,
        )
        timing["app_exit"] = perf_counter()
        assert_status(response, 200)
        return response.json()

    async def observe(origin: str) -> dict:
        with ThreadPoolExecutor(max_workers=2) as workers:
            writer = workers.submit(upload, origin)
            try:
                # XLSX 解析可能长于 SSE 空闲时限，COPY 确实运行后才连接查数。
                assert await asyncio.to_thread(observed.wait, 60), writer.exception(1)
                web = workers.submit(query_web, origin)
                async with mcp_session("http-sse", origin, token) as session:
                    timing["mcp_enter"] = perf_counter()
                    answer = result_data(await session.call_tool(ORDERS, {}))
                    timing["mcp_exit"] = perf_counter()
                    app = await asyncio.wrap_future(web)
                    assert {row["sales_order_no"] for row in answer["rows"]} == expected
                    assert {row["sales_order_no"] for row in app["orders"]} == expected
                    assert answer["mapping_version_id"] == app["mapping_version_id"]
                    assert answer["ruling_version_id"] == app["ruling_version_id"]
                    with raw_at(isolated_env, fixture.workspace) as raw:
                        version = raw.connection.exec_driver_sql(
                            "SHOW server_version_num"
                        ).scalar_one()
                        assert 160000 <= int(version) < 170000
                        assert (
                            raw.connection.exec_driver_sql("SHOW synchronous_commit").scalar_one()
                            == "on"
                        )
                        active = raw.connection.execute(
                            sa.text(
                                "SELECT state, wait_event_type, pg_blocking_pids(pid) AS blocking "
                                "FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": writer_pid},
                        ).one()
                        assert active.state == "active" and active.wait_event_type != "Lock"
                        assert active.blocking == []
            finally:
                timing["release"] = perf_counter()
                release.set()
            return await asyncio.wrap_future(writer)

    with raw_at(isolated_env, fixture.workspace) as prior_reader, serve_http() as origin:
        before = rows_at(prior_reader, TABLE, ("sales_order_no",))
        assert before and prior_reader.connection.in_transaction()
        result = asyncio.run(observe(origin))
        # 原布局的读事务一直保持到扩列批次提交，新的物理表不等待旧表读锁。
        assert prior_reader.connection.in_transaction()
    assert result["status"] == "completed" and result["row_count"] == ROW_COUNT
    assert len(copy_columns) == len(HEADER) + len(extra) + 6
    for caller in ("app", "mcp"):
        assert timing["copy_active"] <= timing[f"{caller}_enter"] <= timing[f"{caller}_exit"]
        assert timing[f"{caller}_exit"] <= timing["release"] <= timing["copy_exit"]
        assert timing[f"{caller}_exit"] - timing[f"{caller}_enter"] <= 3
    copy_to_receipt = timing["upload_exit"] - timing["copy_enter"]
    assert copy_to_receipt <= 30
    with raw_at(isolated_env, fixture.workspace) as raw:
        assert raw.receipt(TABLE, result["batch_id"]) == (ROW_COUNT, None)
        assert len(raw.layouts[TABLE]) == (2 if expand else 1)
        if not expand:
            environment = {
                "type": "http",
                "app": fixture.client.app,
                "query_string": b"",
                "headers": [(b"x-workspace-id", str(fixture.workspace).encode())],
            }
            keys = {f"MASS-{i}" for i in range(ROW_COUNT)} | {"'; %\r\n合同"}
            access = QueryAccess(
                fixture.workspace,
                TABLE,
                frozenset((*HEADER, "raw_doc_no")),
                (result["batch_id"],),
                department_column="归属班组",
                owner_column="经办人",
                relation_column="sales_order_no",
                related_keys=keys,
            )
            sql = f"SELECT raw_doc_no FROM {raw.namespace}.{TABLE}"
            with Session(bind=raw.connection) as db:
                admin = get_permission_context(
                    Request(environment),
                    db,
                    HTTPAuthorizationCredentials(
                        scheme="Bearer",
                        credentials=fixture.admin["Authorization"].split()[1],
                    ),
                )
                current = get_permission_context(
                    Request(environment),
                    db,
                    HTTPAuthorizationCredentials(
                        scheme="Bearer",
                        credentials=fixture.users["DEPT_ONLY"].auth["Authorization"].split()[1],
                    ),
                )
                captured: list[tuple[int, int]] = []

                def observe_bind(_conn, _cursor, template, parameters, *_args):
                    assert "MASS-" not in template and "ANY" in template
                    captured.append((len(template), len(parameters["related_keys"])))

                event.listen(raw.connection, "before_cursor_execute", observe_bind)
                try:
                    assert sum(1 for _ in checked_select(sql, access, admin).rows(raw)) == ROW_COUNT
                    assert not list(checked_select(sql, access, current).rows(raw))
                finally:
                    event.remove(raw.connection, "before_cursor_execute", observe_bind)
                assert len(captured) == 2 and all(
                    chars < 2000 and length == ROW_COUNT + 1 for chars, length in captured
                )
    assert {
        row["sales_order_no"] for row in web_overview(fixture, "DEPT_ONLY")["orders"]
    } == expected
    start = timing["upload_enter"]
    print(
        f"{suffix} phase_seconds={ {phase: round(value - start, 4) for phase, value in timing.items()} }"
    )
