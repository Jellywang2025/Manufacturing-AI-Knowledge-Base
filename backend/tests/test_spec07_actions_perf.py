"""十万真落仓原单与动作/补偿分页采样入口。"""

from collections.abc import Iterator
from math import ceil, isfinite
from os import environ
from re import fullmatch
from time import monotonic
from typing import Any

import pytest
from sqlalchemy import MetaData, Table, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace, workspace_namespace
from app.infra.worker_queue import utc_now
from app.modules.external_actions.models import Run, Step
from app.modules.ingestion.models import IngestionBatch
from tests.spec07_ledger_locks import during_read
from tests.spec07_samples import SAMPLES, WARM
from tests.test_spec07_actions_protected_http import (
    ROOT,
    Case,
    accepted,
    case,
    control,
    target,
)
from tests.test_spec07_actions_slice import configured, install_when_isolated
from tests.test_system_contract import API, PublicResponse

__all__ = ["case", "install_when_isolated", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]
LEDGER_BUDGET = (2.000, 3.000, 5.000)
LEDGER_SQL_LIMIT = 35


def assert_ledger_headers(response: PublicResponse) -> tuple[int, float]:
    headers = response.headers
    assert headers.get("X-Ledger-Source") == "warehouse"
    count = headers.get("X-Ledger-Sql-Count", "")
    assert fullmatch(r"[0-9]+", count) and 0 < int(count) <= LEDGER_SQL_LIMIT
    metrics = [value for value in headers.get("Server-Timing", "").split(",")
               if value.split(";", 1)[0].strip() == "ledger"]
    assert len(metrics) == 1
    duration = fullmatch(r"\s*ledger\s*;\s*dur=([0-9]+(?:\.[0-9]+)?)\s*", metrics[0])
    assert duration is not None
    milliseconds = float(duration[1])
    assert isfinite(milliseconds)
    return int(count), milliseconds


def warehouse_orders(db: Session, run: Run) -> Table:
    batch = db.get_one(IngestionBatch, run.source_batch)
    raw = RawWorkspace(db.connection(), run.workspace_id)
    receipt = raw.batch_receipts(batch.target_table, {batch.id: batch.row_count})[batch.id]
    assert receipt.physical is not None
    return Table(receipt.physical, MetaData(), schema=raw.schema, autoload_with=db.connection())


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
    costs: dict[str, float] | None = None,
    extra_owner_column: str | None = None,
) -> None:
    """两个台账各 rows 条，财务可见。额外加入另一部门及另一空间的业务记录。"""
    with sessions.begin() as db:
        source = db.scalars(
            select(Run).where(Run.id == run_id, Run.workspace_id == workspace)
        ).one()
        prior = db.get_one(IngestionBatch, source.source_batch)
        assert source.status == "replayed" and prior.status == "completed" and prior.workspace_id == workspace
        positions = db.scalars(
            select(Step.position).where(Step.run_id == source.id, Step.workspace_id == workspace).order_by(Step.position)
        ).all()
        assert list(positions) in ([0], [0, 1])
        raw = RawWorkspace(db.connection(), workspace)
        assert prior.id in raw.batch_receipts(prior.target_table, {prior.id: prior.row_count})
        columns = tuple(raw.columns(prior.target_table))
        if extra_owner_column is not None:
            columns += (extra_owner_column,)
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
                if extra_owner_column is not None:
                    values[extra_owner_column] = str(owner)
                yield tuple(values.get(column) for column in columns), key

        started = monotonic()
        raw.land(prior.target_table, columns, batch.id, prior.source_system, utc_now(), originals())
        if costs is not None:
            costs["land_seconds"] = monotonic() - started
        assert batch.id in raw.batch_receipts(prior.target_table, {batch.id: total})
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


@pytest.mark.parametrize("route", ["runs", "compensations"])
@pytest.mark.parametrize("offset", [0, 4])
@pytest.mark.parametrize("change", ["action-status", "warehouse-owner"])
def test_ac01_ledger_snapshot_includes_empty_total_and_ordered_steps(
    case: Case, route: str, offset: int, change: str,
) -> None:
    """另一事务更正动作或原单。整页仍须来自同一快照，下次请求立即看到已提交变更。"""
    _, steps = configured(case)
    chair, finance, sales = (case.login(role) for role in ("老板", "财务专员", "销售专员"))
    control(case, chair, "replay")
    original = accepted(case.submit(chair, "snapshot-control", steps), 202)
    profile = accepted(case.client.get(f"{API}/auth/me", headers=sales), 200)
    # 双账各有四笔同一时间记录，覆盖两页、末页之外和并发变更。
    sessions = case.app.state.session_factory
    seed_ledgers(sessions, case.site, case.foreign, profile, original["id"], rows=4)
    engine = case.app.state.database_engine
    schema = workspace_namespace(case.site)
    with engine.begin() as writer:
        writer.execute(text("""
            UPDATE external_run SET created_at = TIMESTAMPTZ '2026-01-01 00:00:00Z'
            WHERE workspace_id = :ws AND status IN ('completed', 'compensation')
        """), {"ws": case.site})

    def page(start: int, keyword: str = "", *, ledger: str = route):
        response = case.client.get(f"{ROOT}/{ledger}", headers=finance, params={
            "status": "completed" if ledger == "runs" else "compensation",
            "q": keyword, "limit": 2, "offset": start,
        })
        result = accepted(response, 200)
        assert_ledger_headers(response)
        return result

    first, second = page(0), page(2)
    assert page(0) == first
    assert page(2) == second
    assert first["total"] == second["total"] == 4
    entries = first["items"] + second["items"]
    ids = [entry["id"] for entry in entries]
    assert len(set(ids)) == 4 and ids == sorted(ids, reverse=True)
    assert all(len(entry["steps"]) == 2 for entry in entries)
    number = entries[0]["order_no"]
    assert page(0, number)["items"] == entries[:1]
    assert page(0, "%")["total"] == 0
    other = "compensations" if route == "runs" else "runs"
    initial_other = page(0, ledger=other)
    assert initial_other["total"] == 4
    assert page(0, ledger=other) == initial_other
    expected = first if offset == 0 else {"items": [], "total": 4, "limit": 2, "offset": offset}
    assert page(offset) == expected
    with sessions.begin() as db:
        run = db.get_one(Run, ids[0])
        assert run.workspace_id == case.site and run.order_no == number
        assert run.source_owner is not None and run.source_owner != profile["user_id"]
        raw = warehouse_orders(db, run)
        batch, position = run.source_batch, run.source_position

    status = "compensation" if other == "compensations" else "completed"
    receipt = f"fixture-{ids[0]}"
    last_step = ("unknown", None) if status == "compensation" else ("succeeded", receipt)

    def reconcile(writer):
        if change == "warehouse-owner":
            return writer.execute(raw.update().where(
                raw.c.ingest_batch_id == batch,
                raw.c[ROW_NUMBER.value] == position,
                raw.c.sales_order_no == number,
            ).values(owner_user_id=str(profile["user_id"]))).rowcount
        updated = writer.execute(text("""
            UPDATE external_run SET status = :status, version = version + 1
            WHERE id = :run AND workspace_id = :ws
        """), {"status": status, "run": ids[0], "ws": case.site})
        assert writer.execute(text("""
            UPDATE external_step SET status = :status, receipt_no = :receipt
            WHERE run_id = :run AND workspace_id = :ws AND position = 1
        """), {"status": last_step[0], "receipt": last_step[1], "run": ids[0], "ws": case.site}).rowcount == 1
        return updated.rowcount

    with during_read(engine, schema, reconcile, physical=raw.name, before_page=True):
        observed = page(offset)
    assert observed == expected
    assert page(offset) == {**expected, "total": 3, "items": entries[1:3] if offset == 0 else []}
    assert page(0) == {**first, "total": 3, "items": entries[1:3]}
    assert page(0, number)["total"] == 0
    if change == "action-status":
        assert page(0, ledger=other)["total"] == 5
        item, = page(0, number, ledger=other)["items"]
        assert item["id"] == ids[0] and item["status"] == status
        assert [step["action"] for step in item["steps"]] == ["bitable_write", "kingdee_draft"]
        assert [(step["status"], step["receipt_no"]) for step in item["steps"]] == [
            ("succeeded", receipt), last_step,
        ]
    else:
        assert page(0, ledger=other) == initial_other

    # 原单物理行指向同部门的另一单、同原单归在另一空间，均不得进入总数或取页。
    with engine.begin() as writer:
        writer.execute(text("UPDATE external_run SET source_position = 1 WHERE id = :id"), {"id": ids[1]})
        writer.execute(
            text("UPDATE external_run SET workspace_id = :ws WHERE id = :id"),
            {"ws": case.foreign, "id": ids[2]},
        )
    remaining = page(0)
    assert remaining["total"] == 1 and remaining["items"] == entries[-1:]
    assert page(0, entries[1]["order_no"])["total"] == 0
    assert page(0, entries[2]["order_no"])["total"] == 0


def test_ac01_postgres_ledger_pages(case: Case) -> None:
    rows = setting("MAKB_SPEC07_ACTION_ROWS", 100_000)
    samples = setting("MAKB_SPEC07_ACTION_SAMPLES", SAMPLES)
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
    try:
        for route, start, status in (
            ("runs", rows, "completed"),
            ("compensations", rows * 2, "compensation"),
        ):
            for group, offset, keyword in (
                ("首页", 0, ""),
                ("翻页", rows // 2, ""),
                ("筛选", 0, "SA-S1-LOAD-"),
            ):
                elapsed, statements, main_statements = [], [], []
                for index in range(samples + WARM):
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
                    page = accepted(result, 200)
                    duration = monotonic() - begin
                    assert duration <= LEDGER_BUDGET[2], (route, group, index, duration)
                    reported_sql, _ = assert_ledger_headers(result)
                    assert sql_count <= LEDGER_SQL_LIMIT, (route, group, index, sql_count)
                    assert (page["total"], page["limit"], page["offset"]) == (rows, 20, offset)
                    assert [entry["order_no"] for entry in page["items"]] == [
                        f"SA-S1-LOAD-{number:06d}"
                        for number in range(start - offset, start - min(rows, offset + 20), -1)
                    ]
                    for entry in page["items"]:
                        assert entry["status"] == status
                        assert [step["action"] for step in entry["steps"]] == ["bitable_write", "kingdee_draft"]
                        receipt = f"fixture-{entry['id']}"
                        assert [(step["status"], step["receipt_no"]) for step in entry["steps"]] == [
                            ("succeeded", receipt),
                            ("succeeded", receipt) if route == "runs" else ("unknown", None),
                        ]
                    if index >= WARM:
                        elapsed.append(duration)
                        statements.append(sql_count)
                        main_statements.append(reported_sql)
                assert len(elapsed) == len(statements) == len(main_statements) == samples
                p95, p99, worst = percentile(elapsed, 0.95), percentile(elapsed, 0.99), max(elapsed)
                print(
                    f"{route} {group} N={samples} rows={rows} P95={p95:.3f}s P99={p99:.3f}s MAX={worst:.3f}s "
                    f"SQL={min(statements)}..{max(statements)} "
                    f"ledger_sql={min(main_statements)}..{max(main_statements)}"
                )
                if rows == 100_000 and samples == SAMPLES:
                    assert all(value <= bound for value, bound in zip(
                        (p95, p99, worst), LEDGER_BUDGET, strict=True,
                    )), (route, group, p95, p99, worst)
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
