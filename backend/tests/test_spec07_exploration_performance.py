"""候选轻型接口样本。生产四容器和浏览器分位由版本终审独立采集。"""

from math import ceil
from statistics import median
from time import perf_counter

import pytest
from sqlalchemy import event

from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.models import IngestionBatch
from app.modules.system.models import utc_now
from tests import test_spec07_exploration_protected as web
from tests.test_ontology_mapping_contract import land_sheet
from tests.test_system_contract import assert_status, create_department

site = web.site
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


@pytest.mark.parametrize("question", [
    web.RECEIVABLE_QUESTION,
    "请按合同收入查 SO-001 的毛利和依据。",
    "核对 SO-002 订单数量及已交付量；另查 SO-001 的签约毛利。",
])
def test_spec07_exploration_warm_web_budget(site: web.Site, question: str, record_property) -> None:
    assert site.app.state.database_engine.dialect.name == "postgresql"
    chair = site.sign_in("老板")
    form = site.question(question)
    sample: dict[str, list[float]] = {"plan": [], "query": []}
    before = web.business_writes(site)
    for index in range(105):
        started = perf_counter()
        plan = site.client.post(web.PLAN, headers=chair, json=form)
        planned = perf_counter()
        assert_status(plan, 200)
        plan_token = plan.json()["follow_up"]
        assert plan_token and plan.json()["plan"]
        answer = site.client.post(web.QUERY, headers=chair, json={**form, "follow_up": plan_token})
        finished = perf_counter()
        assert_status(answer, 200)
        assert answer.json()["status"] in {"ok", "partial"}
        assert web.metrics(answer.json()) and answer.json()["evidence"]
        if index >= 5:
            sample["plan"].append(planned - started)
            sample["query"].append(finished - planned)
    assert web.business_writes(site) == before
    for phase, timings in sample.items():
        ordered = sorted(timings)
        summary = {
            "n": len(ordered), "median": median(ordered),
            "p95": ordered[ceil(len(ordered) * 0.95) - 1],
            "p99": ordered[ceil(len(ordered) * 0.99) - 1], "max": ordered[-1],
        }
        record_property(phase, summary)
        print(f"PG Fixture {phase} {summary}")
        if phase == "plan":
            assert summary["p95"] <= 1 and summary["p99"] <= 2 and summary["max"] <= 3
        else:
            assert summary["p95"] <= 8 and summary["p99"] <= 12 and summary["max"] <= 15


def test_narrow_order_has_bounded_sql_with_100_000_unrelated_contracts(site: web.Site) -> None:
    engine = site.app.state.database_engine
    assert engine.dialect.name == "postgresql"
    chair = site.sign_in("老板")
    form = site.question("定向核对 SO-002 订单合同已经回款多少，还有多少未收。")
    observed: list[int] = []
    count = 0

    def statement(*args):
        nonlocal count
        if args[2].lstrip().upper().startswith(("SELECT", "WITH")):
            count += 1

    def probe():
        nonlocal count
        count = 0
        event.listen(engine, "before_cursor_execute", statement)
        try:
            response = site.client.post(web.QUERY, headers=chair, json=form)
            assert_status(response, 200)
            assert response.json()["status"] in {"ok", "partial"}
            observed.append(count)
            return response.json()
        finally:
            event.remove(engine, "before_cursor_execute", statement)

    expected = probe()
    with site.app.state.session_factory.begin() as db:
        now = utc_now()
        seed = IngestionBatch(workspace_id=site.id, source_system="合成容量样本",
                              target_table="raw_contracts", row_count=100_000, status="completed")
        db.add(seed)
        db.flush()
        raw = RawWorkspace(db.connection(), site.id)
        raw.land("raw_contracts", ("contract_no", "contract_type", "customer_no", "signed_date", "contract_amount"),
                 seed.id, seed.source_system, now,
                 (( (f"BENCH-{i}", "direct", "客户-容量", "2020-01-01", "1"), f"BENCH-{i}")
                  for i in range(100_000)))
    actual = probe()
    assert actual["metrics"] == expected["metrics"]
    assert actual["evidence"] == expected["evidence"]
    assert observed[1] <= observed[0] + 5


def test_region_month_dynamic_sql_ignores_same_month_other_department_and_unmatched_contracts(site: web.Site, record_property):
    engine = site.app.state.database_engine
    assert engine.dialect.name == "postgresql"
    chair = site.sign_in("老板")
    east = create_department(site.client, site.admin, "华东")["id"]
    west = create_department(site.client, site.admin, "华西")["id"]
    day = site.seed["business_date"]
    land_sheet(site.client, site.admin, "contracts",
               ["contract_no", "contract_type", "customer_no", "signed_date", "department_id"],
               [("BENCH-SCOPE-CONTRACT", "direct", "HX-C01", day, east)])
    land_sheet(site.client, site.admin, "sales_orders",
               ["sales_order_no", "contract_no", "order_quantity", "department_id"],
               [("BENCH-SCOPE-ORDER", "BENCH-SCOPE-CONTRACT", 3, east)])
    forms = [
        site.question("请核华东本月订单数量"),
        site.question("请核华东本月订单数量；另请查 SO-001 的签约毛利"),
    ]

    def sample():
        outputs, measurements = [], []
        for form in forms:
            statements: list[int] = []
            timings: list[tuple[str, float]] = []

            def start_sql(_conn, _cursor, sql, _params, ctx, _many):
                ctx.probe_start = perf_counter()
                ctx.probe_kind = (
                    "period_orders" if "in_period" in sql else
                    "margin" if "margin_cost" in sql else
                    "contracts" if "raw_contracts" in sql else "other"
                )

            def failed_sql(error):
                ctx = error.execution_context
                if ctx is not None and hasattr(ctx, "probe_start"):
                    print("regional SQL error", ctx.probe_kind, getattr(error.original_exception, "sqlstate", None),
                          round(perf_counter() - ctx.probe_start, 4))

            def observe(_connection, cursor, statement, _parameters, ctx, _many, samples=statements, costs=timings):
                if statement.lstrip().upper().startswith(("SELECT", "WITH")):
                    samples.append(max(cursor.rowcount, 0))
                    costs.append((ctx.probe_kind, round(perf_counter() - ctx.probe_start, 4)))

            started = perf_counter()
            event.listen(engine, "before_cursor_execute", start_sql)
            event.listen(engine, "handle_error", failed_sql)
            event.listen(engine, "after_cursor_execute", observe)
            try:
                result = site.client.post(web.QUERY, headers=chair, json=form)
            finally:
                event.remove(engine, "after_cursor_execute", observe)
                event.remove(engine, "handle_error", failed_sql)
                event.remove(engine, "before_cursor_execute", start_sql)
            print("regional form", len(outputs), "seconds", round(perf_counter() - started, 4),
                  "slowest", sorted(timings, key=lambda item: -item[1])[:3])
            assert_status(result, 200)
            assert result.json()["status"] in {"ok", "partial"}
            assert web.metrics(result.json())["order_quantity"] == 3
            outputs.append((result.json()["metrics"], result.json()["evidence"]))
            measurements.append({"sql": len(statements), "rows": sum(statements), "seconds": perf_counter() - started})
        return outputs, measurements

    original, before = sample()
    with site.app.state.session_factory.begin() as db:
        raw = RawWorkspace(db.connection(), site.id)
        for table, columns in (
            ("raw_contracts", ("contract_no", "contract_type", "customer_no", "signed_date", "department_id")),
            ("raw_sales_orders", ("sales_order_no", "contract_no", "order_quantity", "department_id")),
        ):
            n = 100_000 if table == "raw_contracts" else 1000
            now = utc_now()
            seed = IngestionBatch(workspace_id=site.id, source_system="合成容量样本",
                                  target_table=table, row_count=n, status="completed")
            db.add(seed)
            db.flush()
            if table == "raw_contracts":
                records = ((f"BENCH-RANGE-{i}", "direct", "HX-C01", day, str(west if i < 1000 else east))
                           for i in range(n))
            else:
                records = ((f"BENCH-SALE-{i}", f"BENCH-RANGE-{i}", "1", str(west)) for i in range(n))
            raw.land(table, columns, seed.id, seed.source_system, now, ((record, record[0]) for record in records))
    actual, after = sample()
    assert actual == original
    for expected, observed in zip(before, after, strict=True):
        assert observed["sql"] <= expected["sql"] + 8
        assert observed["rows"] <= expected["rows"] + 30
        assert observed["seconds"] <= 3
    record_property("regional_scope", {"baseline": before, "loaded": after, "input_rows": 101_000})
