import os
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Select, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import (
    data_gap_service,
    quality_pg,
    reconciliation_service,
    router_load,
)
from app.modules.ingestion.data_gap_service import QUALITY_WRITE_KEY
from app.modules.ingestion.models import IngestionBatch
from app.modules.ingestion.quality_models import (
    DataGap,
    DataGapSupplement,
    QualityIssue,
    QualityRun,
    ReconciliationItem,
)
from app.modules.system.models import AuditLog, User, Workspace
from tests.raw_warehouse_support import backend_pid, wait_for_blocked_session
from tests.test_data_gap_contract import (
    ALLOCATION,
    GAPS,
    RECEIPT,
    create_gap,
    gap_payload,
    raw_objects,
    read_gap,
)
from tests.test_ingestion_quality_contract import (
    CHECKS,
    LATEST,
    RECONCILIATION,
    choices,
    load_otc_workbook,
    quality_issues,
    reconciliation_items,
    run_quality_check,
)
from tests.test_ingestion_raw_contract import BATCHES, CSV_MIME, UPLOADS, Auth
from tests.test_ingestion_raw_contract import workspace_client as ingestion_workspace_client
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_contract import ObjectId, assert_status

workspace_client = ingestion_workspace_client


def test_supplement_receipts_are_scoped_to_exact_workspace(
    isolated_env: dict[str, str],
) -> None:
    engine = make_engine(DatabaseSettings(database_url=SecretStr(isolated_env["DATABASE_URL"])))
    try:
        with engine.begin() as connection:
            first = RawWorkspace(connection, 1)
            second = RawWorkspace(connection, 33)
            first.land("supplement_fixture", ("doc",), 1, "fixture", datetime.now(UTC), [(("A",), "A")])
            assert second.receipt("supplement_fixture", 1) is None
            assert first.receipt("supplement_fixture", 1) == (1, None)
    finally:
        engine.dispose()


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要真实 PostgreSQL 的事务级写锁",
)
def test_quality_and_supplement_locks_are_scoped_to_exact_workspace() -> None:
    engine = make_engine(DatabaseSettings(database_url=SecretStr(os.environ["DATABASE_URL"])))
    try:
        with engine.begin() as holder:
            RawWorkspace(holder, 1).lock_writes(QUALITY_WRITE_KEY)
            with engine.begin() as independent:
                independent.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
                RawWorkspace(independent, 33).lock_writes(QUALITY_WRITE_KEY)
            with pytest.raises(OperationalError) as conflict, engine.begin() as contender:
                contender.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
                RawWorkspace(contender, 1).lock_writes(QUALITY_WRITE_KEY)
            assert getattr(conflict.value.orig, "sqlstate", None) == "55P03"
        with engine.begin() as released:
            released.exec_driver_sql("SET LOCAL lock_timeout = '300ms'")
            RawWorkspace(released, 1).lock_writes(QUALITY_WRITE_KEY)
    finally:
        engine.dispose()


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PostgreSQL 撤权事务",
)
@pytest.mark.parametrize("stage", ["waiting", "assessing"])
def test_manual_quality_rechecks_current_session_before_publishing(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    client, workspace, auth = workspace_client
    load_otc_workbook(client, auth)
    response = client.get("/api/v1/auth/me", headers=auth)
    assert_status(response, 200)
    actor_id = response.json()["user_id"]
    factory = client.app.state.session_factory  # type: ignore[union-attr]
    auth_version = select(User.auth_version).where(User.id == actor_id)
    with factory() as db:
        initial_version = db.scalar(auth_version)
    assert initial_version is not None
    committed_version: int | None = None

    def revoke() -> None:
        nonlocal committed_version
        with factory.begin() as db:
            actor = db.get(User, actor_id, with_for_update=True)
            assert actor is not None
            actor.auth_version += 1
        # 让原请求继续前，用另一个会话确认撤权事务已经提交。
        with factory() as observer:
            committed_version = observer.scalar(auth_version)

    if stage == "waiting":
        with ThreadPoolExecutor(max_workers=1) as pool:
            with factory.begin() as holder:
                RawWorkspace(holder.connection(), int(workspace)).lock_writes(QUALITY_WRITE_KEY)
                running = pool.submit(client.post, CHECKS, headers=auth)
                wait_for_blocked_session(factory, backend_pid(holder))
                revoke()
            result = running.result(timeout=15)
    else:
        assess = quality_pg.assess
        completed_checks: list[int] = []

        def assess_then_revoke(*args, **kwargs):
            findings = assess(*args, **kwargs)
            completed_checks.append(findings.totals["completeness"])
            revoke()
            return findings

        monkeypatch.setattr(quality_pg, "assess", assess_then_revoke)
        result = client.post(CHECKS, headers=auth)
        assert len(completed_checks) == 1 and completed_checks[0] > 0, "必须完成真实的 PostgreSQL 下推体检"

    assert committed_version == initial_version + 1, "撤权必须在原请求继续前提交"
    assert_status(result, 401)
    with factory() as db:
        for model in (QualityRun, QualityIssue, ReconciliationItem):
            assert db.scalar(select(func.count()).select_from(model)) == 0
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.workspace_id == workspace,
            AuditLog.action == "ingestion.quality.run",
        )) == 0


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要实际 PostgreSQL 行锁队列",
)
@pytest.mark.parametrize("operation", ["gap", "reconciliation"])
def test_quality_governance_rejects_stale_session_after_waiting_for_row_lock(
    workspace_client: tuple[TestClient, ObjectId, Auth], operation: str,
) -> None:
    client, workspace, auth = workspace_client
    profile = client.get("/api/v1/auth/me", headers=auth)
    assert_status(profile, 200)
    actor_id = profile.json()["user_id"]
    factory = client.app.state.session_factory  # type: ignore[union-attr]
    if operation == "gap":
        path, send, payload = GAPS, client.post, gap_payload(RECEIPT)
        lock_model, lock_id = Workspace, workspace
        action = "ingestion.gap.create"
    else:
        load_otc_workbook(client, auth)
        run = run_quality_check(client, auth)
        item = reconciliation_items(client, auth, run["id"])[0]
        path, send = f"{RECONCILIATION}/{item['id']}", client.patch
        payload = {"selected_option": choices(item)[0][0]}
        lock_model, lock_id = ReconciliationItem, item["id"]
        action = "ingestion.reconciliation.confirm"

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as holder:
            assert holder.get(lock_model, lock_id, with_for_update=True) is not None
            pending = pool.submit(send, path, headers=auth, json=payload)
            wait_for_blocked_session(factory, backend_pid(holder))
            with factory.begin() as db:
                actor = db.get(User, actor_id, with_for_update=True)
                assert actor is not None
                actor.auth_version += 1
        assert_status(pending.result(timeout=15), 401)
    with factory() as db:
        if operation == "gap":
            assert db.scalar(select(func.count()).select_from(DataGap)) == 0
        else:
            row = db.get(ReconciliationItem, lock_id)
            assert row is not None and row.status != "CONFIRMED"
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.workspace_id == workspace,
            AuditLog.action == action,
        )) == 0


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要独立 PostgreSQL 撤权事务",
)
@pytest.mark.parametrize("operation", ["raw", "gap"])
@pytest.mark.parametrize("when", ["parsing", "after_archive"])
def test_revoked_upload_does_not_publish_or_keep_an_archive(
    workspace_client: tuple[TestClient, ObjectId, Auth], monkeypatch: pytest.MonkeyPatch,
    operation: str, when: str,
) -> None:
    client, workspace, auth = workspace_client
    profile = client.get("/api/v1/auth/me", headers=auth)
    assert_status(profile, 200)
    actor_id = profile.json()["user_id"]
    state = client.app.state  # type: ignore[union-attr]
    factory, storage = state.session_factory, state.storage_provider
    if operation == "raw":
        module, model, path = router_load, IngestionBatch, UPLOADS
        data = {"target_table": "raw_revoked_fixture", "source_system": "合成故障"}
        content = b"doc_no\nTRACE-1\n"
        actions = ("ingestion.batch.completed", "ingestion.batch.failed")
    else:
        module, model = data_gap_service, DataGapSupplement
        gap_id = create_gap(client, auth, workspace, RECEIPT)["id"]
        path = f"{GAPS}/{gap_id}/supplements"
        data = {}
        content = b"shipment_no,signed_date\nSH-1,2026-12-18\n"
        actions = ("ingestion.gap.supplement", "ingestion.gap.supplement_failed")
    put, parse = storage.put, module.parse_upload
    objects: list[tuple[str, str | int, str]] = []

    def revoke() -> None:
        with factory.begin() as db:
            actor = db.get(User, actor_id, with_for_update=True)
            assert actor is not None
            actor.auth_version += 1

    def observe_parse(*args, **kwargs):
        parsed = parse(*args, **kwargs)
        if when == "parsing":
            revoke()
        return parsed

    def observe_put(namespace: str, owner: str | int, key: str, content: bytes, **kwargs: str):
        saved = put(namespace, owner, key, content, **kwargs)
        objects.append((namespace, owner, key))
        if when == "after_archive":
            revoke()
        return saved

    monkeypatch.setattr(module, "parse_upload", observe_parse)
    monkeypatch.setattr(storage, "put", observe_put)
    denied = client.post(path, data=data, headers=auth, files={"file": ("撤权.csv", content, CSV_MIME)})
    assert_status(denied, 401)
    assert len(objects) == (0 if when == "parsing" else 1)
    for reference in objects:
        with pytest.raises(FileNotFoundError):
            storage.get(*reference)
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(model)) == 0
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.workspace_id == workspace,
            AuditLog.action.in_(actions),
        )) == 0


@pytest.mark.parametrize("has_history", [False, True])
def test_allocation_upload_refreshes_latest_check_without_manual_run(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    has_history: bool,
) -> None:
    client, workspace, auth = workspace_client
    load_otc_workbook(client, auth)
    baseline = run_quality_check(client, auth) if has_history else None
    issue = ("alignment", "raw_work_orders", "WO-03")
    if baseline is not None:
        assert quality_issues(baseline, *issue)
    else:
        assert client.get(LATEST, headers=auth).json() is None
    gap_id = create_gap(client, auth, workspace, ALLOCATION)["id"]
    content = b"work_order_no,sales_order_no,allocated_qty\nWO-03,0040,20\n"
    response = client.post(
        f"{GAPS}/{gap_id}/supplements",
        headers=auth,
        files={"file": ("allocation.csv", content, CSV_MIME)},
    )
    assert_status(response, 201)
    assert response.json() == read_gap(client, auth, gap_id)
    latest = client.get(LATEST, headers=auth)
    assert_status(latest, 200)
    refreshed = latest.json()
    assert refreshed["alignment_rate"] > 0
    if baseline is not None:
        assert refreshed["id"] > baseline["id"]
        assert refreshed["alignment_rate"] > baseline["alignment_rate"]
        assert refreshed["overall_score"] > baseline["overall_score"]
    assert not quality_issues(refreshed, *issue)
    items = reconciliation_items(client, auth)
    assert items and all(item["run_id"] == refreshed["id"] for item in items)


@pytest.mark.parametrize("has_history", [False, True])
def test_supplement_without_raw_tables_only_refreshes_existing_history(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    has_history: bool,
) -> None:
    client, workspace, auth = workspace_client
    baseline = run_quality_check(client, auth) if has_history else None
    gap_id = create_gap(client, auth, workspace, RECEIPT)["id"]
    response = client.post(
        f"{GAPS}/{gap_id}/supplements",
        headers=auth,
        files={"file": ("receipt.csv", b"shipment_no,signed_date\nSH-02,2026-05-17\n", CSV_MIME)},
    )
    assert_status(response, 201)
    assert response.json()["supplement_row_count"] == 1
    latest = client.get(LATEST, headers=auth)
    assert_status(latest, 200)
    if baseline is None:
        assert latest.json() is None
    else:
        assert latest.json()["id"] > baseline["id"]


def test_failed_automatic_check_rolls_back_and_can_retry_supplement(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, workspace, auth = workspace_client
    load_otc_workbook(client, auth)
    baseline = run_quality_check(client, auth)
    gap_id = create_gap(client, auth, workspace, ALLOCATION)["id"]
    content = b"work_order_no,sales_order_no,allocated_qty\nWO-03,0040,20\n"

    def fail_reconciliation(*_: object) -> None:
        raise RuntimeError("核对单生成故障")

    with monkeypatch.context() as fault:
        fault.setattr(reconciliation_service, "create_items", fail_reconciliation)
        failed = client.post(
            f"{GAPS}/{gap_id}/supplements",
            headers=auth,
            files={"file": ("allocation.csv", content, CSV_MIME)},
        )
    assert_status(failed, 503)
    assert "自动体检失败" in failed.json()["detail"]
    assert read_gap(client, auth, gap_id)["supplement_row_count"] == 0
    assert client.get(LATEST, headers=auth).json() == baseline

    retry = client.post(
        f"{GAPS}/{gap_id}/supplements",
        headers=auth,
        files={"file": ("allocation.csv", content, CSV_MIME)},
    )
    assert_status(retry, 201)
    assert retry.json()["supplement_row_count"] == 1
    latest = client.get(LATEST, headers=auth).json()
    assert latest["id"] > baseline["id"]
    assert latest["alignment_rate"] > baseline["alignment_rate"]


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要原事务和补偿事务并发",
)
@pytest.mark.parametrize("outcome", ["concurrent_commit", "unknown", "failed"])
def test_supplement_recovery_preserves_the_actual_transaction_outcome(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    client, workspace, auth = workspace_client
    state = client.app.state  # type: ignore[union-attr]
    factory, storage = state.session_factory, state.storage_provider
    gap_id = create_gap(client, auth, workspace, RECEIPT)["id"]
    gap = int(gap_id)
    space = int(workspace)
    target = f"supplement_receipts_{gap}"
    path = f"{GAPS}/{gap}/supplements"
    content = b"shipment_no,signed_date\nSH-01,2026-05-17\n"
    ready, release, recovering = Event(), Event(), Event()
    sessions: list[int] = []
    put, scalar = storage.put, Session.scalar

    def interrupted_put(namespace: str, owner: str | int, key: str, data: bytes, **kwargs: str) -> str:
        put(namespace, owner, key, data, **kwargs)
        recovering.set()
        raise OSError("合成存储回执故障")

    def probe_scalar(db: Session, query, *args, **kwargs):
        if (
            outcome == "unknown" and recovering.is_set()
            and isinstance(query, Select)
            and DataGapSupplement.__table__ in query.get_final_froms()
        ):
            raise OperationalError(None, None, OSError("合成补偿连接读取故障"))
        return scalar(db, query, *args, **kwargs)

    def upload() -> None:
        response = client.post(path, headers=auth, files={"file": ("receipt.csv", content, CSV_MIME)})
        assert_status(response, 201 if outcome == "concurrent_commit" else 503)

    def accepted() -> None:
        # 该独立事务代表已经送达数据库、但尚未向原调用者确认的成功提交。
        with factory.begin() as db:
            row = db.scalar(select(DataGapSupplement).where(
                DataGapSupplement.workspace_id == space, DataGapSupplement.gap_id == gap,
            ).with_for_update())
            assert row is not None
            sessions.append(backend_pid(db))
            relative_key = f"supplements/{gap}/{row.id}/original.csv"
            row.storage_key = storage.object_key("raw-uploads", space, relative_key)
            row.row_count = 1
            row.status = "completed"
            raw = RawWorkspace(db.connection(), space)
            raw.land(target, ("shipment_no", "signed_date", "note"), row.id,
                     "合成", datetime.now(UTC).replace(tzinfo=None), [(("SH-01", "2026-05-17", None), "SH-01")])
            db.add(QualityRun(workspace_id=space, overall_score=100, alignment_rate=100, dimensions=[]))
            actor = db.scalar(select(User.id).where(User.is_fde_admin.is_(True)))
            assert actor is not None
            db.add(AuditLog(
                workspace_id=space, user_id=actor, action="ingestion.gap.supplement",
                resource_id=gap,
            ))
            db.flush()
            ready.set()
            assert release.wait(10)

    with monkeypatch.context() as injection:
        injection.setattr(storage, "put", interrupted_put)
        injection.setattr(Session, "scalar", probe_scalar)
        if outcome == "concurrent_commit":
            writer_result: Future[None] | None = None
            with ThreadPoolExecutor(max_workers=2) as pool:
                def fault_after_registration(namespace: str, owner: str | int, key: str,
                                             data: bytes, **kwargs: str) -> str:
                    nonlocal writer_result
                    put(namespace, owner, key, data, **kwargs)
                    writer_result = pool.submit(accepted)
                    assert ready.wait(10)
                    raise OSError("合成存储回执故障")

                injection.setattr(storage, "put", fault_after_registration)
                upload_result = pool.submit(upload)
                try:
                    assert ready.wait(10)
                    wait_for_blocked_session(factory, sessions[0])
                finally:
                    release.set()
                upload_result.result(timeout=10)
                assert writer_result is not None
                writer_result.result(timeout=10)
        else:
            upload()

    with factory() as db:
        (batch,) = db.scalars(select(DataGapSupplement)).all()
        actions = db.scalars(select(AuditLog.action).where(
            AuditLog.resource_id == gap, AuditLog.action.in_((
                "ingestion.gap.supplement", "ingestion.gap.supplement_failed",
            )),
        )).all()
        raw = RawWorkspace(db.connection(), space)
        if outcome == "concurrent_commit":
            assert batch.status == "completed" and batch.row_count == 1
            assert actions == ["ingestion.gap.supplement"]
            assert raw.receipt(target, batch.id) == (1, None)
            assert db.scalar(select(func.count()).select_from(QualityRun)) == 1
        elif outcome == "unknown":
            assert batch.status == "processing" and not actions
            assert raw.receipt(target, batch.id) is None
        else:
            assert batch.status == "failed" and actions == ["ingestion.gap.supplement_failed"]
            assert raw.receipt(target, batch.id) is None


def test_gap_rejects_invisible_null_character_before_persisting(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, _, auth = workspace_client
    payload = gap_payload("custom")
    payload["title"] = "订单\x00复核"
    assert_status(client.post(GAPS, headers=auth, json=payload), 422)
    assert client.get(GAPS, headers=auth).json() == []


def test_invalid_supplement_does_not_archive_file_or_publish_count(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    isolated_env: dict[str, str],
) -> None:
    client, workspace, auth = workspace_client
    gap_id = create_gap(client, auth, workspace, RECEIPT)["id"]
    previous_files = raw_objects(isolated_env, workspace)
    content = b"shipment_no,signed_date\nSH-02,2026-05-17\nSH-03,2026-02-31\n"
    response = client.post(
        f"{GAPS}/{gap_id}/supplements",
        headers=auth,
        files={"file": ("receipt.csv", content, CSV_MIME)},
    )
    assert_status(response, 422)
    assert raw_objects(isolated_env, workspace) == previous_files
    assert read_gap(client, auth, gap_id)["supplement_row_count"] == 0


def test_repeated_allocation_is_counted_once_in_quality_and_kept_out_of_raw_batch_list(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, workspace, auth = workspace_client
    load_otc_workbook(client, auth)
    partial = (
        b"allocation_no,work_order_no,sales_order_no,allocated_quantity\nAL-04,WO-03,0040,10\n"
    )
    assert_status(
        client.post(
            UPLOADS,
            headers=auth,
            files={"file": ("partial.csv", partial, CSV_MIME)},
            data={
                "source_system": "MES",
                "target_table": "raw_production_allocations",
                "doc_no_column": "allocation_no",
            },
        ),
        201,
    )
    issue = ("alignment", "raw_work_orders", "WO-03")
    assert quality_issues(run_quality_check(client, auth), *issue)
    gap_id = create_gap(client, auth, workspace, ALLOCATION)["id"]
    before = client.get(BATCHES, headers=auth).json()
    for quantity in (10, 20, 20):
        content = f"work_order_no,sales_order_no,allocated_qty\nWO-03,0040,{quantity}\n".encode()
        response = client.post(
            f"{GAPS}/{gap_id}/supplements",
            headers=auth,
            files={"file": ("allocation.csv", content, CSV_MIME)},
        )
        assert_status(response, 201)
        problems = quality_issues(run_quality_check(client, auth), *issue)
        assert bool(problems) == (quantity == 10)
    assert read_gap(client, auth, gap_id)["supplement_row_count"] == 3
    assert client.get(BATCHES, headers=auth).json() == before
    assert_status(client.delete(f"{GAPS}/{gap_id}", headers=auth), 204)
    assert client.get(GAPS, headers=auth).json() == []
    assert not quality_issues(run_quality_check(client, auth), *issue)
