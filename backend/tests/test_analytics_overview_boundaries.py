import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from functools import wraps
from inspect import signature
from threading import Event, Lock

import pytest
from httpx2 import Response
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.infra.minio_client import StorageProvider
from app.modules.analytics import supplement_service
from app.modules.analytics.schemas import SUPPLEMENT
from app.modules.analytics.sql_guard import QueryAccess, checked_select
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.system.models import AuditLog, DataScope, User
from tests.raw_warehouse_support import backend_pid, raw_at, rows_at, wait_for_blocked_session
from tests.test_analytics_overview_contract import (
    LETTER,
    OVERVIEW,
    OWNERSHIP,
    SETTINGS,
    TERMS,
    Case,
    account,
    case,  # noqa: F401 - 注册共享业务夹具
    checked,
    read,
    read_list,
    record,
    supplement_path,
)
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, validate
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import create_department, create_role, role_payload


@pytest.mark.parametrize(
    ("scope", "departments", "include_self", "expected"),
    [
        (DataScope.ALL, set(), False, [1, 2, 3, 4]),
        (DataScope.CUSTOM_DEPT, {2}, False, [3]),
        (DataScope.DEPT_AND_CHILD, {1, 2}, False, [1, 2, 3]),
        (DataScope.DEPT_ONLY, {1}, False, [1, 2]),
        (DataScope.SELF_ONLY, set(), True, [1, 4]),
        (DataScope.CUSTOM_DEPT, {2}, True, [1, 3, 4]),
        (DataScope.SELF_ONLY, set(), False, []),
    ],
)
def test_business_scope_pre_filters_warehouse(
    scope: DataScope, departments: set[int], include_self: bool, expected: list[int],
    isolated_env: dict[str, str],
) -> None:
    context = PermissionContext(
        1,
        11,
        False,
        (),
        1,
        frozenset({2}),
        scope,
        frozenset(),
        frozenset(departments),
        include_self,
        "web",
    )
    with raw_at(isolated_env, 1) as warehouse:
        when = datetime(2026, 12, 19)
        warehouse.land(
            "raw_facts", ("id", "dept", "actor"), 7, "fixture", when,
            [(("1", "1", "11"), "1"), (("2", "1", "12"), "2"),
             (("3", "　2", "12"), "3"), (("4", "3", "11 "), "4")],
        )
        warehouse.land(
            "raw_facts", ("id", "dept", "actor"), 8, "fixture", when, [(("5", "1", "11"), "5")],
        )
        access = QueryAccess(1, "raw_facts", frozenset({"id"}), (7,), "dept", "actor")
        checked = checked_select("SELECT id FROM ws_raw_1.raw_facts", access, context)
        assert sorted(int(str(value)) for (value,) in checked.rows(warehouse)) == expected
        for statement in (
            "CREATE TABLE example (id INT)",
            "SELECT * FROM ws_raw_1.raw_facts",
            "SELECT actor FROM ws_raw_1.raw_facts",
            "SELECT dept FROM ws_raw_1.raw_facts",
            "SELECT id FROM ws_raw_1.other_table",
            "SELECT id FROM ws_raw_2.raw_facts",
            "SELECT id FROM ws_raw_1.raw_facts; SELECT id FROM ws_raw_1.raw_facts",
            "SELECT id FROM ws_raw_1.raw_facts FOR UPDATE",
        ):
            with pytest.raises(ValueError):
                checked_select(statement, access, context)


@pytest.fixture
def without_recognition_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")


@pytest.mark.usefixtures("warehouse_database")
def test_warehouse_filters_preserve_v1_sql_trim(isolated_env: dict[str, str]) -> None:
    accepted = (32, 160, 5760, *range(8192, 8203), 8239, 8287, 12288)
    preserved = (9, 10, 11, 12, 13, 28, 29, 30, 31, 133, 8232, 8233)
    context = PermissionContext(
        1, 11, False, (), 1, frozenset(), DataScope.CUSTOM_DEPT,
        frozenset(), frozenset({2}), True, "web",
    )
    access = QueryAccess(1, "raw_trim", frozenset({"id"}), (7,))
    with raw_at(isolated_env, 1) as raw:
        raw.land(
            "raw_trim", ("id", "dept", "actor", "related"), 7, "合成", datetime(2026, 12, 19),
            [
                (
                    (str(code), *(f"{chr(code)}{key}{chr(code)}" for key in ("2", "11", "HT-01"))),
                    str(code),
                )
                for code in (*accepted, *preserved)
            ] + [(("0", None, None, None), "0")],
        )
        for current, filtered in (
            (context, replace(access, department_column="dept")),
            (context, replace(access, owner_column="actor")),
            (
                replace(context, data_scope=DataScope.ALL),
                replace(access, relation_column="related", related_keys=("HT-01",)),
            ),
        ):
            search = checked_select("SELECT id FROM ws_raw_1.raw_trim", filtered, current)
            assert {value for (value,) in search.rows(raw)} == set(map(str, accepted))


@pytest.mark.usefixtures("warehouse_database", "without_recognition_poll")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要真实 PostgreSQL 的活动事务视图",
)
def test_settlement_attachment_storage_has_no_open_database_transaction(
    case: Case, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,  # noqa: F811
) -> None:
    state = case.client.app.state  # type: ignore[union-attr]
    storage: StorageProvider = state.storage_provider
    put, get = storage.put, storage.get
    protocol: list[str] = []
    request_db: ContextVar[Session] = ContextVar("settlement_request_db")
    factory = state.session_factory
    engine = factory.kw["bind"]
    owners: dict[int, Session | None] = {}
    pool_events: list[tuple[int, str, str]] = []
    guard = Lock()

    def on_checkout(driver, _record, _proxy) -> None:
        pid = driver.info.backend_pid
        with guard:
            owners[pid] = None
            pool_events.append((pid, "checkout", driver.info.transaction_status.name))

    def on_checkin(driver, _record) -> None:
        if driver is not None:
            pid = driver.info.backend_pid
            with guard:
                owners.pop(pid, None)
                pool_events.append((pid, "checkin", driver.info.transaction_status.name))

    def on_begin(db: Session, _transaction, connection) -> None:
        pid = connection.connection.driver_connection.info.backend_pid
        with guard:
            owners[pid] = db
            db.info.setdefault("settlement_test_pids", set()).add(pid)

    for target, name, callback in (
        (engine.pool, "checkout", on_checkout),
        (engine.pool, "checkin", on_checkin),
        (factory, "after_begin", on_begin),
    ):
        event.listen(target, name, callback)
        request.addfinalizer(lambda target=target, name=name, callback=callback: (
            event.remove(target, name, callback)
        ))
    observer = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    request.addfinalizer(observer.close)

    def follow_request(operation):
        parameters = signature(operation)

        @wraps(operation)
        def invoke(*args, **kwargs):
            binding = request_db.set(parameters.bind(*args, **kwargs).arguments["db"])
            try:
                return operation(*args, **kwargs)
            finally:
                request_db.reset(binding)

        return invoke

    for name in ("save_supplement", "read_supplement_attachment"):
        monkeypatch.setattr(supplement_service, name, follow_request(getattr(supplement_service, name)))

    def assert_no_transaction(phase: str, *, other_pid: int | None = None) -> None:
        db = request_db.get()
        pids = db.info["settlement_test_pids"]
        assert pids and not db.in_transaction()
        with guard:
            active = observer.execute(text("""
                SELECT activity.pid, activity.backend_type, activity.state,
                    activity.xact_start IS NOT NULL AS in_transaction,
                    EXISTS (SELECT 1 FROM pg_locks AS locks WHERE locks.pid = activity.pid) AS has_lock
                FROM pg_stat_activity AS activity
                WHERE activity.datname = current_database() AND activity.pid <> pg_backend_pid()
            """)).all()
            returned = pids.difference(owners)
            reused = pids.intersection(owners)
            assert all(owner is not db for owner in owners.values())
            relevant_events = [entry for entry in pool_events if entry[0] in pids]
            assert all((pid, "checkin", "IDLE") in relevant_events for pid in pids)
            related = [
                (row.pid, row.backend_type, row.state, row.in_transaction, row.has_lock, row.pid in owners)
                for row in active if row.in_transaction or row.has_lock or row.pid in pids
            ]
            print(
                f"SETTLEMENT_DB {phase} request_pids={sorted(pids)} returned={sorted(returned)} "
                f"reused_by_other={sorted(reused)} sampled={related} pool={relevant_events}"
            )
            assert all(
                not row.in_transaction and not row.has_lock for row in active if row.pid in returned
            )
            if other_pid is not None:
                assert any(row.pid == other_pid and row.in_transaction for row in active)

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        assert_no_transaction("put")
        protocol.append("put")
        return put(namespace, workspace, key, data, **kwargs)

    def observe_get(namespace: str, workspace: str | int, key: str) -> bytes:
        assert_no_transaction("get")
        with factory() as independent:
            assert_no_transaction("get_with_other_session", other_pid=backend_pid(independent))
        protocol.append("get")
        return get(namespace, workspace, key)

    monkeypatch.setattr(storage, "put", observe_put)
    monkeypatch.setattr(storage, "get", observe_get)
    route = supplement_path(record(case, "HT-77"))
    document = b"%PDF-1.4\n%%EOF"
    response = case.client.post(
        route, headers=case.editor.auth,
        data={"basis": json.dumps({"due_date": case.day(-1), "explanation": "核对附件"})},
        files=[("attachments", ("合成结算.pdf", document, "application/pdf"))],
    )
    checked(response, 204)
    (saved,) = read_list(case.client, case.editor.auth, f"{route}/history")
    (attachment,) = saved["attachments"]
    path = f"{route}/attachments/{attachment['id']}"
    downloaded = case.client.get(path, headers=case.editor.auth)
    checked(downloaded, 200)
    assert downloaded.content == document and protocol == ["put", "get"]

    def revoke_during_get(namespace: str, workspace: str | int, key: str) -> bytes:
        assert_no_transaction("get_with_revocation")
        with state.session_factory.begin() as db:
            reader = db.get(User, case.reader.id, with_for_update=True)
            assert reader is not None
            reader.auth_version += 1
        return get(namespace, workspace, key)

    monkeypatch.setattr(storage, "get", revoke_during_get)
    denied = case.client.get(path, headers=case.reader.auth)
    checked(denied, 401)
    assert denied.content != document


@pytest.mark.usefixtures("warehouse_database", "without_recognition_poll")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PostgreSQL 撤权事务",
)
@pytest.mark.parametrize("failure", ["authorization", "revocation"])
def test_settlement_upload_checks_record_access_before_storage_and_rechecks_session_before_commit(
    case: Case, monkeypatch: pytest.MonkeyPatch, failure: str,  # noqa: F811
) -> None:
    state = case.client.app.state  # type: ignore[union-attr]
    storage: StorageProvider = state.storage_provider
    put = storage.put
    visible = supplement_service.visible_record
    stage = supplement_service.stage_supplement
    uploaded: list[tuple[str, str | int, str]] = []
    in_write_stage = False

    def send(path: str, headers: dict[str, str]) -> Response:
        return case.client.post(
            path, headers=headers,
            data={"basis": json.dumps({"due_date": case.day(-1), "explanation": "合成归档依据"})},
            files=[("attachments", ("合成凭证.pdf", b"%PDF-1.4\n%%EOF", "application/pdf"))],
        )

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        uploaded.append((namespace, workspace, key))
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "put", observe_put)
    valid = supplement_path(record(case, "HT-77"))
    if failure == "authorization":
        role = create_role(
            case.client,
            case.admin,
            role_payload("ALL", permissions=[SUPPLEMENT]) | {"code": "settlement-upload-only"},
        )
        dept = create_department(case.client, case.admin, "受限录入测试")
        limited = account(case.client, case.admin, "settlement_write_only", dept["id"], [role["id"]])
        outside = supplement_path(record(case, "HT-88"))
        checked(send(valid, limited.auth), 403)
        checked(send(outside, case.scoped.auth), 404)
        assert uploaded == []
        return

    def observe_stage(*args, **kwargs):
        nonlocal in_write_stage
        in_write_stage = True
        try:
            return stage(*args, **kwargs)
        finally:
            in_write_stage = False

    def revoke_after_lookup(*args, **kwargs):
        found = visible(*args, **kwargs)
        if in_write_stage:
            with state.session_factory.begin() as revoke:
                revoke.execute(text("SET LOCAL lock_timeout = '750ms'"))
                editor = revoke.get(User, case.editor.id, with_for_update=True)
                assert editor is not None
                editor.auth_version += 1
        return found

    monkeypatch.setattr(supplement_service, "stage_supplement", observe_stage)
    monkeypatch.setattr(supplement_service, "visible_record", revoke_after_lookup)
    checked(send(valid, case.editor.auth), 401)
    (key,) = uploaded
    with pytest.raises(FileNotFoundError):
        storage.get(*key)
    assert read_list(case.client, case.reader.auth, f"{valid}/history") == []
    with state.session_factory() as db:
        assert db.scalar(text("""
            SELECT COUNT(*) FROM sys_audit_log
            WHERE workspace_id = :workspace AND action = 'analytics.settlement.supplement'
        """), {"workspace": case.editor.workspace}) == 0


@pytest.mark.usefixtures("warehouse_database", "without_recognition_poll")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PostgreSQL 撤权事务",
)
@pytest.mark.parametrize("revoke", [False, True])
def test_settlement_rechecks_each_attachment_write(
    case: Case, monkeypatch: pytest.MonkeyPatch, revoke: bool,  # noqa: F811
) -> None:
    state = case.client.app.state  # type: ignore[union-attr]
    storage: StorageProvider = state.storage_provider
    put = storage.put
    uploaded: list[tuple[str, str | int, str]] = []
    attachments = [b"%PDF-1.4\n% first\n%%EOF", b"%PDF-1.4\n% second\n%%EOF"]

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        result = put(namespace, workspace, key, data, **kwargs)
        uploaded.append((namespace, workspace, key))
        if revoke and len(uploaded) == 1:
            with state.session_factory.begin() as db:
                db.execute(text("SET LOCAL lock_timeout = '750ms'"))
                actor = db.get(User, case.editor.id, with_for_update=True)
                assert actor is not None
                actor.auth_version += 1
        return result

    route = supplement_path(record(case, "HT-77"))
    monkeypatch.setattr(storage, "put", observe_put)
    response = case.client.post(
        route, headers=case.editor.auth,
        data={"basis": json.dumps({"due_date": case.day(-1), "explanation": "核对两份附件"})},
        files=[
            ("attachments", (f"合成{index}.pdf", content, "application/pdf"))
            for index, content in enumerate(attachments)
        ],
    )
    checked(response, 401 if revoke else 204)
    history = read_list(case.client, case.reader.auth, f"{route}/history")
    with state.session_factory() as db:
        assert len(db.scalars(
            select(AuditLog.id).where(
                AuditLog.workspace_id == case.editor.workspace,
                AuditLog.action == "analytics.settlement.supplement",
            ),
        ).all()) == (0 if revoke else 1)
    if revoke:
        assert len(uploaded) == 1
        (key,) = uploaded
        assert history == []
        with pytest.raises(FileNotFoundError):
            storage.get(*key)
    else:
        (revision,) = history
        assert len(revision["attachments"]) == 2
        assert [storage.get(*key) for key in uploaded] == attachments


@pytest.mark.usefixtures("warehouse_database", "without_recognition_poll")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要 PostgreSQL 映射锁与独立撤权事务",
)
@pytest.mark.parametrize("operation", ["download", "upload"])
@pytest.mark.parametrize("point", ["mapping_lock", "after_lookup"])
def test_settlement_attachment_rechecks_authority_at_the_end_of_the_read(
    case: Case, monkeypatch: pytest.MonkeyPatch, operation: str, point: str,  # noqa: F811
) -> None:
    state = case.client.app.state  # type: ignore[union-attr]
    storage: StorageProvider = state.storage_provider
    session_factory = state.session_factory
    target = supplement_path(record(case, "HT-77"))
    content = b"%PDF-1.4\n%%EOF"

    def upload() -> Response:
        return case.client.post(
            target, headers=case.editor.auth,
            data={"basis": json.dumps({"due_date": case.day(-1), "explanation": "合成凭证"})},
            files=[("attachments", ("合成结算.pdf", content, "application/pdf"))],
        )

    attachment_path = None
    if operation == "download":
        checked(upload(), 204)
        (revision,) = read_list(case.client, case.editor.auth, f"{target}/history")
        (attachment,) = revision["attachments"]
        attachment_path = f"{target}/attachments/{attachment['id']}"

    def send() -> Response:
        if attachment_path is not None:
            return case.client.get(attachment_path, headers=case.editor.auth)
        return upload()

    def revoke() -> None:
        with session_factory.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '750ms'"))
            actor = db.get(User, case.editor.id, with_for_update=True)
            assert actor is not None
            actor.auth_version += 1
        revoked.set()

    get, put = storage.get, storage.put
    downloaded = Event()
    resume = Event()
    revoked = Event()
    writes: list[str] = []

    def observe_get(namespace: str, workspace: str | int, key: str) -> bytes:
        content = get(namespace, workspace, key)
        downloaded.set()
        if point == "mapping_lock":
            assert resume.wait(10)
        return content

    def observe_put(namespace: str, workspace: str | int, key: str, data: bytes, **kwargs: str):
        writes.append(key)
        return put(namespace, workspace, key, data, **kwargs)

    monkeypatch.setattr(storage, "get", observe_get)
    monkeypatch.setattr(storage, "put", observe_put)
    if point == "mapping_lock":
        with ThreadPoolExecutor(max_workers=1) as pool, session_factory() as blocker:
            response = pool.submit(send) if operation == "download" else None
            if response is not None:
                assert downloaded.wait(10)
            blocker_id = backend_pid(blocker)
            lock_mapping(blocker, int(case.editor.workspace), write=True)
            if response is None:
                response = pool.submit(send)
            resume.set()
            wait_for_blocked_session(session_factory, blocker_id)
            revoke()
            blocker.rollback()
            result = response.result(timeout=10)
    else:
        lookup = supplement_service.visible_record

        def revoke_after_lookup(*args, **kwargs):
            visible = lookup(*args, **kwargs)
            if not revoked.is_set() and (operation == "upload" or downloaded.is_set()):
                revoke()
            return visible

        monkeypatch.setattr(supplement_service, "visible_record", revoke_after_lookup)
        result = send()

    checked(result, 401)
    assert revoked.is_set()
    assert result.content != content
    assert writes == []
    history = read_list(case.client, case.reader.auth, f"{target}/history")
    assert len(history) == (1 if operation == "download" else 0)


def test_settings_history_and_attachment_use_current_record_scope(case: Case) -> None:  # noqa: F811
    client = case.client
    checked(client.put(SETTINGS, headers=case.reader.auth, json={"warning_days": 15}), 403)
    assert read(client, case.reader.auth, OVERVIEW)["warning_days"] == 7
    hidden_work = read(client, case.scoped.auth, OVERVIEW)["work_orders"]
    assert hidden_work == []

    target = supplement_path(record(case, "HT-88"))
    body = {
        "due_date": case.day(30),
        "confirmed_amount": "1200",
        "payment_node": "验收后付款",
        "explanation": "已核对双方结算日。",
    }
    content = b"%PDF-1.4\n% Test document\n%%EOF"
    checked(
        client.post(
            target,
            headers=case.editor.auth,
            data={"basis": json.dumps(body)},
            files=[("attachments", ("结算单.pdf", content, "application/pdf"))],
        ),
        204,
    )
    (saved,) = read_list(client, case.reader.auth, f"{target}/history")
    (attachment,) = saved["attachments"]
    assert attachment["filename"] == "结算单.pdf"
    url = f"{target}/attachments/{attachment['id']}"
    downloaded = client.get(url, headers=case.reader.auth)
    checked(downloaded, 200)
    assert downloaded.content == content
    assert downloaded.headers["cache-control"] == "no-store"
    for auth in (case.scoped.auth, case.outsider.auth):
        checked(client.get(f"{target}/history", headers=auth), 404)
        checked(client.get(url, headers=auth), 404)

    other_record = supplement_path(record(case, "HT-77"))
    checked(
        client.put(
            other_record,
            headers=case.editor.auth,
            json={**body, "attachment_ids": [attachment["id"]]},
        ),
        422,
    )
    checked(
        client.put(
            target,
            headers=case.editor.auth,
            json={
                "base_version": 1,
                "attachment_ids": [],
                "trigger_date": case.day(-21),
                "explanation": "已核对实际验收日。",
            },
        ),
        204,
    )
    checked(
        client.put(
            target,
            headers=case.editor.auth,
            json={**body, "base_version": 1},
        ),
        409,
    )
    latest, before = read_list(client, case.reader.auth, f"{target}/history")
    assert latest["attachment_ids"] == []
    assert latest["confirmed_amount"] == "1200" and latest["due_date"] == body["due_date"]
    assert before["attachment_ids"] == [attachment["id"]]
    assert client.get(url, headers=case.reader.auth).content == content
    overview = read(client, case.editor.auth, OVERVIEW)
    assert all(row["contract_no"] != "HT-88" for row in overview["receivables"])
    (monitored,) = overview["monitored_receivables"]
    assert monitored["contract_no"] == "HT-88" and monitored["can_supplement"]
    assert overview["delivered_quantity_method"] == "shipped_quantity"
    assert {entry["ruling_version_id"] for entry in overview["metric_dictionary"]} == {
        case.ruling_id
    }
    draft = read(case.client, case.admin, f"{MAPPINGS}/versions/{case.mapping_id}")["draft"]
    for binding in draft["bindings"]:
        if binding["object"] == "contracts":
            binding["fields"].pop("prepayment_amount")
    activate(case.client, case.admin, draft)
    remapped = supplement_path(record(case, "HT-88"))
    assert remapped != target
    assert read_list(client, case.reader.auth, f"{remapped}/history") == [latest, before]
    assert (
        client.get(f"{remapped}/attachments/{attachment['id']}", headers=case.reader.auth).content
        == content
    )
    checked(client.get(f"{remapped}/history", headers=case.scoped.auth), 404)


def test_merged_allocation_supports_legacy_optional_fields(case: Case) -> None:  # noqa: F811
    assert case.mapping_id is not None
    mapping = read(case.client, case.admin, f"{MAPPINGS}/versions/{case.mapping_id}")
    draft = mapping["draft"]
    batch = land_sheet(
        case.client,
        case.admin,
        "overview_legacy_work",
        ["work_order_no", "product_code", "completed_quantity"],
        [("WO-01", "P-01", 100)],
    )
    for binding in draft["bindings"]:
        if binding["object"] == "work_orders":
            binding["fields"].pop("production_mode")
            binding["fields"].pop("completed_date")
            binding["declared_path"] = "merged"
            binding["source"] = {
                "table_name": "raw_overview_legacy_work",
                "sheet_name": "overview_legacy_work",
                "batch_id": batch,
            }
        if binding["object"] == "production_allocations":
            binding["fields"].pop("allocation_no")
    for join in draft["joins"]:
        if join["to_table"] == "raw_overview_work_orders":
            join["to_table"] = "raw_overview_legacy_work"
    preview = validate(case.client, case.admin, draft)
    assert preview["valid"], preview["issues"]
    current = activate(case.client, case.admin, draft)
    overview = read(case.client, case.admin, OVERVIEW)
    (work,) = overview["work_orders"]
    assert work["unallocated_quantity"] == "10"
    assert work["unallocated_label"] == "分配待定"
    assert overview["mapping_version_id"] == current["id"]
    assert overview["metric_dictionary"] == []


def test_disabled_contract_paths_and_uncertain_receipts_stay_out_of_totals(case: Case) -> None:  # noqa: F811
    client, admin = case.client, case.admin
    draft = read(client, admin, f"{MAPPINGS}/versions/{case.mapping_id}")["draft"]
    for binding in draft["bindings"]:
        if binding["object"] in {"contracts", "sales_orders", "payments"}:
            binding["source"] = {"table_name": binding["source"]["table_name"]}
    activate(client, admin, draft)
    hidden_dept = read(client, case.editor.auth, "/api/v1/auth/me")["dept_id"]
    owner = (case.editor.id, hidden_dept)
    land_sheet(
        client,
        admin,
        "overview_contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"]
        + list(TERMS.values())
        + list(OWNERSHIP.values()),
        [
            ("HT-77", "C-01", "direct", case.day(-22), 800, None, None, None, None, None, *owner),
            (
                "HT-INACTIVE",
                "C-01",
                "direct",
                case.day(-20),
                800,
                None,
                None,
                None,
                None,
                None,
                *owner,
            ),
            (
                "HT-BAD-AMOUNT",
                "C-01",
                "framework",
                case.day(-20),
                1000,
                "余款",
                case.day(-8),
                case.day(-2),
                "待确认",
                None,
                *owner,
            ),
            (
                "HT-BAD-RECEIPT",
                "C-01",
                "framework",
                case.day(-20),
                1000,
                "余款",
                case.day(-8),
                case.day(-2),
                1000,
                None,
                *owner,
            ),
        ],
    )
    land_sheet(
        client,
        admin,
        "overview_sales_orders",
        [
            "sales_order_no",
            "contract_no",
            "opportunity_no",
            "product_code",
            "order_quantity",
            "order_amount",
            "promised_date",
        ]
        + list(OWNERSHIP.values())
        + list(LETTER.values()),
        [
            (
                "ORDER-INACTIVE",
                "HT-INACTIVE",
                "CRM-01",
                "P-01",
                20,
                200,
                case.day(-1),
                *owner,
                None,
                None,
                None,
            ),
        ],
    )
    land_sheet(
        client,
        admin,
        "overview_payments",
        ["payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"],
        [
            ("PAY-OTHER", None, "HT-77", case.day(-5), 800),
            ("PAY-NO-DATE", None, "HT-BAD-RECEIPT", None, 1000),
        ],
    )
    scoped = read(client, case.scoped.auth, OVERVIEW)
    (contract,) = [row for row in scoped["receivables"] if row["contract_no"] == "HT-77"]
    assert contract["paid_amount"] is None and "amount_conflict" in contract["missing_items"]
    data = read(client, case.admin, OVERVIEW)
    assert all(row["sales_order_no"] != "ORDER-INACTIVE" for row in data["orders"])
    receivables = {row["contract_no"]: row for row in data["receivables"]}
    assert receivables["HT-BAD-AMOUNT"]["missing_items"] == ["amount_conflict"]
    assert receivables["HT-BAD-RECEIPT"]["missing_items"] == ["payment_amount"]


def test_commit_response_loss_preserves_the_committed_attachment(
    case: Case,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commit = Session.commit

    def lose_receipt(db: Session) -> None:
        is_supplement = any(
            isinstance(row, AuditLog) and row.action == "analytics.settlement.supplement"
            for row in db.new
        )
        commit(db)
        if is_supplement:
            raise OperationalError(None, None, ConnectionError("测试提交回执丢失"))

    monkeypatch.setattr(Session, "commit", lose_receipt)
    target = supplement_path(record(case, "HT-77"))
    content = b"%PDF-1.4\n% Test document\n%%EOF"
    checked(
        case.client.post(
            target,
            headers=case.editor.auth,
            data={
                "basis": json.dumps(
                    {
                        "base_version": 0,
                        "due_date": case.day(-2),
                        "explanation": "已核对余款截止日。",
                    }
                )
            },
            files=[("attachments", ("结算单.pdf", content, "application/pdf"))],
        ),
        204,
    )
    (saved,) = read_list(case.client, case.editor.auth, f"{target}/history")
    (attachment,) = saved["attachments"]
    downloaded = case.client.get(
        f"{target}/attachments/{attachment['id']}", headers=case.editor.auth
    )
    checked(downloaded, 200)
    assert downloaded.content == content


@pytest.mark.parametrize("initial_rowid", [False, True])
def test_attachment_history_survives_warehouse_schema_extension(
    case: Case,  # noqa: F811
    isolated_env: dict[str, str],
    initial_rowid: bool,
) -> None:
    client, admin = case.client, case.admin
    with raw_at(isolated_env, case.editor.workspace) as warehouse:
        columns = list(warehouse.columns("raw_overview_contracts"))
        original = rows_at(warehouse, "raw_overview_contracts", columns)
    target_table = "overview_contract_identity"
    land_sheet(
        client,
        admin,
        target_table,
        [*columns, "rowid"] if initial_rowid else columns,
        [(*row, f"原表行-{index}") for index, row in enumerate(original)]
        if initial_rowid
        else original,
    )
    draft = read(client, admin, f"{MAPPINGS}/versions/{case.mapping_id}")["draft"]
    for binding in draft["bindings"]:
        if binding["object"] == "contracts":
            binding["source"] = {"table_name": f"raw_{target_table}"}
    for join in draft["joins"]:
        if join["to_table"] == "raw_overview_contracts":
            join["to_table"] = f"raw_{target_table}"
    activate(client, admin, draft)
    target = supplement_path(record(case, "HT-77"))
    content = b"%PDF-1.4\n% Test document\n%%EOF"
    checked(
        client.post(
            target,
            headers=case.editor.auth,
            data={
                "basis": json.dumps(
                    {
                        "due_date": case.day(-2),
                        "explanation": "已核对余款到期日。",
                        "base_version": 0,
                    }
                )
            },
            files=[("attachments", ("结算单.pdf", content, "application/pdf"))],
        ),
        204,
    )
    (saved,) = read_list(client, case.editor.auth, f"{target}/history")
    (attachment,) = saved["attachments"]
    land_sheet(
        client,
        admin,
        target_table,
        [*columns, "rowid", "后续备注"],
        [
            tuple(
                "HT-NEW-ROW" if name == "contract_no" else value
                for name, value in zip(columns, original[0], strict=True)
            )
            + ("新批次行", "新增的一列只包含新批数据"),
        ],
    )
    assert supplement_path(record(case, "HT-77")) == target
    assert read_list(client, case.editor.auth, f"{target}/history") == [saved]
    data = client.get(f"{target}/attachments/{attachment['id']}", headers=case.editor.auth)
    checked(data, 200)
    assert data.content == content


def test_order_amount_can_come_from_a_separate_detail_table(case: Case) -> None:  # noqa: F811
    quantities = land_sheet(
        case.client,
        case.admin,
        "overview_order_quantities",
        ["sales_order_no", "order_quantity"],
        [("0007", 60), ("0012", 50)],
    )
    products = land_sheet(
        case.client,
        case.admin,
        "overview_order_products",
        ["sales_order_no", "product_code"],
        [("0007", "P-01"), ("0012", "P-01")],
    )
    draft = read(case.client, case.admin, f"{MAPPINGS}/versions/{case.mapping_id}")["draft"]
    for binding in draft["bindings"]:
        if binding["object"] == "sales_orders":
            binding["fields"].pop("product_code")
            binding["fields"].pop("order_quantity")
    for source, batch, field in (
        ("overview_order_quantities", quantities, "order_quantity"),
        ("overview_order_products", products, "product_code"),
    ):
        draft["bindings"].append(
            {
                "object": "sales_orders",
                "kind": "detail",
                "source": {"table_name": f"raw_{source}", "batch_id": batch, "sheet_name": source},
                "fields": {"sales_order_no": "sales_order_no", field: field},
            }
        )
        draft["joins"].append(
            {
                "from_table": f"raw_{source}",
                "from_column": "sales_order_no",
                "to_table": "raw_overview_sales_orders",
                "to_column": "sales_order_no",
            }
        )
    preview = validate(case.client, case.admin, draft)
    assert preview["valid"], preview["issues"]
    activate(case.client, case.admin, draft)
    overview = read(case.client, case.scoped.auth, OVERVIEW)
    (order,) = [row for row in overview["orders"] if row["sales_order_no"] == "0007"]
    assert order["unshipped_quantity"] == "30"
    assert set(order["labels"]) == {"已确认延期", "发收有差异"}
