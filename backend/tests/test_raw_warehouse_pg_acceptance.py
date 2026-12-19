"""AC-02 正式 CSV/Excel 上传与经营、MCP 查询并发的 PostgreSQL 验证。"""

import asyncio
import csv
import json
import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO, StringIO
from threading import Event
from time import perf_counter

import httpx
import pytest
import sqlalchemy as sa
from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from mcp import ClientSession
from openpyxl import Workbook
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_mcp_enterprise_contract import (
    CON,
    ORD,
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
from app.modules.ingestion import loader_raw, router_load
from tests.raw_warehouse_support import raw_at, rows_at
from tests.test_analytics_overview_contract import OVERVIEW
from tests.test_ingestion_raw_contract import UPLOADS
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import assert_status

pytestmark = [
    pytest.mark.slow,
    pytest.mark.usefixtures("warehouse_database"),
    pytest.mark.skipif(
        not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"),
        reason="需要独占持久卷 PostgreSQL 16",
    ),
]
ROW_COUNT = 100_000
TABLE = "raw_mcp_sales_orders"
DETAIL_ORDER = f"{ORD}1"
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


def fixture_payload(
    fixture: Case, suffix: str, *, include_detail_probe: bool = False,
) -> tuple[bytes, tuple[str, ...]]:
    denied_owner, denied_dept = fixture.owners[-1]
    due = fixture.day(2)
    extras = ("工" * 22 + "甲", "工" * 22 + "乙") if suffix == ".xlsx" else ()
    appended = ("甲值", "乙值") if extras else ()

    def rows() -> Iterable[tuple[object, ...]]:
        start = 0
        if include_detail_probe:
            # 同一授权订单在新批次留出不同数量和日期，提交前仍应看到唯一旧明细。
            yield (DETAIL_ORDER, f"{CON}1", "P-01", 1, 3, fixture.day(3), *fixture.owners[0], *appended)
            start = 1
        for index in range(start, ROW_COUNT):
            yield (f"MASS-{index}", f"{CON}4", "P-01", 1, 3, due, denied_owner, denied_dept, *appended)

    payload = upload_payload(suffix, (*HEADER, *extras), rows())
    return payload, extras


def post_upload(origin: str, fixture: Case, suffix: str, payload: bytes) -> httpx.Response:
    return httpx.post(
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


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_formal_upload_through_commit_finishes_in_30_seconds(
    request: pytest.FixtureRequest,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    fixture: Case = request.getfixturevalue("case")
    ready_green(fixture)
    payload, extra = fixture_payload(fixture, suffix)
    measurements: dict[str, float] = {}
    original_parse, original_normalize = router_load.parse_upload, loader_raw.normalize_rows
    native_copy = RawWorkspace.copy

    def parse(filename: str, content: bytes, sheet_name: str | None = None):
        start = perf_counter()
        result = original_parse(filename, content, sheet_name)
        measurements["parse"] = perf_counter() - start
        return result

    def normalize(grids: list[loader_raw.RawGrid], key: str | None, *, excel: bool = False):
        start = perf_counter()
        result = original_normalize(grids, key, excel=excel)
        measurements["normalize"] = perf_counter() - start
        return result

    def copy(warehouse: RawWorkspace, table: sa.Table, names, rows) -> None:
        start = perf_counter()
        measurements["copy_enter"] = start
        native_copy(warehouse, table, names, rows)
        measurements["copy"] = perf_counter() - start

    monkeypatch.setattr(router_load, "parse_upload", parse)
    monkeypatch.setattr(loader_raw, "normalize_rows", normalize)
    monkeypatch.setattr(RawWorkspace, "copy", copy)
    with serve_http() as origin:
        start = perf_counter()
        response = post_upload(origin, fixture, suffix, payload)
        finished = perf_counter()
    assert_status(response, 201)
    receipt = response.json()
    duration = finished - start
    print(
        f"{suffix} unpaused_upload_seconds={duration:.4f} phases_seconds="
        f"{ {key: round(measurements[key], 4) for key in ('parse', 'normalize', 'copy')} } "
        f"copy_to_receipt={finished - measurements['copy_enter']:.4f}"
    )
    assert receipt["row_count"] == ROW_COUNT and receipt["status"] == "completed"
    assert duration <= 30
    with raw_at(isolated_env, fixture.workspace) as raw:
        assert raw.receipt(TABLE, receipt["batch_id"]) == (ROW_COUNT, None)
        assert set(extra) <= set(raw.columns(TABLE))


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
    expand = suffix == ".xlsx"
    payload, extra = fixture_payload(fixture, suffix, include_detail_probe=True)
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
        result = post_upload(origin, fixture, suffix, payload)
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

    async def query_mcp(session: ClientSession) -> dict:
        timing["mcp_enter"] = perf_counter()
        answer = result_data(await session.call_tool(ORDERS, {}))
        timing["mcp_exit"] = perf_counter()
        return answer

    async def observe(origin: str) -> dict:
        with ThreadPoolExecutor(max_workers=2) as workers:
            writer = workers.submit(upload, origin)
            try:
                # XLSX 解析可能长于 SSE 空闲时限，COPY 确实运行后才连接查数。
                assert await asyncio.to_thread(observed.wait, 60), writer.exception(1)
                async with mcp_session("http-sse", origin, token) as session:
                    timing["mcp_ready"] = perf_counter()
                    web = asyncio.wrap_future(workers.submit(query_web, origin))
                    app, answer = await asyncio.gather(web, query_mcp(session))
                    assert {row["sales_order_no"] for row in answer["rows"]} == expected
                    assert {row["sales_order_no"] for row in app["orders"]} == expected
                    assert answer["mapping_version_id"] == app["mapping_version_id"]
                    assert answer["ruling_version_id"] == app["ruling_version_id"]
                    (mcp_detail,) = (row for row in answer["rows"] if row["sales_order_no"] == DETAIL_ORDER)
                    (web_detail,) = (row for row in app["orders"] if row["sales_order_no"] == DETAIL_ORDER)
                    assert mcp_detail == web_detail
                    assert mcp_detail["promised_date"] == fixture.day(2)
                    assert Decimal(mcp_detail["order_quantity"]) == 11
                    assert Decimal(mcp_detail["unshipped_quantity"]) == 5
                    assert mcp_detail["labels"] == ["临期未发齐"]
                    assert mcp_detail["reference_letters"] == []
                    assert mcp_detail["review_sources"] == mcp_detail["review_shipment_nos"] == []
                    (shipment,) = mcp_detail["shipments"]
                    assert shipment["shipment_no"] == "AC05-SH-1"
                    assert shipment["shipped_date"] == fixture.day(-7)
                    assert shipment["signed_date"] == fixture.day(-6)
                    assert Decimal(shipment["shipped_quantity"]) == Decimal(shipment["signed_quantity"]) == 6
                    assert Decimal(shipment["difference_quantity"]) == 0
                    bodies = json.dumps([answer["rows"], app["orders"]])
                    assert all(f"{ORD}{index}" not in bodies for index in (2, 3, 4))
                    assert "MASS-" not in bodies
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
    assert timing["mcp_ready"] <= min(timing["app_enter"], timing["mcp_enter"])
    assert max(timing["app_enter"], timing["mcp_enter"]) < min(
        timing["app_exit"], timing["mcp_exit"]
    )
    for caller in ("app", "mcp"):
        assert timing["copy_active"] <= timing[f"{caller}_enter"] <= timing[f"{caller}_exit"]
        assert timing[f"{caller}_exit"] <= timing["release"] <= timing["copy_exit"]
        assert timing[f"{caller}_exit"] - timing[f"{caller}_enter"] <= 3
    copy_to_receipt = timing["upload_exit"] - timing["copy_enter"]
    assert copy_to_receipt <= 30
    assert timing["upload_exit"] - timing["upload_enter"] <= 30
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
            keys = {f"MASS-{i}" for i in range(1, ROW_COUNT)} | {DETAIL_ORDER, "'; %\r\n合同"}
            access = QueryAccess(
                fixture.workspace,
                TABLE,
                frozenset({"raw_doc_no"}),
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
                for filter_only in ("归属班组", "经办人"):
                    with pytest.raises(ValueError, match="分析列未经授权"):
                        checked_select(
                            f'SELECT "{filter_only}" FROM {raw.namespace}.{TABLE}', access, current
                        )
                captured: list[tuple[int, int]] = []
                routed: list[list[int]] = []

                def observe_bind(_conn, _cursor, template, parameters, *_args):
                    assert "MASS-" not in template and DETAIL_ORDER not in template and "ANY" in template
                    if "layout_batches" in parameters:
                        routed.append(parameters["layout_batches"])
                    else:
                        assert parameters["batch_ids"] == [result["batch_id"]]
                        captured.append((len(template), len(parameters["related_keys"])))

                event.listen(raw.connection, "before_cursor_execute", observe_bind)
                try:
                    assert sum(1 for _ in checked_select(sql, access, admin).rows(raw)) == ROW_COUNT
                    assert list(checked_select(sql, access, current).rows(raw)) == [(DETAIL_ORDER,)]
                finally:
                    event.remove(raw.connection, "before_cursor_execute", observe_bind)
                assert routed == [[result["batch_id"]], [result["batch_id"]]]
                assert len(captured) == 2 and all(
                    chars < 2000 and length == ROW_COUNT + 1 for chars, length in captured
                )
    committed_orders = web_overview(fixture, "DEPT_ONLY")["orders"]
    assert {row["sales_order_no"] for row in committed_orders} == expected
    (committed_detail,) = (row for row in committed_orders if row["sales_order_no"] == DETAIL_ORDER)
    (new_source,) = (
        row for row in committed_detail["review_sources"] if row["batch_id"] == result["batch_id"]
    )
    assert new_source["promised_date"] == fixture.day(3) and Decimal(new_source["order_quantity"]) == 1
    start = timing["upload_enter"]
    print(
        f"{suffix} phase_seconds={ {phase: round(value - start, 4) for phase, value in timing.items()} }"
    )
