"""AC-01 原仓证据失效时，七个读取入口和真实提交必须共同拒绝。"""

import csv
from copy import deepcopy
from io import StringIO
from secrets import token_urlsafe
from typing import cast

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace, workspace_namespace
from app.infra.worker_queue import utc_now
from app.modules.external_actions.models import Run, RunEvent, Step
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.catalog import active_mapping_record
from tests.test_spec07_actions_history_isolation import history_refusals
from tests.test_spec07_actions_perf import warehouse_orders
from tests.test_spec07_actions_protected_http import (
    ORDER,
    ROOT,
    Case,
    LoopbackTransport,
    Target,
    accepted,
    bind_external_http,
    case,
    control,
    target,
)
from tests.test_spec07_actions_protected_ledger import MAPPINGS
from tests.test_spec07_actions_slice import configured, install_when_isolated
from tests.test_spec07_ledger_integrity import current_draft, retire_layout
from tests.test_system_contract import API, OpenClient, PublicResponse, admin_token, headers

__all__ = ["case", "install_when_isolated", "target"]
pytestmark = pytest.mark.slow


def actions(ledger: Case):
    with ledger.app.state.session_factory() as db:
        return [db.scalar(sa.select(sa.func.count()).select_from(model)) for model in (Run, Step, RunEvent)]


def assert_refused(ledger: Case, run_id: int, second, chair, finance) -> None:
    detail = f"{ROOT}/runs/{run_id}"
    global_history = f"{API}/workspaces/{ledger.site}/history"
    with ledger.app.state.session_factory() as db:
        event = db.scalars(sa.select(RunEvent.id).where(RunEvent.run_id == run_id)).one()
        step = db.scalars(sa.select(Step.id).where(Step.run_id == run_id)).one()
    urls = [f"{ROOT}/runs?q={ORDER}", f"{ROOT}/compensations", detail, f"{detail}/history",
            f"{detail}/history/{event}", f"{global_history}?kind=external_run&q={ORDER}",
            f"{global_history}?kind=external_run_event&q={ORDER}"]
    before, sent = actions(ledger), len(ledger.target.calls)
    responses: list[PublicResponse] = [ledger.client.get(url, headers=finance) for url in urls]
    responses.append(ledger.submit(chair, "refused-source", second))
    responses.append(ledger.client.post(
        f"{detail}/recover", headers=chair, json={"version": 1, "steps": second},
    ))
    responses.append(ledger.client.post(
        f"{detail}/steps/{step}/reconcile", headers=finance, json={"version": 1, "action": "check"},
    ))
    statuses = [r.status_code for r in responses]
    print(f"read x7 + submit/recover/check={statuses}, counts={before}->{actions(ledger)}")
    assert statuses == [503] * len(responses)
    assert all(r.json() == {"detail": "暂时无法读取落仓台账，请稍后重试"} for r in responses)
    assert actions(ledger) == before and len(ledger.target.calls) == sent
    ledger.no_dispatch()
    audit = history_refusals(ledger)
    assert len(audit) == len(responses)
    assert all(row["resource_id"] is None for row in audit)
    assert ORDER not in str(audit) and "raw_sales_orders" not in str(audit)


def healthy(ledger: Case):
    _, steps = configured(ledger)
    chair, finance = ledger.login("老板"), ledger.login("财务专员")
    control(ledger, chair, "replay")
    run_id = accepted(ledger.submit(chair, "baseline", steps[:1]), 202)["id"]
    assert ledger.read(run_id, finance)["order_no"] == ORDER
    with ledger.app.state.session_factory() as db:
        batch = db.get_one(Run, run_id).source_batch
    return run_id, batch, steps[1:], chair, finance


@pytest.mark.system_postgres
@pytest.mark.parametrize("name", ["raw_sales_orders", "raw_Sales_Orders"])
def test_uploaded_spelling_preserves_order_and_registration_lock(case: Case, name: str) -> None:
    original, _, steps, chair, finance = healthy(case)
    sessions = case.app.state.session_factory
    order = "HX-SALE-SPELLING"
    with sessions() as db:
        run = db.get_one(Run, original)
        payload = (
            "sales_order_no,contract_no,order_quantity,order_amount,department_id,owner_user_id\n"
            f"{order},{run.contract_no},35,200.01,{run.source_department},{run.source_owner}\n"
        )
    upload = accepted(case.client.post(
        f"{API}/ingestion/uploads", headers=case.fde,
        data={"target_table": name, "source_system": "fixture-erp", "doc_no_column": "sales_order_no"},
        files={"file": ("order.csv", payload.encode(), "text/csv")},
    ), 201)
    batch = upload["batch_id"]
    with sessions() as db:
        assert db.get_one(IngestionBatch, batch).target_table == name
        raw = RawWorkspace(db.connection(), case.site)
        assert batch in raw.batch_receipts("raw_sales_orders", {batch: 1})
    engine = case.app.state.database_engine
    locks: list[str] = []

    def check_registration(conn, cursor, statement, *_args):
        if locks or "count(distinct " not in statement.lower() or '"raw_sales_orders"' not in statement:
            return
        with engine.begin() as writer:
            pid = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            if not writer.scalar(sa.text("""
                SELECT EXISTS (SELECT FROM pg_locks WHERE pid=:pid AND granted AND mode='ShareLock'
                    AND relation=to_regclass(:relation))
            """), {"pid": pid, "relation": f"{workspace_namespace(case.site)}.raw_sales_orders"}):
                return
            try:
                with writer.begin_nested():
                    writer.execute(sa.select(IngestionBatch.id).where(
                        IngestionBatch.id == batch,
                    ).with_for_update(nowait=True)).scalar_one()
            except OperationalError as error:
                assert getattr(error.orig, "sqlstate", None) == "55P03"
                locks.append("locked")
            else:
                locks.append("unlocked")

    event.listen(engine, "after_cursor_execute", check_registration)
    try:
        submitted = case.submit(chair, "spelling", steps[:1], order=order)
    finally:
        event.remove(engine, "after_cursor_execute", check_registration)
    run_id = accepted(submitted, 202)["id"]
    with sessions() as db:
        assert db.get_one(Run, run_id).source_batch == batch
        event_id = db.scalars(sa.select(RunEvent.id).where(RunEvent.run_id == run_id)).one()
    detail = f"{ROOT}/runs/{run_id}"
    history = f"{API}/workspaces/{case.site}/history"
    paths = [f"{ROOT}/runs?q={order}", f"{ROOT}/compensations?q={order}", detail, f"{detail}/history",
             f"{detail}/history/{event_id}", f"{history}?kind=external_run&q={order}",
             f"{history}?kind=external_run_event&q={order}"]
    reads = [case.client.get(path, headers=finance) for path in paths]
    statuses = [r.status_code for r in reads]
    print(f"uploaded={name} submit={submitted.status_code} locks={locks} seven reads={statuses}")
    assert statuses == [200] * 7 and locks == ["locked"]
    assert [page.json()["total"] for page in reads[:2]] == [1, 0]
    assert reads[2].json()["order_no"] == order
    assert not history_refusals(case)
    case.no_dispatch()


@pytest.mark.system_postgres
def test_exact_published_batch_moves_scope_without_reassigning_an_old_run(case: Case) -> None:
    original, prior, steps, chair, finance = healthy(case)
    sessions = case.app.state.session_factory
    data = StringIO()
    writer = csv.writer(data)
    with sessions() as db:
        raw = RawWorkspace(db.connection(), case.site)
        columns = raw.columns("raw_sales_orders")
        writer.writerow(columns)
        writer.writerows(raw.rows("raw_sales_orders", columns, [prior]))
        old = db.get_one(Run, original).source_mapping_id
    batch = accepted(case.client.post(
        f"{API}/ingestion/uploads", headers=case.fde,
        data={"target_table": "raw_SALES_ORDERS", "source_system": "other-erp", "doc_no_column": "sales_order_no"},
        files={"file": ("replacement.csv", data.getvalue().encode(), "text/csv")},
    ), 201)["batch_id"]
    draft = current_draft(case)
    sale = next(item for item in draft["bindings"] if item["object"] == "sales_orders")
    sale["source"]["batch_id"] = batch
    accepted(case.client.post(MAPPINGS, headers=case.fde, json=draft), 201)
    assert case.client.get(f"{ROOT}/runs/{original}", headers=finance).status_code == 404
    new = accepted(case.submit(chair, "current-only", steps[:1]), 202)["id"]
    with sessions() as db:
        previous, current = db.get_one(Run, original), db.get_one(Run, new)
        assert (previous.source_mapping_id, previous.source_batch) == (old, prior)
        assert current.source_mapping_id != old and current.source_batch == batch != prior
    page = case.client.get(f"{ROOT}/runs?q={ORDER}", headers=finance)
    print(f"published old={prior} new={batch} old_detail=404 page={page.status_code}")
    result = accepted(page, 200)
    assert result["total"] == 1 and [item["id"] for item in result["items"]] == [new]
    assert case.read(new, finance)["order_no"] == ORDER
    assert not history_refusals(case)


@pytest.mark.sqlite_slow
@pytest.mark.parametrize("drift", [
    "RENAME COLUMN contract_no TO obsolete_contract", "DROP COLUMN contract_no", "missing_layout_header",
])
def test_sqlite_missing_contract_column(
    drift: str, open_client: OpenClient, isolated_env: dict[str, str],
    target: Target, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make_url(isolated_env["DATABASE_URL"]).get_backend_name() == "sqlite"
    bind_external_http(target, monkeypatch)
    with open_client() as client:
        app = cast(FastAPI, client.app)
        admin = admin_token(client, isolated_env)
        password = token_urlsafe(24)
        demo = accepted(client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(admin),
            json={"code": "ledger-columns", "initial_passwords": dict.fromkeys(
                ("chair", "finance-clerk"), password,
            )},
        ), 201)
        workspace = demo["workspace"]["id"]
        ledger = Case(client, app, target, workspace, headers(admin, workspace),
                      {account["role"]: account for account in demo["accounts"]}, password, workspace)
        app.state.external_transport = LoopbackTransport()
        run_id, _, second, chair, finance = healthy(ledger)
        with app.state.session_factory.begin() as db:
            if drift == "missing_layout_header":
                catalog = RawWorkspace(db.connection(), workspace).catalog
                db.execute(catalog.update().where(catalog.c.logical_key == "raw_sales_orders").values(
                    fields={"logical_columns": ["contract_no"]},
                ))
            else:
                db.execute(sa.text(f"ALTER TABLE {workspace_namespace(workspace)}__raw_sales_orders {drift}"))
        assert_refused(ledger, run_id, second, chair, finance)


@pytest.mark.system_postgres
@pytest.mark.parametrize("fault", ["failed", "count", "misfiled"])
def test_registration_and_receipt_agree_on_read_and_write(case: Case, fault: str) -> None:
    run_id, batch, second, chair, finance = healthy(case)
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        receipt = raw.receipts
        original = db.execute(sa.select(receipt).where(receipt.c.batch_id == batch)).one()
        if fault == "failed":
            db.get_one(IngestionBatch, batch).status = "failed"
        else:
            values = ({"row_count": original.row_count + 1} if fault == "count" else
                      {"fields": {"physical": "raw_elsewhere", "columns": list(raw.columns("raw_sales_orders"))}})
            db.execute(receipt.update().where(receipt.c.batch_id == batch).values(**values))
    assert_refused(case, run_id, second, chair, finance)
    with sessions.begin() as db:
        db.get_one(IngestionBatch, batch).status = "completed"
        db.execute(receipt.update().where(receipt.c.batch_id == batch).values(
            fields=original.fields, row_count=original.row_count,
        ))
    assert case.read(run_id, finance)["order_no"] == ORDER
    accepted(case.submit(chair, "refused-source", second), 202)


@pytest.mark.system_postgres
def test_failed_zero_receipt_with_actual_rows_is_not_an_empty_layout(case: Case) -> None:
    run_id, _, second, chair, finance = healthy(case)
    with case.app.state.session_factory.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        batch = IngestionBatch(workspace_id=case.site, source_system="failed-load",
                               target_table="raw_sales_orders", status="failed", row_count=0)
        db.add(batch)
        db.flush()
        fields = raw.columns(batch.target_table)
        raw.land(batch.target_table, fields, batch.id, batch.source_system, utc_now(), [
            (tuple("unexpected" for _ in fields), "unexpected"),
        ])
        db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch.id).values(row_count=0))
    assert_refused(case, run_id, second, chair, finance)


@pytest.mark.system_postgres
def test_exact_sheet_registration_drift(case: Case) -> None:
    run_id, batch, second, chair, finance = healthy(case)
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        mapping = active_mapping_record(db, case.site)
        assert mapping
        draft = deepcopy(mapping.draft)
        bindings = draft["bindings"]
        assert isinstance(bindings, list)
        sale = next(b for b in bindings if b["object"] == "sales_orders")
        sale["source"].update(batch_id=batch, sheet_name="订单")
        mapping.draft = draft
        db.get_one(IngestionBatch, batch).sheet_name = "订单"
    assert case.read(run_id, finance)["order_no"] == ORDER
    with sessions.begin() as db:
        db.get_one(IngestionBatch, batch).sheet_name = "其他"
    assert_refused(case, run_id, second, chair, finance)
    with sessions.begin() as db:
        db.get_one(IngestionBatch, batch).sheet_name = "订单"
    assert case.read(run_id, finance)["order_no"] == ORDER


@pytest.mark.system_postgres
@pytest.mark.parametrize("proof", [2, 3])
def test_committed_correction_or_locked_receipt_before_scan(case: Case, proof: int) -> None:
    _, batch, second, chair, _ = healthy(case)
    engine = case.app.state.database_engine
    before, sent = actions(case), len(case.target.calls)
    changes: list[str] = []
    proofs = 0

    def change(conn, cursor, statement, *_args):
        nonlocal proofs
        if "count(distinct " not in statement.lower() or '"raw_sales_orders"' not in statement:
            return
        proofs += 1
        if proofs != proof:
            return
        with case.app.state.session_factory.begin() as db:
            receipt = RawWorkspace(db.connection(), case.site).receipts
            pid = conn.exec_driver_sql("select pg_backend_pid()").scalar_one()
            locked = db.scalar(sa.text("""
                SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid=:pid AND granted
                AND relation=to_regclass(:name) AND mode='RowShareLock')
            """), {"pid": pid, "name": receipt.fullname})
            print(f"proof={proof} reader={pid} writer={db.scalar(sa.text('select pg_backend_pid()'))} "
                  f"receipt_row_share={locked}")
            try:
                with db.begin_nested():
                    db.execute(sa.select(receipt.c.batch_id).where(
                        receipt.c.batch_id == batch,
                    ).with_for_update(nowait=True)).one()
            except OperationalError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "55P03" and locked
                changes.append("locked")
                return
            assert db.execute(receipt.update().where(receipt.c.batch_id == batch).values(
                row_count=receipt.c.row_count + 1,
            )).rowcount == 1
        changes.append("committed")

    event.listen(engine, "after_cursor_execute", change)
    try:
        response = case.submit(chair, "late-change", second)
    finally:
        event.remove(engine, "after_cursor_execute", change)
    print(f"proof={proof} change={changes} response={response.status_code}")
    assert len(case.target.calls) == sent
    case.no_dispatch()
    if changes == ["committed"]:
        assert response.status_code == 503 and actions(case) == before
        assert len(history_refusals(case)) == 1
    else:
        assert changes == ["locked"] and response.status_code == 202
        assert actions(case) == [n + 1 for n in before]
        assert not history_refusals(case)


@pytest.mark.system_postgres
@pytest.mark.parametrize("fault", ["retired", "wrong_table", "invalid_mapping"])
def test_same_source_after_republication(case: Case, fault: str) -> None:
    run_id, batch, second, chair, finance = healthy(case)
    sessions = case.app.state.session_factory
    draft = current_draft(case)
    sale = next(b for b in draft["bindings"] if b["object"] == "sales_orders")
    assert sale["source"]["table_name"] == "raw_sales_orders" and not sale["source"].get("batch_id")
    accepted(case.client.post(MAPPINGS, headers=case.fde, json=draft), 201)
    assert case.read(run_id, finance)["order_no"] == ORDER
    with sessions.begin() as db:
        active = active_mapping_record(db, case.site)
        assert active and active.id != db.get_one(Run, run_id).source_mapping_id
        original = deepcopy(active.draft)
        receipts = RawWorkspace(db.connection(), case.site).receipts
        row = db.execute(sa.select(receipts).where(receipts.c.batch_id == batch)).mappings().one()
        if fault in {"retired", "wrong_table"}:
            item = db.get_one(IngestionBatch, batch)
            if fault == "retired":
                item.status = "failed"
            else:
                assert item.status == "completed" and item.target_table == "raw_sales_orders"
                item.target_table = "raw_elsewhere"
            assert db.execute(receipts.delete().where(receipts.c.batch_id == batch)).rowcount == 1
        else:
            active.draft = {**original, "enabled_paths": ["unknown_path"]}
    assert_refused(case, run_id, second, chair, finance)
    with sessions.begin() as db:
        if fault in {"retired", "wrong_table"}:
            item = db.get_one(IngestionBatch, batch)
            item.status = "completed"
            item.target_table = "raw_sales_orders"
            db.execute(receipts.insert(), dict(row))
        else:
            restored = active_mapping_record(db, case.site)
            assert restored
            restored.draft = original
    assert case.read(run_id, finance)["order_no"] == ORDER


@pytest.mark.system_postgres
@pytest.mark.parametrize(("proof", "past"), [(1, False), (3, False), (1, True)])
def test_other_row_at_final_proof(case: Case, proof: int, past: bool) -> None:
    run_id, batch, second, chair, _ = healthy(case)
    engine = case.app.state.database_engine
    with case.app.state.session_factory() as db:
        run = db.get_one(Run, run_id)
        orders = warehouse_orders(db, run)
        pos = orders.c[ROW_NUMBER.value]
        other = db.scalar(sa.select(pos).where(orders.c.ingest_batch_id == batch, pos != run.source_position))
        assert other is not None
    cutoff = utc_now()
    if past:
        retire_layout(case, restore=False)
        # 同号的新单属于另一原始批次。旧动作从现行台账退出，旧时点事实仍可回放。
        assert case.client.get(f"{ROOT}/runs/{run_id}", headers=chair).status_code == 404
        assert accepted(case.client.get(f"{ROOT}/runs", headers=chair), 200)["total"] == 0
        assert not history_refusals(case)
    before, sent = actions(case), len(case.target.calls)
    changes: list[str] = []
    proofs = 0

    def change(conn, cursor, statement, *_args):
        nonlocal proofs
        if "count(distinct " not in statement.lower() or '"raw_sales_orders"' not in statement:
            return
        proofs += 1
        if proofs != proof:
            return
        with engine.begin() as writer:
            pid = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            other_pid = writer.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            assert pid != other_pid
            modes = writer.scalars(sa.text("""
                SELECT mode FROM pg_locks WHERE pid=:pid AND granted AND relation=to_regclass(:name)
            """), {"pid": pid, "name": orders.fullname}).all()
            print(f"proof={proof} reader={pid} writer={other_pid} orders={modes}")
            try:
                with writer.begin_nested():
                    relation = writer.dialect.identifier_preparer.format_table(orders)
                    writer.exec_driver_sql(f"LOCK TABLE {relation} IN ROW EXCLUSIVE MODE NOWAIT")
                    assert writer.execute(orders.delete().where(
                        orders.c.ingest_batch_id == batch, pos == other,
                    )).rowcount == 1
            except OperationalError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "55P03" and "ShareLock" in modes
                changes.append("locked")
                return
        changes.append("committed")

    event.listen(engine, "after_cursor_execute", change)
    try:
        response = case.client.post(f"{ROOT}/runs", headers=chair, json={
            "order_no": ORDER, "idempotency_key": "peer-change", "steps": second,
            "as_of": cutoff.isoformat(),
        }) if past else case.submit(chair, "peer-change", second)
    finally:
        event.remove(engine, "after_cursor_execute", change)
    print(f"proof={proof} other row={changes} submit={response.status_code} counts={before}->{actions(case)}")
    assert len(case.target.calls) == sent
    case.no_dispatch()
    if past:
        assert accepted(response, 202)["evaluation"]["facts"]["batch_id"] == batch
    if proof == 1 and not past:
        assert changes == ["committed"] and response.status_code == 503
        assert actions(case) == before and len(history_refusals(case)) == 1
    else:
        assert changes == ["locked"] and response.status_code == 202
        assert actions(case) == [n + 1 for n in before] and not history_refusals(case)


@pytest.mark.system_postgres
def test_receipt_changed_after_business_reservation(case: Case) -> None:
    _, batch, second, chair, _ = healthy(case)
    engine = case.app.state.database_engine
    before, sent = actions(case), len(case.target.calls)
    changed = []

    def change_receipt(conn, cursor, statement, *_args):
        if changed or "pg_advisory_xact_lock" not in statement.lower():
            return
        changed.append(True)
        with case.app.state.session_factory.begin() as db:
            receipt = RawWorkspace(db.connection(), case.site).receipts
            assert db.execute(receipt.update().where(receipt.c.batch_id == batch).values(
                row_count=receipt.c.row_count + 1,
            )).rowcount == 1

    event.listen(engine, "after_cursor_execute", change_receipt)
    try:
        response = case.submit(chair, "changed-after-lock", second)
    finally:
        event.remove(engine, "after_cursor_execute", change_receipt)
    print(f"concurrent receipt change={len(changed)} submit={response.status_code}")
    assert changed == [True] and response.status_code == 503
    assert actions(case) == before and len(case.target.calls) == sent
    case.no_dispatch()
    audit = history_refusals(case)
    assert len(audit) == 1 and audit[0]["resource_id"] is None
