from fastapi.testclient import TestClient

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
    load_otc_workbook,
    quality_issues,
    run_quality_check,
)
from tests.test_ingestion_raw_contract import BATCHES, CSV_MIME, UPLOADS, Auth
from tests.test_ingestion_raw_contract import workspace_client as ingestion_workspace_client
from tests.test_system_contract import ObjectId, assert_status

workspace_client = ingestion_workspace_client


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
