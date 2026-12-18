import os
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion import reconciliation_service
from app.modules.ingestion.data_gap_service import QUALITY_WRITE_KEY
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
    LATEST,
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
