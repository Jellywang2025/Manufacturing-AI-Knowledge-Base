"""隔离 PG16 的双步骤台账诊断。显式运行一次，禁止将结果填入生产采样。"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.test_spec07_actions_perf import (
    API,
    LEDGER_BUDGET,
    ROOT,
    Case,
    accepted,
    assert_ledger_headers,
    case,
    configured,
    control,
    install_when_isolated,
    seed_ledgers,
    target,
)

__all__ = ["case", "install_when_isolated", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


def sizes(db: Session) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute(text("""
        SELECT relname, pg_relation_size(relid) AS heap_bytes, pg_indexes_size(relid) AS index_bytes,
            pg_total_relation_size(relid) AS total_bytes, analyze_count, autoanalyze_count,
            last_analyze, last_autoanalyze
        FROM pg_stat_user_tables
        WHERE relname IN ('raw_sales_orders', 'external_run', 'external_step')
        ORDER BY relname
    """)).mappings()]


def test_first_ledger_page(case: Case) -> None:
    out = Path(os.environ["MAKB_07_ARTIFACTS"])
    engine = case.app.state.database_engine
    assert engine.url.database.startswith("makb04a_test_") and engine.url.host == "127.0.0.1"
    (out / "preflight.once").touch(exist_ok=False)
    record: dict[str, Any] = {"issued": 0, "total_check": "not-run", "order_check": "not-run", "steps_check": "not-run"}
    armed = False

    def guard(request):
        if request.url.path.rstrip("/") in (ROOT + "/runs", ROOT + "/compensations") and request.method == "GET":
            assert armed and record["issued"] == 0
            assert request.url.path == ROOT + "/runs" and request.url.query == b"q=&status=completed&limit=20&offset=0"
            record["issued"] += 1

    case.client.event_hooks["request"].append(guard)
    sessions = case.app.state.session_factory
    try:
        _, steps = configured(case)
        chair, finance = case.login("老板"), case.login("财务专员")
        control(case, chair, "replay")
        original = accepted(case.submit(chair, "single-page", steps), 202)
        other = accepted(case.client.get(f"{API}/auth/me", headers=case.login("销售专员")), 200)
        start = perf_counter()
        seed_ledgers(sessions, case.site, case.foreign, other, original["id"], costs=record)
        record["seed_seconds"] = perf_counter() - start
        with sessions() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            record["seeded_statistics"] = sizes(db)
        armed = True
        record["at"] = datetime.now(UTC)
        start = perf_counter()
        response = case.client.get(f"{ROOT}/runs", headers=finance, follow_redirects=False, params={
            "q": "", "status": "completed", "limit": 20, "offset": 0,
        })
        got = perf_counter()
        record["status"] = response.status_code
        record.update(http_ms=(got - start) * 1000, source=response.headers.get("X-Ledger-Source"),
                      server_timing=response.headers.get("Server-Timing"), sql=response.headers.get("X-Ledger-Sql-Count"))
        page = accepted(response, 200)
        elapsed = perf_counter() - start
        record.update(ms=elapsed * 1000, items=len(page["items"]), total=page["total"],
                      limit_met=elapsed <= LEDGER_BUDGET[2])
        assert record["limit_met"]
        assert_ledger_headers(response)
        record["total_check"] = "failed"
        assert (page["total"], page["limit"], page["offset"]) == (100_000, 20, 0)
        record.update(total_check="passed", order_check="failed")
        assert [r["order_no"] for r in page["items"]] == [f"SA-S1-LOAD-{i:06d}" for i in range(100000, 99980, -1)]
        record.update(order_check="passed", steps_check="failed")
        for item in page["items"]:
            assert item["status"] == "completed"
            assert [s["action"] for s in item["steps"]] == ["bitable_write", "kingdee_draft"]
            assert all(s["receipt_no"] == f"fixture-{item['id']}" for s in item["steps"])
        record["steps_check"] = "passed"
    finally:
        with (out / "result.json").open("x", encoding="utf8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2, default=str)
