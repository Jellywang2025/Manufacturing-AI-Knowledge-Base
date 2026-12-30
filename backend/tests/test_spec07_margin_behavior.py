"""补充毛利公开出口、只读事务和十万单复用夹具。"""

from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from math import ceil
from time import perf_counter

import pytest
from fastapi import FastAPI
from sqlalchemy import event, insert, text
from sqlalchemy.orm import Session

from app.core.policy import background_web_context
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.models import IngestionBatch
from app.modules.margin.models import Cost
from app.modules.system.models import User, utc_now
from app.spec07_ports import MarginPort, MarginQuery
from margin_domain_pack import COST_CODE, MARGIN_PACK
from ontology_core.registry import Capability, CapabilityRegistry
from otc_domain_pack.mapping_templates import OTC_PACK
from tests.test_spec07_margin_protected import (  # noqa: F401
    CLERK,
    DIRECTOR,
    EXPEDITE,
    ORDERS,
    Huaxing,
    create_huaxing,
    huaxing_fixture,
)
from tests.test_system_contract import assert_status


def test_two_industry_packs_register_distinct_objects_and_capabilities() -> None:
    registry = CapabilityRegistry()
    registry.register(OTC_PACK)
    registry.register(MARGIN_PACK)
    assert Capability.CommitmentTrackable in registry.for_object("otc", "1", "sales_orders")
    assert Capability.Supplementable in registry.for_object("margin", "1", COST_CODE)


def test_ac04_list_orders_has_filters_and_complete_previous_period_evidence(huaxing: Huaxing) -> None:
    finance = huaxing.sign_in(DIRECTOR)
    result = huaxing.client.get(ORDERS, headers=finance, params={
        "region": "华东", "q": "CASH-A", "include_expedite": "false", "status": "valid", "limit": 1,
    })
    assert_status(result, 200)
    page = result.json()
    assert page["total"] == 1
    assert page["items"][0]["order_no"] == EXPEDITE
    assert Decimal(page["margin"]) == Decimal(54000)
    day = date.fromisoformat(huaxing.seed["business_date"])
    last = date(day.year - (day.month == 1), (day.month - 2) % 12 + 1, 1)
    result = huaxing.client.get(ORDERS, headers=finance, params={
        "region": "华东", "period": last.isoformat(), "metric": "margin_change",
    })
    assert_status(result, 200)
    history = result.json()
    breakdown = {item["code"]: item["value"] for item in history["breakdown"]}
    assert Decimal(breakdown["margin_change"]) == Decimal(-45000)
    assert Decimal(breakdown["expedite_change"]) == Decimal(45000)
    assert {point["record_id"] for point in history["evidence"] if point["source"] == "margin_snapshot"} == {
        f"{EXPEDITE}@{last:%Y-%m}", f"{EXPEDITE}@{date(last.year - (last.month == 1), (last.month - 2) % 12 + 1, 1):%Y-%m}",
    }


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac04_margin_port_executes_inside_pg_read_only_transaction(huaxing: Huaxing) -> None:
    with huaxing.sessions.begin() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("通过仓库独占 PostgreSQL 插件运行")
        db.execute(text("SET TRANSACTION READ ONLY"))
        clerk = huaxing.account(CLERK)["user_id"]
        context = background_web_context(db, huaxing.workspace, clerk)
        app = huaxing.client.app
        assert isinstance(app, FastAPI)
        service: MarginPort = app.state.margin
        result = service.query(db, context, MarginQuery(order_no=EXPEDITE))
        assert result.total == 1 and result.margin == Decimal("6000.00")


ORDER_COLUMNS = (
    "sales_order_no", "contract_no", "customer_no", "product_code", "order_quantity",
    "order_amount", "promised_date", "owner_user_id", "department_id",
)


def land_margin_sample(
    db: Session, workspace: int, visible: User, hidden: User, *, count: int = 100_000,
) -> None:
    """实际走原始层落仓，加入已核和缺成本订单，偶数归财务、奇数归销售。"""
    today = utc_now()
    batch = IngestionBatch(
        workspace_id=workspace, source_system="毛利性能合成台账", target_table="raw_sales_orders",
        sheet_name="margin_performance", status="completed", row_count=count,
    )
    db.add(batch)
    db.flush()
    raw = RawWorkspace(db.connection(), workspace)
    written = raw.land_records("raw_sales_orders", ORDER_COLUMNS, batch.id, (
        ("毛利性能合成台账", f"PERF-{index:06}", today, (
            f"PERF-{index:06}", "HX-HT-CASH-A", "HX-C02", "HX-P01", "1",
            "10000", "2026-06-01", str(user.id), str(user.dept_id),
        ))
        for index in range(count) for user in (visible if index % 2 == 0 else hidden,)
    ))
    assert written == count
    mapping = db.scalar(text(
        "SELECT max(id) FROM ontology_mapping_version WHERE workspace_id = :space",
    ), {"space": workspace})
    db.execute(insert(Cost), [
        {"workspace_id": workspace, "order_no": f"PERF-{index:06}", "version": 1,
         "source_batch": batch.id, "source_position": index + 1, "source_table": "raw_sales_orders",
         "mapping_id": mapping, "owner_id": user.id, "department_id": user.dept_id,
         "region": "华东" if index % 4 == 0 else "华北",
         "cost": 800_000 if index % 4 == 0 else None, "expedite": 10_000,
         "freight": 7_000, "discount": 0, "red_aligned": True, "evidence": "合成完工成本核对"}
        for index in range(count) for user in (visible if index % 2 == 0 else hidden,)
    ])


def sampling_log(label: str, values: Iterable[float]) -> None:
    samples = sorted(values)
    print(f"{label} n={len(samples)} p95={samples[ceil(len(samples) * 0.95) - 1]:.4f}s "
          f"p99={samples[ceil(len(samples) * 0.99) - 1]:.4f}s max={samples[-1]:.4f}s")


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac04_pg_margin_list_sample(huaxing: Huaxing) -> None:
    if huaxing.sessions.kw["bind"].dialect.name != "postgresql":
        pytest.skip("通过仓库独占 PostgreSQL 插件运行")
    outside = create_huaxing(huaxing.client, huaxing.token, "hx-perf-outside")
    with huaxing.sessions.begin() as db:
        visible = db.get_one(User, huaxing.account(CLERK)["user_id"])
        hidden = db.get_one(User, huaxing.account("销售专员")["user_id"])
        land_margin_sample(db, huaxing.workspace, visible, hidden)
        other_finance = db.get_one(User, outside.account(CLERK)["user_id"])
        other_sales = db.get_one(User, outside.account("销售专员")["user_id"])
        land_margin_sample(db, outside.workspace, other_finance, other_sales, count=10)
    auth = huaxing.sign_in(CLERK)
    engine = huaxing.sessions.kw["bind"]
    calls: list[int] = []

    def observed(*_args: object) -> None:
        calls.append(1)

    event.listen(engine, "before_cursor_execute", observed)
    try:
        for label, filters, count in (
            ("首屏", {"q": "PERF-", "limit": 20}, 50_000),
            ("区域筛选", {"q": "PERF-", "limit": 20, "region": "华东"}, 25_000),
            ("翻页", {"q": "PERF-", "limit": 20, "offset": 1000}, 50_000),
        ):
            times, complexity = [], []
            for index in range(105):
                calls.clear()
                start = perf_counter()
                response = huaxing.client.get(ORDERS, headers=auth, params=filters)
                elapsed = perf_counter() - start
                assert_status(response, 200)
                result = response.json()
                assert result["total"] == count and len(result["items"]) == 20
                offset = filters.get("offset", 0)
                assert [row["order_no"] for row in result["items"]] == [
                    f"PERF-{number * 4:06}" for number in range(int(offset), int(offset) + 20)
                ]
                if index >= 5:
                    times.append(elapsed)
                    complexity.append(len(calls))
            assert max(complexity) <= 25
            sampling_log(label + f" SQL={min(complexity)}..{max(complexity)}", times)
    finally:
        event.remove(engine, "before_cursor_execute", observed)
