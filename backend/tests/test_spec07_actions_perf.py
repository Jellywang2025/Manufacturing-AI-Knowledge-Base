"""十万真落仓原单与动作/补偿分页采样入口。"""

from collections.abc import Iterator
from math import ceil
from os import environ
from time import monotonic
from typing import Any

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.infra.raw_warehouse import RawWorkspace
from app.infra.worker_queue import utc_now
from app.modules.external_actions.models import Run
from app.modules.ingestion.models import IngestionBatch
from tests.test_spec07_actions_protected_http import (
    ROOT,
    Case,
    accepted,
    case,
    control,
    target,
)
from tests.test_spec07_actions_slice import configured, install_when_isolated
from tests.test_system_contract import API

__all__ = ["case", "install_when_isolated", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


def setting(name: str, default: int) -> int:
    value = int(environ.get(name, default))
    assert 0 < value <= default, f"{name} 应在 1 到 {default} 之间"
    return value


def seed_ledgers(
    sessions: sessionmaker[Session],
    workspace: int,
    foreign: int,
    profile: dict[str, Any],
    run_id: int,
    *,
    rows: int = 100_000,
) -> None:
    """两个台账各 rows 条，财务可见。额外加入另一部门及另一空间的业务记录。"""
    with sessions.begin() as db:
        source = db.scalars(
            select(Run).where(Run.id == run_id, Run.workspace_id == workspace)
        ).one()
        prior = db.get_one(IngestionBatch, source.source_batch)
        raw = RawWorkspace(db.connection(), workspace)
        columns = tuple(raw.columns(prior.target_table))
        total = rows * 2 + 5
        batch = IngestionBatch(
            workspace_id=workspace,
            source_system=prior.source_system,
            target_table=prior.target_table,
            sheet_name=prior.sheet_name,
            status="completed",
            row_count=total,
        )
        db.add(batch)
        db.flush()

        def originals() -> Iterator[tuple[tuple[str | None, ...], str]]:
            for number in range(1, total + 1):
                owner = source.source_owner if number <= rows * 2 else profile["user_id"]
                department = source.source_department if number <= rows * 2 else profile["dept_id"]
                key = f"SA-S1-LOAD-{number:06d}"
                values = {
                    "sales_order_no": key,
                    "contract_no": source.contract_no,
                    "order_quantity": "35",
                    "order_amount": "200.01",
                    "owner_user_id": str(owner),
                    "department_id": str(department),
                }
                yield tuple(values.get(column) for column in columns), key

        raw.land(prior.target_table, columns, batch.id, prior.source_system, utc_now(), originals())
        args = {
            "run": run_id,
            "batch": batch.id,
            "n": rows,
            "total": total,
            "foreign": foreign,
            "department": profile["dept_id"],
            "owner": profile["user_id"],
        }
        db.execute(
            text("""
            INSERT INTO external_run (
                workspace_id, order_no, contract_no, source_batch, source_position, source_department, source_owner,
                amount, source_version, idempotency_key, intent, mode, control_version, status, version,
                operator_id, authority, created_at
            )
            SELECT CASE WHEN i > :total THEN :foreign ELSE workspace_id END,
                   'SA-S1-LOAD-' || lpad(i::text, 6, '0'), contract_no, :batch, i,
                   CASE WHEN i > :n * 2 THEN :department ELSE source_department END,
                   CASE WHEN i > :n * 2 THEN :owner ELSE source_owner END,
                   200.01, source_version, 'load-' || i, md5('load-' || i), 'controlled', control_version,
                   CASE WHEN i > :n THEN 'compensation' ELSE 'completed' END, 1, operator_id, authority,
                   TIMESTAMPTZ '2026-01-01 00:00:00Z' + make_interval(secs => i)
            FROM external_run JOIN generate_series(1, :total + 2) AS seed(i) ON true
            WHERE id = :run
        """),
            args,
        )
        db.execute(
            text("""
            INSERT INTO external_step (
                run_id, workspace_id, connector_id, connector_version, position, action, external_no,
                status, receipt_no, error, owner_id, attempt
            )
            SELECT r.id, r.workspace_id, s.connector_id, s.connector_version, s.position, s.action,
                   md5('load-' || r.id || '-' || s.position),
                   CASE WHEN r.status = 'compensation' AND s.position = 1 THEN 'unknown' ELSE 'succeeded' END,
                   CASE WHEN r.status = 'compensation' AND s.position = 1 THEN NULL ELSE 'fixture-' || r.id END,
                   CASE WHEN r.status = 'compensation' AND s.position = 1 THEN '外部响应中断' ELSE NULL END,
                   CASE WHEN r.status = 'compensation' AND s.position = 1 THEN r.source_owner ELSE NULL END, 1
            FROM external_run r
            JOIN external_step s ON s.run_id = :run
            WHERE r.source_batch = :batch AND r.order_no LIKE 'SA-S1-LOAD-%'
        """),
            args,
        )
        db.execute(text("ANALYZE external_run"))
        db.execute(text("ANALYZE external_step"))


def percentile(values: list[float], p: float) -> float:
    return sorted(values)[ceil(len(values) * p) - 1]


def test_ac01_postgres_ledger_pages(case: Case) -> None:
    rows = setting("MAKB_SPEC07_ACTION_ROWS", 100_000)
    samples = setting("MAKB_SPEC07_ACTION_SAMPLES", 100)
    _, steps = configured(case)
    chair, finance = case.login("老板"), case.login("财务专员")
    control(case, chair, "replay")
    original = accepted(case.submit(chair, "s1-load-control", steps), 202)
    profile = accepted(case.client.get(f"{API}/auth/me", headers=case.login("销售专员")), 200)
    seed_ledgers(case.app.state.session_factory, case.site, case.foreign, profile, original["id"], rows=rows)
    engine = case.app.state.database_engine
    sql_count = 0

    def before_execute(*_args: Any) -> None:
        nonlocal sql_count
        sql_count += 1

    event.listen(engine, "before_cursor_execute", before_execute)
    over_budget: list[str] = []
    try:
        for route, start, status in (
            ("runs", rows, "completed"),
            ("compensations", rows * 2, "compensation"),
        ):
            for group, offset, keyword in (
                ("首页", 0, ""),
                ("筛选", 0, "SA-S1-LOAD-"),
                ("翻页", rows // 2, ""),
            ):
                elapsed, statements = [], []
                for index in range(samples + 5):
                    sql_count = 0
                    begin = monotonic()
                    result = case.client.get(
                        f"{ROOT}/{route}",
                        headers=finance,
                        params={
                            "q": keyword,
                            "status": status,
                            "limit": 20,
                            "offset": offset,
                        },
                    )
                    duration = monotonic() - begin
                    page = accepted(result, 200)
                    assert page["total"] == rows
                    assert [entry["order_no"] for entry in page["items"]] == [
                        f"SA-S1-LOAD-{number:06d}"
                        for number in range(start - offset, start - min(rows, offset + 20), -1)
                    ]
                    assert all(len(entry["steps"]) == 2 for entry in page["items"])
                    if index >= 5:
                        elapsed.append(duration)
                        statements.append(sql_count)
                p95, p99, worst = percentile(elapsed, 0.95), percentile(elapsed, 0.99), max(elapsed)
                print(
                    f"{route} {group} N={samples} rows={rows} P95={p95:.3f}s P99={p99:.3f}s MAX={worst:.3f}s "
                    f"SQL={min(statements)}..{max(statements)}"
                )
                assert max(statements) <= 35
                if rows == 100_000 and samples == 100 and (p95 > 0.8 or p99 > 0.95 or worst > 1.0):
                    over_budget.append(f"{route} {group} {p95:.3f}/{p99:.3f}/{worst:.3f} 秒")
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
    assert not over_budget, "\n".join(over_budget)
