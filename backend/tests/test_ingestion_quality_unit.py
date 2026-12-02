from fastapi.testclient import TestClient

from tests.test_ingestion_quality_contract import (
    CHECKS,
    RECONCILIATION,
    dimension_results,
    load_otc_workbook,
    quality_issues,
    reconciliation_items,
    run_quality_check,
)
from tests.test_ingestion_raw_contract import CSV_MIME, UPLOADS, Auth
from tests.test_ingestion_raw_contract import workspace_client as ingestion_workspace_client
from tests.test_system_contract import ObjectId, assert_status

workspace_client = ingestion_workspace_client


def test_quality_counts_each_required_field_and_excess_duplicate_once(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, _, auth = workspace_client
    file = b"customer_no,customer_name\n0001,first\n0001,\n0002,second\n"
    uploaded = client.post(
        UPLOADS,
        headers=auth,
        files={"file": ("customers.csv", file, CSV_MIME)},
        data={"source_system": "CRM", "target_table": "raw_CUSTOMERS"},
    )
    assert_status(uploaded, 201)
    result = run_quality_check(client, auth)
    dimensions = dimension_results(result)
    assert dimensions["completeness"] == {
        "code": "completeness",
        "name": "完整性",
        "pass_rate": 83.33,
        "total_count": 6,
        "issue_count": 1,
    }
    assert dimensions["uniqueness"]["total_count"] == 3
    assert dimensions["uniqueness"]["pass_rate"] == 66.67
    assert dimensions["timeliness"]["total_count"] == 0
    assert result["overall_score"] == 75
    assert len(quality_issues(result, "uniqueness", "raw_customers", "0001", "customer_no")) == 1


def test_invalid_confirmation_leaves_question_pending(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, _, auth = workspace_client
    load_otc_workbook(client, auth)
    run_id = run_quality_check(client, auth)["id"]
    item, *_ = reconciliation_items(client, auth, run_id)
    response = client.patch(
        f"{RECONCILIATION}/{item['id']}", headers=auth, json={"selected_option": "自填选项"}
    )
    assert_status(response, 422)
    assert reconciliation_items(client, auth, run_id)[0]["status"] == "PENDING"


def test_empty_workspace_does_not_report_all_clear(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, _, auth = workspace_client
    result = run_quality_check(client, auth)
    assert result["overall_score"] == 0
    assert result["alignment_rate"] == 0
    assert all(entry["total_count"] == 0 for entry in result["dimensions"])
    assert client.get(f"{CHECKS}/latest", headers=auth).json()["id"] == result["id"]
