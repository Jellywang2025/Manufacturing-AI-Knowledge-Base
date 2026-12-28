import os
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Select, delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import DatabaseSettings
from app.core.pagination import Page
from app.infra.db import make_engine
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import (
    data_gap_service,
    quality_pg,
    reconciliation_service,
    router_load,
    router_quality,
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
from app.modules.system.models import AuditLog, RolePermission, User, Workspace
from app.modules.system.service import audit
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
from tests.test_system_contract import (
    EMPLOYEE_PASSWORD,
    ObjectId,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    headers,
    login,
    role_payload,
)

workspace_client = ingestion_workspace_client


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("route", [
    "check", "items", "export", "preview", "document", "latest_order",
    "confirm", "edit", "delete", "upload",
])
def test_missing_quality_target_rechecks_authority(
    workspace_client: tuple[TestClient, ObjectId, Auth], monkeypatch: pytest.MonkeyPatch,
    route: str, status: int,
) -> None:
    client, workspace, admin = workspace_client
    dept = create_department(client, admin, "体检复核")["id"]
    permissions = [
        "ingestion:quality:read", "ingestion:gap:read", "ingestion:quality:export",
        "ingestion:quality:confirm", "ingestion:gap:write", "ingestion:gap:upload",
    ]
    role = create_role(client, admin, role_payload("ALL", permissions=permissions))["id"]
    actor = create_employee(client, admin, employee_payload("quality_reader", dept, role))["id"]
    auth = headers(login(client, "quality_reader", EMPLOYEE_PASSWORD)["access_token"], workspace)
    factory = client.app.state.session_factory  # type: ignore[union-attr]
    order = "/api/v1/ingestion/quality/remediation"
    path = "/2147483647"
    requests = {
        "check": lambda: client.get(CHECKS + path, headers=auth),
        "items": lambda: client.get(RECONCILIATION + "?run_id=2147483647", headers=auth),
        "export": lambda: client.get(RECONCILIATION + "/export?run_id=2147483647", headers=auth),
        "preview": lambda: client.get(order + "?check_id=2147483647", headers=auth),
        "document": lambda: client.get(order + "/export?check_id=2147483647", headers=auth),
        "latest_order": lambda: client.get(order, headers=auth),
        "confirm": lambda: client.patch(RECONCILIATION + path, headers=auth, json={"selected_option": "确认"}),
        "edit": lambda: client.patch(GAPS + path, headers=auth, json={"owner_name": "经办人"}),
        "delete": lambda: client.delete(GAPS + path, headers=auth),
        "upload": lambda: client.post(GAPS + path + "/supplements", headers=auth,
                                      files={"file": ("gap.csv", b"header", CSV_MIME)}),
    }
    send = requests[route]
    assert_status(send(), 404)
    module, name = router_quality, "get_run"
    if route in {"preview", "document", "latest_order"}:
        name = "build_remediation_order_payload"
    elif route == "confirm":
        module, name = reconciliation_service, "confirm"
    elif route in {"edit", "delete", "upload"}:
        module, name = data_gap_service, "get_gap"
    original = getattr(module, name)

    def revoke(db: Session) -> None:
        if status == 401:
            user = db.get(User, actor)
            assert user is not None
            user.auth_version += 1
        else:
            permission = {
                "preview": "ingestion:gap:read", "document": "ingestion:quality:read",
                "latest_order": "ingestion:quality:export", "export": "ingestion:quality:export",
                "confirm": "ingestion:quality:confirm", "upload": "ingestion:gap:upload",
                "edit": "ingestion:gap:write", "delete": "ingestion:gap:write",
            }.get(route, "ingestion:quality:read")
            db.execute(delete(RolePermission).where(
                RolePermission.role_id == role, RolePermission.permission_code == permission,
            ))
        db.flush()

    def after_entry(db, *args, **kwargs):
        if db.connection().dialect.name == "postgresql":
            with factory.begin() as other:
                revoke(other)
        else:
            revoke(db)
        return original(db, *args, **kwargs)

    monkeypatch.setattr(module, name, after_entry)
    denied = send()
    assert_status(denied, status)
    assert "X-Total-Count" not in denied.headers and "Content-Disposition" not in denied.headers


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.parametrize("stage", [
    "detail", "count", "delivery", "history", "list", "template",
    "checks", "latest", "check", "reconciliation", "export", "remediation",
])
@pytest.mark.parametrize("status", [401, 403])
def test_precise_gap_rechecks_read_authority_in_the_real_request(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    status: int,
) -> None:
    client, workspace, admin = workspace_client
    gap = create_gap(client, admin, workspace, RECEIPT)
    path = f"{GAPS}/{gap['id']}"
    assert_status(client.post(
        f"{path}/supplements", headers=admin,
        files={"file": ("receipt.csv", b"shipment_no,signed_date\nSH-1,2026-12-18\n", CSV_MIME)},
    ), 201)
    dept = create_department(client, admin, "缺口核对")["id"]
    role = create_role(client, admin, role_payload("ALL", permissions=[
        "ingestion:gap:read", "ingestion:quality:read", "ingestion:quality:export",
    ]))["id"]
    actor = create_employee(client, admin, employee_payload("gap_exact_reader", dept, role))["id"]
    reader = headers(login(client, "gap_exact_reader", EMPLOYEE_PASSWORD)["access_token"], workspace)
    assert read_gap(client, reader, gap["id"])["supplement_row_count"] == 1
    assert_status(client.get(f"{GAPS}/2147483647", headers=reader), 404)
    factory = client.app.state.session_factory  # type: ignore[union-attr]
    reached = False

    def change(db: Session) -> None:
        if status == 401:
            user = db.get(User, actor)
            assert user is not None
            user.auth_version += 1
        else:
            db.execute(delete(RolePermission).where(RolePermission.role_id == role))
        db.flush()

    def revoke(db: Session) -> None:
        nonlocal reached
        if reached:
            return
        reached = True
        if db.connection().dialect.name == "postgresql":
            with factory.begin() as other:
                change(other)
        else:
            # SQLite 请求串行，用同一事务在相同查询边界注入变化。
            change(db)

    get_gap, gap_views = data_gap_service.get_gap, data_gap_service.gap_views

    def get_after_entry(db, *args, **kwargs):
        revoke(db)
        return get_gap(db, *args, **kwargs)

    def count_or_deliver(db, *args, **kwargs):
        if stage == "count":
            revoke(db)
        result = gap_views(db, *args, **kwargs)
        if stage == "delivery":
            revoke(db)
        return result

    if stage == "remediation":
        run_quality_check(client, admin)
        build = router_quality.build_remediation_order_payload

        def build_then_revoke(db, *args, **kwargs):
            result = build(db, *args, **kwargs)
            revoke(db)
            return result

        monkeypatch.setattr(router_quality, "build_remediation_order_payload", build_then_revoke)
        path = "/api/v1/ingestion/quality/remediation"
    elif stage in {"latest", "check", "reconciliation", "export"}:
        get_run = router_quality.get_run

        def read_run(db, *args, **kwargs):
            result = get_run(db, *args, **kwargs)
            revoke(db)
            return result

        run_id = run_quality_check(client, admin)["id"]
        monkeypatch.setattr(router_quality, "get_run", read_run)
        path = {
            "latest": LATEST, "check": f"{CHECKS}/{run_id}",
            "reconciliation": RECONCILIATION, "export": f"{RECONCILIATION}/export",
        }[stage]
    elif stage == "template":
        path += "/template"
        monkeypatch.setattr(data_gap_service, "get_gap", get_after_entry)
    elif stage == "detail":
        monkeypatch.setattr(data_gap_service, "get_gap", get_after_entry)
    elif stage in {"history", "list", "checks"}:
        scalar_page = Page.scalars

        def history_delivery(page, db, *args, **kwargs):
            rows = scalar_page(page, db, *args, **kwargs)
            if stage != "checks":
                assert len(rows) == 1
            revoke(db)
            return rows

        monkeypatch.setattr(Page, "scalars", history_delivery)
        path = {
            "history": path + "/supplements", "list": f"{GAPS}?status=OPEN&limit=1",
            "checks": f"{CHECKS}?limit=1",
        }[stage]
    else:
        monkeypatch.setattr(data_gap_service, "gap_views", count_or_deliver)
    response = client.get(path, headers=reader)
    assert reached
    assert_status(response, status)
    assert "supplement_row_count" not in response.json()
    assert "X-Total-Count" not in response.headers


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.parametrize("operation", ["edit", "resolve", "delete", "upload", "after_archive"])
def test_repair_write_rechecks_unresolved_gap_inside_lock(
    workspace_client: tuple[TestClient, ObjectId, Auth], isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    client, workspace, auth = workspace_client
    gap = create_gap(client, auth, workspace, RECEIPT)
    path = f"{GAPS}/{gap['id']}"
    state = client.app.state  # type: ignore[union-attr]
    factory = state.session_factory
    before = raw_objects(isolated_env, workspace)
    get_gap = data_gap_service.get_gap
    locked = False

    def resolve(db: Session) -> None:
        row = db.get(DataGap, gap["id"])
        assert row is not None
        row.status = "RESOLVED"
        db.flush()

    def before_lock(db, *args, **kwargs):
        nonlocal locked
        if kwargs.get("for_update") and not locked:
            locked = True
            if db.connection().dialect.name == "postgresql":
                with factory.begin() as other:
                    resolve(other)
            else:
                resolve(db)
                db.commit()
        return get_gap(db, *args, **kwargs)

    if operation == "after_archive":
        put = state.storage_provider.put

        def resolve_during_archive(*args, **kwargs):
            nonlocal locked
            result = put(*args, **kwargs)
            with factory.begin() as other:
                resolve(other)
            locked = True
            return result

        monkeypatch.setattr(state.storage_provider, "put", resolve_during_archive)
    else:
        monkeypatch.setattr(data_gap_service, "get_gap", before_lock)
    guard = "?require_unresolved=true"
    if operation in {"upload", "after_archive"}:
        response = client.post(
            path + "/supplements" + guard, headers=auth,
            files={"file": ("receipt.csv", b"shipment_no,signed_date\nSH-1,2026-12-18\n", CSV_MIME)},
        )
    elif operation == "delete":
        response = client.delete(path + guard, headers=auth)
    else:
        patch = {"owner_name": "新经办人"} if operation == "edit" else {"status": "RESOLVED"}
        response = client.patch(path + guard, headers=auth, json=patch)
    assert locked
    assert_status(response, 409)
    current = read_gap(client, auth, gap["id"])
    assert current["status"] == "RESOLVED" and current["owner_name"] == gap["owner_name"]
    assert raw_objects(isolated_env, workspace) == before
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(DataGapSupplement)) == 0
        assert db.scalar(select(AuditLog.id).where(
            AuditLog.action.in_(("ingestion.gap.update", "ingestion.gap.delete", "ingestion.gap.supplement"))
        )) is None
    assert_status(client.patch(path, headers=auth, json={"status": "OPEN"}), 200)
    assert read_gap(client, auth, gap["id"])["status"] == "OPEN"


def custom_gap_for_upload(client: TestClient, auth: Auth) -> ObjectId:
    assert_status(client.post(
        UPLOADS, headers=auth,
        data={"source_system": "合成 ERP", "target_table": "raw_sales_orders",
              "doc_no_column": "sales_order_no"},
        files={"file": ("orders.csv", b"sales_order_no,promised_date,reviewer\nA,,\n", CSV_MIME)},
    ), 201)
    response = client.post(GAPS, headers=auth, json=gap_payload("custom") | {
        "target_table": "raw_sales_orders", "target_field": "promised_date",
    })
    assert_status(response, 201)
    return response.json()["id"]


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.parametrize("case", ["missing", "partial", "empty", "legacy", "changed", "changed_back"])
def test_custom_gap_rejects_unreviewed_target_before_persistence(
    workspace_client: tuple[TestClient, ObjectId, Auth],
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    client, workspace, auth = workspace_client
    gap = custom_gap_for_upload(client, auth)
    path = f"{GAPS}/{gap}"
    # 旧候选尚无版本字段，使用占位值以便红灯实际提交文件。
    revision = read_gap(client, auth, gap).get("supplement_target_revision", "baseline")
    if case in ("changed", "changed_back"):
        assert_status(client.patch(path, headers=auth, json={"target_field": "reviewer"}), 200)
        if case == "changed_back":
            assert_status(client.patch(path, headers=auth, json={"target_field": "promised_date"}), 200)
    data = {
        "missing": {}, "partial": {"target_table": "raw_sales_orders"},
        "empty": {"supplement_target_revision": ""},
        "legacy": {"target_table": "raw_sales_orders", "target_field": "promised_date"},
        "changed": {"supplement_target_revision": revision},
        "changed_back": {"supplement_target_revision": revision},
    }[case]
    before = raw_objects(isolated_env, workspace)
    state = client.app.state  # type: ignore[union-attr]
    archived = []
    put = state.storage_provider.put

    def observe_archive(*args, **kwargs):
        archived.append(True)
        return put(*args, **kwargs)

    monkeypatch.setattr(state.storage_provider, "put", observe_archive)
    upload = {"file": ("supplement.csv", b"document_no,supplement_value\nA,2026-12-18\n", CSV_MIME)}
    response = client.post(f"{path}/supplements", headers=auth, files=upload, data=data)
    assert_status(response, 409)
    assert not archived
    assert raw_objects(isolated_env, workspace) == before
    with state.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(DataGapSupplement)) == 0
        assert f"supplement_custom_{gap}" not in RawWorkspace(db.connection(), int(workspace)).layouts
        assert db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.action.in_(("ingestion.gap.supplement", "ingestion.gap.supplement_failed")),
        )) == 0
    current = read_gap(client, auth, gap)["supplement_target_revision"]
    assert_status(client.patch(path, headers=auth, json={"title": "仅修改标题"}), 200)
    assert read_gap(client, auth, gap)["supplement_target_revision"] == current
    assert_status(client.post(
        f"{path}/supplements", headers=auth, files=upload, data={"supplement_target_revision": current},
    ), 201)
    assert archived == [True]
    assert read_gap(client, auth, gap)["supplement_row_count"] == 1


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要实际 PostgreSQL 缺口行锁",
)
def test_custom_gap_rejects_target_rebound_while_upload_waits_for_the_row(
    workspace_client: tuple[TestClient, ObjectId, Auth], isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, workspace, auth = workspace_client
    gap = custom_gap_for_upload(client, auth)
    path = f"{GAPS}/{gap}/supplements"
    revision = read_gap(client, auth, gap).get("supplement_target_revision", "baseline")
    upload = {"file": ("supplement.csv", b"document_no,supplement_value\nA,Jane\n", CSV_MIME)}
    state = client.app.state  # type: ignore[union-attr]
    factory = state.session_factory
    archived = []
    put = state.storage_provider.put

    def observe_archive(*args, **kwargs):
        archived.append(True)
        return put(*args, **kwargs)

    monkeypatch.setattr(state.storage_provider, "put", observe_archive)
    before = raw_objects(isolated_env, workspace)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with factory.begin() as holder:
            row = holder.get(DataGap, gap, with_for_update=True)
            assert row is not None
            pending = executor.submit(
                client.post, path, headers=auth, files=upload,
                data={"supplement_target_revision": revision},
            )
            wait_for_blocked_session(factory, backend_pid(holder))
            row.target_field = "reviewer"
            audit(holder, None, int(workspace), "ingestion.gap.update", int(gap),
                  after={"changed_fields": ["target_field"]})
        assert_status(pending.result(timeout=15), 409)
    assert not archived
    assert raw_objects(isolated_env, workspace) == before
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(DataGapSupplement)) == 0
        assert f"supplement_custom_{gap}" not in RawWorkspace(db.connection(), int(workspace)).layouts
    current = read_gap(client, auth, gap)
    assert current["target_field"] == "reviewer"
    assert current["supplement_target_revision"] != revision
    assert_status(client.post(
        path, headers=auth, files=upload,
        data={"supplement_target_revision": current["supplement_target_revision"]},
    ), 201)
    assert archived == [True]
    assert read_gap(client, auth, gap)["supplement_row_count"] == 1


@pytest.mark.usefixtures("warehouse_database")
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"), reason="需要实际 PostgreSQL 并发改绑",
)
def test_unbound_custom_gap_cannot_be_bound_until_its_archive_is_finalized(
    workspace_client: tuple[TestClient, ObjectId, Auth], monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, workspace, auth = workspace_client
    custom_gap_for_upload(client, auth)
    gap = create_gap(client, auth, workspace, "custom")["id"]
    path = f"{GAPS}/{gap}"
    revision = read_gap(client, auth, gap).get("supplement_target_revision", "baseline")
    state = client.app.state  # type: ignore[union-attr]
    put = state.storage_provider.put
    bind = {"target_table": "raw_sales_orders", "target_field": "reviewer"}
    blocked = []

    def attempt_binding_before_archive(*args, **kwargs):
        blocked.append(client.patch(path, headers=auth, json=bind).status_code)
        return put(*args, **kwargs)

    monkeypatch.setattr(state.storage_provider, "put", attempt_binding_before_archive)
    response = client.post(
        f"{path}/supplements", headers=auth,
        files={"file": ("supplement.csv", b"document_no,supplement_value\nA,Jane\n", CSV_MIME)},
        data={"supplement_target_revision": revision},
    )
    assert blocked == [409]
    assert_status(response, 201)
    assert read_gap(client, auth, gap)["target_field"] is None
    assert_status(client.patch(path, headers=auth, json=bind), 200)
    assert read_gap(client, auth, gap)["target_field"] == "reviewer"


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
