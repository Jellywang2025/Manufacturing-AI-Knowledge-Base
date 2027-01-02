"""从财务列表、审计页与原仓写入观察台账完整性。"""

from copy import deepcopy

import pytest
import sqlalchemy as sa
from sqlalchemy import event as sql_event
from sqlalchemy.exc import SQLAlchemyError

from app.infra.raw_warehouse import ROW_NUMBER, RawWorkspace, workspace_namespace
from app.infra.worker_queue import Task, utc_now
from app.modules.external_actions.models import Run, RunEvent
from app.modules.ingestion.models import IngestionBatch
from app.modules.ontology.catalog import active_mapping_record
from tests.spec07_ledger_locks import during_read
from tests.test_spec07_actions_perf import seed_ledgers, warehouse_orders
from tests.test_spec07_actions_protected_http import ROOT, Case, accepted, case, control, target
from tests.test_spec07_actions_protected_ledger import MAPPINGS
from tests.test_spec07_actions_slice import configured, install_when_isolated
from tests.test_system_contract import API, AUDIT_LOGS

__all__ = ["case", "install_when_isolated", "target"]
pytestmark = [pytest.mark.slow, pytest.mark.system_postgres]


def seed_finance(case: Case, *, extra_owner_column: str | None = None) -> dict[str, str]:
    _, steps = configured(case)
    chair = case.login("老板")
    control(case, chair, "replay")
    original = accepted(case.submit(chair, "ledger-integrity", steps), 202)
    sales = accepted(case.client.get(f"{API}/auth/me", headers=case.login("销售专员")), 200)
    seed_ledgers(
        case.app.state.session_factory, case.site, case.foreign, sales, original["id"],
        rows=2, extra_owner_column=extra_owner_column,
    )
    return case.login("财务专员")


@pytest.fixture
def finance(case: Case) -> dict[str, str]:
    return seed_finance(case)


def load_id(db, workspace: int) -> int:
    return db.scalars(sa.select(Run.source_batch).where(
        Run.order_no == "SA-S1-LOAD-000001", Run.workspace_id == workspace,
    )).one()


def current_draft(case: Case):
    response = case.client.get(MAPPINGS, headers=case.fde)
    assert response.status_code == 200
    latest = max(response.json(), key=lambda row: row["id"])
    return accepted(case.client.get(f"{MAPPINGS}/{latest['id']}", headers=case.fde), 200)["draft"]


def test_read_between_copy_and_receipt(case: Case, finance) -> None:
    sessions = case.app.state.session_factory
    schema = workspace_namespace(case.site)
    path = f"{ROOT}/runs?q=SA-S1-LOAD-"
    before = accepted(case.client.get(path, headers=finance), 200)
    assert before["total"] == 4
    observed = []

    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        columns = raw.columns("raw_sales_orders")
        batch = IngestionBatch(workspace_id=case.site, target_table="raw_sales_orders",
                               source_system="interleave", status="completed", row_count=1)
        db.add(batch)
        db.flush()
        batch_id = batch.id

        def copied(conn, _cursor, sql, *_args):
            if not sql.lower().startswith("insert into") or "__raw_batches" not in sql:
                return
            locks = conn.execute(sa.text("""
                SELECT mode FROM pg_locks WHERE pid=pg_backend_pid()
                AND relation=to_regclass(:physical) AND granted
            """), {"physical": f"{schema}.raw_sales_orders"}).scalars().all()
            print(f"COPY before receipt writer locks={locks}")
            assert "RowExclusiveLock" in locks
            observed.append(accepted(case.client.get(path, headers=finance), 200))

        connection = db.connection()
        sql_event.listen(connection, "before_cursor_execute", copied)
        try:
            assert raw.land_records(batch.target_table, columns, batch.id, [
                (batch.source_system, "COPY-OK", utc_now(), tuple("COPY-OK" for _ in columns)),
            ]) == 1
        finally:
            sql_event.remove(connection, "before_cursor_execute", copied)
    assert observed == [before]
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        assert raw.verify_batch_rows("raw_sales_orders", {batch_id: 1}) == {batch_id: "raw_sales_orders"}
    assert accepted(case.client.get(path, headers=finance), 200) == before


@pytest.mark.parametrize("route", ["runs", "compensations"])
@pytest.mark.parametrize("new_mapping", [True, False], ids=["new-mapping", "new-layout"])
def test_concurrent_correction_after_mapping_change(case: Case, route: str, new_mapping: bool) -> None:
    engine = case.app.state.database_engine
    sessions = case.app.state.session_factory
    schema = workspace_namespace(case.site)
    alternate_owner = "snapshot_owner_user_id"
    finance = seed_finance(case, extra_owner_column=alternate_owner)
    number = "SA-S1-LOAD-000004"
    with sessions.begin() as db:
        run = db.scalars(sa.select(Run).where(Run.workspace_id == case.site, Run.order_no == number)).one()
        relation = warehouse_orders(db, run)
        assert relation.name != "raw_sales_orders" and alternate_owner in relation.c
        run_id, batch, position = run.id, run.source_batch, run.source_position
        assert run.source_owner is not None

    def page():
        response = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": "SA-S1-LOAD-"})
        result = accepted(response, 200)
        assert response.headers["X-Ledger-Source"] == "warehouse"
        return result

    # 两个负责人字段起初相同。换版后只更正生效映射正在使用的字段。
    before = page()
    assert before["total"] == (4 if route == "runs" else 2)
    (affected,) = (item for item in before["items"] if item["id"] == run_id)
    assert affected["order_no"] == number
    original = current_draft(case) if new_mapping else None
    if original is not None:
        draft = deepcopy(original)
        sale = next(item for item in draft["bindings"] if item["object"] == "sales_orders")
        assert sale["fields"]["owner_user_id"] == "owner_user_id"
        sale["fields"]["owner_user_id"] = alternate_owner
        accepted(case.client.post(MAPPINGS, headers=case.fde, json=draft), 201)
        assert current_draft(case) == draft and page() == before

    field = relation.c[alternate_owner if new_mapping else "owner_user_id"]

    def correct(writer):
        return writer.execute(relation.update().where(
            relation.c.ingest_batch_id == batch,
            relation.c[ROW_NUMBER.value] == position,
            relation.c.sales_order_no == number,
            field.is_not(None),
        ).values({field: None})).rowcount

    with during_read(engine, schema, correct, physical=relation.name, before_page=True):
        observed = page()
    assert observed == before
    assert page() == {
        **before, "total": before["total"] - 1,
        "items": [item for item in before["items"] if item["id"] != run_id],
    }
    if original is not None:
        accepted(case.client.post(MAPPINGS, headers=case.fde, json=original), 201)
        assert page() == before


def retire_layout(case: Case, *, restore: bool = True) -> None:
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        columns = raw.columns("raw_sales_orders")
        # 保留合同、订单等所有真实关联键，避免换版先被映射的业务校验拒绝。
        ids = list(db.scalars(sa.select(IngestionBatch.id).where(
            IngestionBatch.workspace_id == case.site, IngestionBatch.target_table == "raw_sales_orders",
            IngestionBatch.status == "completed",
        )))
        originals = list(raw.rows("raw_sales_orders", (*columns, "raw_doc_no"), ids))
        other = IngestionBatch(workspace_id=case.site, target_table="raw_replacement",
                               source_system="fixture", status="completed", row_count=len(originals))
        db.add(other)
        db.flush()
        raw.land(other.target_table, columns, other.id, "fixture", utc_now(),
                 [(tuple(None if v is None else str(v) for v in row[:-1]), str(row[-1])) for row in originals])

    original = current_draft(case)
    draft = current_draft(case)
    sale = next(item for item in draft["bindings"] if item["object"] == "sales_orders")
    sale["source"] = {"table_name": "raw_replacement"}
    for join in draft["joins"]:
        for side in ("from_table", "to_table"):
            if join[side] == "raw_sales_orders":
                join[side] = "raw_replacement"
    for version in ((draft, original) if restore else (draft,)):
        accepted(case.client.post(MAPPINGS, headers=case.fde, json=version), 201)


def test_retired_table_writes_preserve_current_ledger(case: Case, finance) -> None:
    sessions = case.app.state.session_factory
    schema = workspace_namespace(case.site)
    retire_layout(case)

    def pages():
        observed = []
        for route in ("runs", "compensations"):
            response = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": "SA-S1-LOAD-"})
            page = accepted(response, 200)
            assert page["total"] == (4 if route == "runs" else 2)
            observed.append((response.headers["X-Ledger-Source"], page))
        return observed

    before = pages()
    assert all(row[0] == "warehouse" for row in before)
    for statement in ("UPDATE {0}.raw_replacement SET owner_user_id='2'",
                      "TRUNCATE TABLE {0}.raw_replacement"):
        with sessions.begin() as db:
            db.execute(sa.text(statement.format(schema)))
        assert pages() == before
    with sessions.begin() as db:
        db.execute(sa.text(f"UPDATE {schema}.raw_sales_orders SET owner_user_id=NULL "
                           "WHERE sales_order_no='SA-S1-LOAD-000001'"))
    response = case.client.get(f"{ROOT}/runs", headers=finance, params={"q": "SA-S1-LOAD-"})
    assert response.headers["X-Ledger-Source"] == "warehouse"
    assert accepted(response, 200)["total"] == 3


def add_layout(db, workspace: int, *, duplicate: bool) -> None:
    batch_id = load_id(db, workspace)
    old = db.get_one(IngestionBatch, batch_id)
    second = IngestionBatch(
        workspace_id=workspace, target_table=old.target_table, source_system=old.source_system,
        sheet_name=old.sheet_name, status="completed", row_count=1,
    )
    db.add(second)
    db.flush()
    raw = RawWorkspace(db.connection(), workspace)
    columns = (*raw.columns(old.target_table), "added_column")
    raw.land(old.target_table, columns, second.id, old.source_system, utc_now(),
             [(tuple("OTHER" for _ in columns), "OTHER")])
    if duplicate:
        name = raw.layouts[old.target_table.casefold()][-1].physical
        relation = sa.Table(name, sa.MetaData(), schema=raw.schema, autoload_with=db.connection())
        # 第二布局自己的行完整，另有一条错放的首布局副本。仅数不同行号会漏检。
        values: dict[str, sa.ColumnElement] = {column.name: column for column in relation.columns}
        values["ingest_batch_id"] = sa.literal(batch_id)
        db.execute(relation.insert().from_select(
            list(values), sa.select(*values.values()).where(relation.c.ingest_batch_id == second.id),
        ))


@pytest.mark.parametrize("legacy", [False, True])
def test_verified_receipt_drives_both_ledgers(case: Case, finance, legacy: bool) -> None:
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        batch = load_id(db, case.site)
        header = list(raw.columns("raw_sales_orders"))
        if legacy:
            db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch).values(fields=header))
    for route in ("runs", "compensations"):
        live = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": "SA-S1-LOAD-"})
        assert accepted(live, 200)["total"] == (4 if route == "runs" else 2)
        assert live.headers["X-Ledger-Source"] == "warehouse"
    # 行数与物理表名不变，新回执却遗漏有值的部门列。
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch).values(
            fields={"physical": "raw_sales_orders", "columns": [x for x in header if x != "department_id"]},
        ))
    assert_neutral_refusal(case, finance)


@pytest.mark.parametrize("legacy", [False, True])
def test_same_run_requires_verified_receipt_on_every_read(case: Case, finance, legacy: bool) -> None:
    sessions = case.app.state.session_factory
    number = "SA-S1-LOAD-000003"
    with sessions.begin() as db:
        run = db.scalars(sa.select(Run).where(Run.workspace_id == case.site, Run.order_no == number)).one()
        event = RunEvent(run_id=run.id, version=1, status=run.status, event="submitted",
                         snapshot={"order_no": number})
        db.add(event)
        db.flush()
        batch, run_id, event_id = run.source_batch, run.id, event.id
        raw = RawWorkspace(db.connection(), case.site)
        header = list(raw.columns("raw_sales_orders"))
        assert "department_id" in header and run.source_department is not None
    detail = f"{ROOT}/runs/{run_id}"
    site = f"{API}/workspaces/{case.site}/history"
    urls = [f"{ROOT}/runs?q={number}", f"{ROOT}/compensations?q={number}", detail,
            f"{detail}/history", f"{detail}/history/{event_id}",
            f"{site}?kind=external_run&q={number}", f"{site}?kind=external_run_event&q={number}"]

    def healthy():
        pages = [accepted(case.client.get(url, headers=finance), 200) for url in urls]
        for index in (0, 1, 3, 5, 6):
            assert pages[index]["total"] == 1
            assert pages[index]["items"][0]["id"] == (run_id if index in (0, 1, 5) else event_id)
        assert pages[0]["items"][0] == pages[1]["items"][0] == pages[2]
        assert pages[4]["id"] == event_id and pages[4]["snapshot"]["order_no"] == number
        return pages

    before = healthy()

    def replace(columns):
        with sessions.begin() as db:
            receipts = RawWorkspace(db.connection(), case.site).receipts
            fields = columns if legacy else {"physical": "raw_sales_orders", "columns": columns}
            db.execute(receipts.update().where(receipts.c.batch_id == batch).values(fields=fields))

    replace([key for key in header if key != "department_id"])
    rejected = [case.client.get(url, headers=finance) for url in urls]
    statuses = [page.status_code for page in rejected]
    print(f"lists/detail/history/event/global statuses={statuses}")
    assert statuses == [503] * len(urls)
    assert all(page.json() == {"detail": "暂时无法读取落仓台账，请稍后重试"} for page in rejected)
    events = case.client.get(AUDIT_LOGS, headers=case.fde, params={"action": "external.ledger.unavailable"})
    assert events.status_code == 200
    rows = events.json()
    assert len(rows) == len(urls) and all(row["resource_id"] is None for row in rows)
    assert all(value not in str(rows) for value in ("raw_sales_orders", "department_id", number))
    replace(header)
    assert healthy() == before


def test_legacy_header_requires_compatible_physical_rows(case: Case, finance) -> None:
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        batch = load_id(db, case.site)
        raw = RawWorkspace(db.connection(), case.site)
        header = list(raw.columns("raw_sales_orders"))
        add_layout(db, case.site, duplicate=False)
        db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch).values(fields=header))
    for route in ("runs", "compensations"):
        response = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": "SA-S1-LOAD-"})
        assert accepted(response, 200)["total"] == (4 if route == "runs" else 2)
        assert response.headers["X-Ledger-Source"] == "warehouse"

    # 新布局确有新增列，但本批所有行只在不含该列的旧布局。实收和行号仍正确。
    for wrong in ([*header, "added_column"], [key for key in header if key != "department_id"]):
        with sessions.begin() as db:
            raw = RawWorkspace(db.connection(), case.site)
            db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch).values(fields=wrong))
        for route in ("runs", "compensations"):
            rejected = case.client.get(f"{ROOT}/{route}", headers=finance)
            assert rejected.status_code == 503
            assert set(rejected.json()).isdisjoint({"items", "total", "steps"})


@pytest.mark.parametrize("drift", [
    "RENAME COLUMN sales_order_no TO retired_number",
    "DROP COLUMN department_id",
    "ALTER COLUMN owner_user_id TYPE varchar(40)",
])
def test_ledger_cannot_hide_raw_drift(case: Case, finance, drift: str) -> None:
    for route in ("runs", "compensations"):
        live = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": "SA-S1-LOAD-"})
        assert accepted(live, 200)["total"] == (4 if route == "runs" else 2)
        assert live.headers["X-Ledger-Source"] == "warehouse"
    with case.app.state.session_factory.begin() as db:
        db.execute(sa.text(f"ALTER TABLE {workspace_namespace(case.site)}.raw_sales_orders {drift}"))
    assert_neutral_refusal(case, finance)


def test_final_ledger_query_error_has_one_neutral_audit_per_request(case: Case, finance) -> None:
    engine = case.app.state.database_engine
    failures = []

    def fail_statement(conn, _cursor, sql, *_args):
        if "external_step" in sql.lower() and "external_run" in sql.lower():
            failures.append(True)
            conn.exec_driver_sql("SELECT 1/0")

    sql_event.listen(engine, "before_cursor_execute", fail_statement)
    try:
        assert_neutral_refusal(case, finance)
    finally:
        sql_event.remove(engine, "before_cursor_execute", fail_statement)
    assert len(failures) == 2
    assert accepted(case.client.get(f"{ROOT}/runs?q=SA-S1-LOAD-", headers=finance), 200)["total"] == 4


def assert_neutral_refusal(case: Case, finance) -> None:
    for route in ("runs", "compensations"):
        try:
            rejected = case.client.get(f"{ROOT}/{route}", headers=finance)
        except SQLAlchemyError as error:
            pytest.fail(f"列表直接抛出数据库异常 {type(error).__name__}", pytrace=False)
        assert rejected.status_code == 503
        assert rejected.json() == {"detail": "暂时无法读取落仓台账，请稍后重试"}
    events = case.client.get(
        AUDIT_LOGS, headers=case.fde, params={"action": "external.ledger.unavailable"},
    )
    assert events.status_code == 200
    rows = events.json()
    assert len(rows) == 2 and all(row["resource_id"] is None for row in rows)
    assert all(value not in str(rows) for value in ("raw_sales_orders", "sales_order_no", "SA-S1-LOAD-"))


@pytest.mark.parametrize("cause", ["duplicate", "receipt", "missing"])
def test_untrusted_source_is_denied_and_audited(case: Case, finance, cause: str) -> None:
    sessions = case.app.state.session_factory
    with sessions.begin() as db:
        batch_id = load_id(db, case.site)
        raw = RawWorkspace(db.connection(), case.site)
        if cause == "duplicate":
            add_layout(db, case.site, duplicate=True)
        elif cause == "receipt":
            db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch_id).values(row_count=1))
        else:
            table = sa.Table("raw_sales_orders", sa.MetaData(), schema=raw.schema, autoload_with=db.connection())
            db.execute(table.delete().where(table.c.ingest_batch_id == batch_id, table.c[ROW_NUMBER.value] == 1))
    for route in ("runs", "compensations"):
        response = case.client.get(f"{ROOT}/{route}", headers=finance)
        assert response.status_code == 503
        assert set(response.json()).isdisjoint({"total", "items", "steps"})
    audit_page = case.client.get(
        AUDIT_LOGS, headers=case.fde, params={"action": "external.ledger.unavailable"},
    )
    assert audit_page.status_code == 200
    events = audit_page.json()
    assert len(events) == 2 and all(row["resource_id"] is None for row in events)
    assert "SA-S1-LOAD-" not in str(events)


@pytest.mark.parametrize("route", ["runs", "compensations"])
def test_whole_page_uses_original_snapshot(case: Case, finance, route: str) -> None:
    engine = case.app.state.database_engine
    schema = workspace_namespace(case.site)
    path = f"{ROOT}/{route}"
    params = {"q": "SA-S1-LOAD-", "limit": 2}
    before = case.client.get(path, headers=finance, params=params)
    assert before.headers["X-Ledger-Source"] == "warehouse"

    def correct(writer):
        return writer.exec_driver_sql(
            f"UPDATE {schema}.raw_sales_orders SET owner_user_id=NULL "
            "WHERE sales_order_no='SA-S1-LOAD-000003'"
        ).rowcount

    with during_read(engine, schema, correct, before_page=True):
        current = case.client.get(path, headers=finance, params=params)
    assert accepted(current, 200) == accepted(before, 200)
    assert current.headers["X-Ledger-Source"] == "warehouse"
    after = case.client.get(path, headers=finance, params=params)
    assert accepted(after, 200)["total"] == before.json()["total"] - 1
    audit = case.client.get(AUDIT_LOGS, headers=case.fde, params={"action": "external.ledger.unavailable"})
    assert audit.status_code == 200 and audit.json() == []


def unbound_layout(case: Case, whole_table: bool) -> str:
    sessions = case.app.state.session_factory
    draft = current_draft(case)
    with sessions.begin() as db:
        active = active_mapping_record(db, case.site)
        assert active
        sale = next(item for item in draft["bindings"] if item["object"] == "sales_orders")
        raw = RawWorkspace(db.connection(), case.site)
        if whole_table:
            assert sale["source"].get("batch_id") is None
            # 没有提交有效原单的第二布局，目录、真实空表均存在。
            new = IngestionBatch(workspace_id=case.site, source_system="unused",
                                 target_table="raw_sales_orders", status="failed", row_count=0)
            db.add(new)
            db.flush()
            raw.land(new.target_table, (*raw.columns(new.target_table), "extra"), new.id,
                     new.source_system, utc_now(), [])
        else:
            sale["source"]["batch_id"] = load_id(db, case.site)
            active.draft = {**active.draft, **draft}
            add_layout(db, case.site, duplicate=False)
            raw = RawWorkspace(db.connection(), case.site)
        other = raw.layouts["raw_sales_orders"][-1].physical
        assert other != "raw_sales_orders"
    return other


@pytest.mark.parametrize("whole_table", [False, True], ids=["exact", "whole"])
def test_truncating_unbound_layout_keeps_both_ledgers(case: Case, finance, whole_table: bool) -> None:
    sessions = case.app.state.session_factory
    other = unbound_layout(case, whole_table)

    def pages():
        for route in ("runs", "compensations"):
            response = case.client.get(f"{ROOT}/{route}", headers=finance, params={"q": "SA-S1-LOAD-"})
            assert accepted(response, 200)["total"] == (4 if route == "runs" else 2)
            assert response.headers["X-Ledger-Source"] == "warehouse"
            yield response.json()

    before = list(pages())
    with sessions.begin() as db:
        db.execute(sa.text(f'TRUNCATE TABLE {workspace_namespace(case.site)}."{other}"'))
    assert list(pages()) == before
    with sessions.begin() as db:
        db.execute(sa.text(f"TRUNCATE TABLE {workspace_namespace(case.site)}.raw_sales_orders"))
    assert_neutral_refusal(case, finance)


def test_only_affected_orders_change(case: Case, finance) -> None:
    sessions = case.app.state.session_factory
    path = f"{ROOT}/runs?q=SA-S1-LOAD-"
    expected = accepted(case.client.get(path, headers=finance), 200)
    assert expected["total"] == 4
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        unrelated = IngestionBatch(workspace_id=case.site, target_table="raw_unrelated",
                                   source_system="fixture", status="completed", row_count=1)
        db.add(unrelated)
        db.flush()
        raw.land("raw_unrelated", ("memo",), unrelated.id, "fixture", utc_now(), [(("note",), "N")])
    assert accepted(case.client.get(path, headers=finance), 200) == expected
    with sessions.begin() as db:
        add_layout(db, case.site, duplicate=False)
    assert accepted(case.client.get(path, headers=finance), 200) == expected
    with sessions.begin() as db:
        changed = load_id(db, case.site)
        db.execute(sa.text(f"UPDATE {workspace_namespace(case.site)}.raw_sales_orders "
                           "SET owner_user_id=NULL WHERE ingest_batch_id=:id"), {"id": changed})
    assert accepted(case.client.get(path, headers=finance), 200)["total"] == 0


def test_corrupt_receipt_recovers_without_background_job(case: Case, finance) -> None:
    sessions = case.app.state.session_factory
    paths = [f"{ROOT}/{route}?q=SA-S1-LOAD-" for route in ("runs", "compensations")]
    before = [accepted(case.client.get(path, headers=finance), 200) for path in paths]
    assert [page["total"] for page in before] == [4, 2]
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        batch = load_id(db, case.site)
        row = raw.receipts.c
        original = db.execute(sa.select(row.row_count).where(row.batch_id == batch)).scalar_one()
        db.execute(raw.receipts.update().where(row.batch_id == batch).values(row_count=1))
    assert_neutral_refusal(case, finance)
    with sessions.begin() as db:
        raw = RawWorkspace(db.connection(), case.site)
        db.execute(raw.receipts.update().where(raw.receipts.c.batch_id == batch).values(row_count=original))
    assert [accepted(case.client.get(path, headers=finance), 200) for path in paths] == before
    with sessions.begin() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(Task).where(
            Task.workspace_id == case.site, Task.kind == "ledger_rebuild"
        )) == 0
