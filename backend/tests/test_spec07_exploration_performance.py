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
from tests.test_system_contract import assert_status

site = web.site
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


@pytest.mark.parametrize("question", [
    web.RECEIVABLE_QUESTION,
    "请按合同收入查 SO-001 的毛利和依据。",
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
        assert summary["max"] <= (3 if phase == "plan" else 15)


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
