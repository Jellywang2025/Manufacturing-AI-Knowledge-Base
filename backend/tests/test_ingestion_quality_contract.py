import csv
import io
import re

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from tests.test_ingestion_raw_contract import (
    FIXTURE_DIR,
    INGESTION,
    UPLOADS,
    XLSX_MIME,
    Auth,
    record_id,
    records_from,
    xlsx_grids,
)
from tests.test_ingestion_raw_contract import workspace_client as ingestion_workspace_client
from tests.test_system_contract import (
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

CHECKS = f"{INGESTION}/quality/checks"
LATEST = f"{CHECKS}/latest"
RECONCILIATION = f"{INGESTION}/quality/reconciliation"
EXPORT = f"{RECONCILIATION}/export"
OTC_SHEETS = (
    ("customers", "customer_no", 3),
    ("contracts", "contract_no", 3),
    ("opportunities", "opportunity_no", 3),
    ("sales_orders", "sales_order_no", 5),
    ("work_orders", "work_order_no", 3),
    ("production_allocations", "allocation_no", 3),
    ("shipments", "shipment_no", 3),
    ("invoices", "invoice_no", 3),
    ("payments", "payment_no", 3),
)
DIMENSIONS = {
    "completeness",
    "consistency",
    "timeliness",
    "accuracy",
    "uniqueness",
    "alignment",
}
KNOWN_ISSUES = (
    ("completeness", "raw_shipments", "SH-02", "customer_signed_at"),
    ("completeness", "raw_sales_orders", "0040", "promised_date"),
    ("accuracy", "raw_invoices", "INV-03", "invoice_amount"),
    ("uniqueness", "raw_sales_orders", "0012", "sales_order_no"),
    ("alignment", "raw_sales_orders", "0040", "contract_no"),
    ("alignment", "raw_work_orders", "WO-03", None),
)
STACK_TEXT = re.compile(r"Traceback|Exception|SELECT\s|SQL", re.IGNORECASE)
CHINESE = re.compile(r"[\u3400-\u9fff]")
workspace_client = ingestion_workspace_client


def load_otc_workbook(client: TestClient, auth: Auth) -> None:
    workbook = FIXTURE_DIR / "otc-workbook.xlsx"
    content = workbook.read_bytes()
    for sheet, doc_column, count in OTC_SHEETS:
        table = f"raw_{sheet}"
        response = client.post(
            UPLOADS,
            headers=auth,
            files={"file": (workbook.name, content, XLSX_MIME)},
            data={
                "source_system": "fixture-erp",
                "target_table": table,
                "sheet_name": sheet,
                "doc_no_column": doc_column,
            },
        )
        assert_status(response, 200, 201)
        batch = response.json()
        assert batch["target_table"] == table and batch["row_count"] == count, sheet


def run_quality_check(client: TestClient, auth: Auth) -> JsonObject:
    response = client.post(CHECKS, headers=auth)
    assert_status(response, 200, 201)
    return response.json()


def dimension_results(run: JsonObject) -> dict[str, JsonObject]:
    return {entry["code"]: entry for entry in run["dimensions"]}


def quality_issues(
    run: JsonObject, dimension: str, table: str, doc_no: str, field: str | None = None
) -> list[JsonObject]:
    return [
        issue
        for issue in run["issues"]
        if (issue["dimension"], issue["table_name"], issue["raw_doc_no"])
        == (dimension, table, doc_no)
        and (field is None or issue["field_name"] == field)
    ]


def restarted_admin_headers(client: TestClient, env: dict[str, str], workspace: ObjectId) -> Auth:
    token = login(client, env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)["access_token"]
    return headers(token, workspace)


def unprivileged_headers(
    client: TestClient, admin_auth: Auth, workspace: ObjectId, username: str
) -> Auth:
    department = create_department(client, admin_auth, "业务部门")["id"]
    role = create_role(client, admin_auth, role_payload("ALL"))["id"]
    create_employee(client, admin_auth, employee_payload(username, department, role))
    token = login(client, username, EMPLOYEE_PASSWORD)["access_token"]
    return headers(token, workspace)


def quality_history(client: TestClient, auth: Auth) -> list[JsonObject]:
    response = client.get(CHECKS, headers=auth)
    assert_status(response, 200)
    return records_from(response.json())


def reconciliation_items(
    client: TestClient, auth: Auth, run_id: ObjectId | None = None
) -> list[JsonObject]:
    params = {"run_id": run_id} if run_id is not None else {}
    response = client.get(RECONCILIATION, params=params, headers=auth)
    assert_status(response, 200)
    assert isinstance(response.json(), list), "白话核对单须返回数组"
    return records_from(response.json())


def assert_plain_text(value: str) -> None:
    assert isinstance(value, str) and CHINESE.search(value), f"须有中文业务表述：{value!r}"
    assert not STACK_TEXT.search(value), f"泄露技术堆栈：{value!r}"


def choices(item: JsonObject) -> list[tuple[str, str]]:
    options = item["options"]
    assert isinstance(options, list) and len(options) >= 2, "每题须有至少两个选项"
    results: list[tuple[str, str]] = []
    for option in options:
        if isinstance(option, str):
            results.append((option, option))
        else:
            assert isinstance(option, dict)
            assert isinstance(option.get("value"), str) and option["value"].strip()
            results.append((option["value"], option["label"]))
    for value, label in results:
        assert_plain_text(label)
        assert not STACK_TEXT.search(value), f"选项含技术堆栈：{value!r}"
    assert len({value for value, _ in results}) == len(results)
    assert len({label.strip() for _, label in results}) == len(results)
    return results


def assert_percentage(value: float) -> None:
    assert type(value) in (int, float) and 0 <= value <= 100, f"百分比超出 0–100：{value!r}"


def test_ac06_quality_check_locates_known_otc_anomalies(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, workspace, auth = workspace_client
    load_otc_workbook(client, auth)
    run = run_quality_check(client, auth)

    record_id(run, "id")
    assert run["workspace_id"] == workspace
    assert_percentage(run["overall_score"])
    assert_percentage(run["alignment_rate"])
    assert 0 < run["overall_score"] < 100 and 0 < run["alignment_rate"] < 100
    assert isinstance(run["dimensions"], list) and len(run["dimensions"]) == len(DIMENSIONS)
    dimensions = dimension_results(run)
    assert dimensions.keys() == DIMENSIONS
    for entry in dimensions.values():
        assert isinstance(entry["name"], str) and entry["name"].strip()
        assert_percentage(entry["pass_rate"])
        total, count = entry["total_count"], entry["issue_count"]
        assert type(total) is int and type(count) is int and 0 <= count <= total

    issues = run["issues"]
    assert isinstance(issues, list) and issues
    assert len({record_id(issue, "id") for issue in issues}) == len(issues)
    for issue in issues:
        assert issue["dimension"] in DIMENSIONS
        for field in ("table_name", "raw_doc_no", "field_name", "issue_type"):
            assert isinstance(issue[field], str) and issue[field].strip(), (field, issue)
        assert_plain_text(issue["plain_summary"])
    for dimension, table, doc_no, field in KNOWN_ISSUES:
        assert quality_issues(run, dimension, table, doc_no, field), (
            dimension,
            table,
            doc_no,
            field,
        )
        assert dimensions[dimension]["issue_count"] > 0
        assert dimensions[dimension]["pass_rate"] < 100
    assert not quality_issues(run, "completeness", "raw_shipments", "SH-01", "customer_signed_at")
    assert not quality_issues(run, "accuracy", "raw_invoices", "INV-01", "invoice_amount")


def test_ac06_quality_history_and_latest_survive_restart(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        load_otc_workbook(client, auth)
        first = run_quality_check(client, auth)
        second = run_quality_check(client, auth)
        first_id, second_id = record_id(first, "id"), record_id(second, "id")
        assert first_id != second_id, "每次体检须保留独立运行记录"

    with open_client() as restarted:
        auth = restarted_admin_headers(restarted, isolated_env, workspace)
        latest = restarted.get(LATEST, headers=auth)
        assert_status(latest, 200)
        result = latest.json()
        for key in (
            "id",
            "workspace_id",
            "overall_score",
            "alignment_rate",
            "dimensions",
            "issues",
        ):
            assert result[key] == second[key], f"重启后最新体检的 {key} 与原记录不符"
        history = quality_history(restarted, auth)
        assert len(history) == 2
        assert {record_id(run, "id") for run in history} == {first_id, second_id}
        assert all(run["workspace_id"] == workspace for run in history)


def test_ac06_reconciliation_samples_located_issues_as_plain_business_choices(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, _, auth = workspace_client
    load_otc_workbook(client, auth)
    run = run_quality_check(client, auth)
    run_id = record_id(run, "id")
    located = {
        (issue["issue_type"], issue["table_name"], issue["raw_doc_no"]) for issue in run["issues"]
    }
    items = reconciliation_items(client, auth, run_id)
    assert min(5, len(located)) <= len(items) <= min(10, len(run["issues"]))
    assert {record_id(item, "id") for item in reconciliation_items(client, auth)} == {
        record_id(item, "id") for item in items
    }
    assert len({record_id(item, "id") for item in items}) == len(items)
    assert len({item["issue_type"] for item in items}) >= 2, "样本须覆盖不同异常类型"
    for item in items:
        assert item["run_id"] == run_id
        assert (item["issue_type"], item["table_name"], item["raw_doc_no"]) in located
        assert item["status"] == "PENDING" and item["selected_option"] in (None, "")
        assert "business_note" in item
        assert_plain_text(item["question"])
        choices(item)

    latest_id = record_id(run_quality_check(client, auth), "id")
    latest = reconciliation_items(client, auth)
    assert latest and all(item["run_id"] == latest_id for item in latest)
    assert reconciliation_items(client, auth, run_id) == items


def test_ac06_reconciliation_confirmation_and_optional_note_survive_restart(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        load_otc_workbook(client, auth)
        run_id = record_id(run_quality_check(client, auth), "id")
        items = reconciliation_items(client, auth, run_id)
        assert len(items) >= 2
        expected = {}
        for item, note in zip(items[:2], ("经办人已核对原始单据。", None), strict=True):
            item_id = record_id(item, "id")
            payload = {"selected_option": choices(item)[0][0]}
            if note is not None:
                payload["business_note"] = note
            updated = client.patch(f"{RECONCILIATION}/{item_id}", headers=auth, json=payload)
            assert_status(updated, 200, 204)
            expected[item_id] = payload

    with open_client() as restarted:
        auth = restarted_admin_headers(restarted, isolated_env, workspace)
        persisted = {item["id"]: item for item in reconciliation_items(restarted, auth, run_id)}
        for item_id, payload in expected.items():
            item = persisted[item_id]
            assert item["run_id"] == run_id and item["status"] == "CONFIRMED"
            for field, value in payload.items():
                assert item[field] == value, f"重启后丢失核对单字段 {field}"


def export_rows(response: Response, file_format: str) -> list[list[str]]:
    assert_status(response, 200)
    if file_format == "csv":
        return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig")), strict=True))
    return [row for grid in xlsx_grids(response.content).values() for row in grid]


@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
def test_ac06_reconciliation_export_preserves_questions_document_numbers_and_choices(
    workspace_client: tuple[TestClient, ObjectId, Auth], file_format: str
) -> None:
    client, _, auth = workspace_client
    load_otc_workbook(client, auth)
    run_id = record_id(run_quality_check(client, auth), "id")
    items = reconciliation_items(client, auth, run_id)
    assert items
    for params in ({"format": file_format, "run_id": run_id}, {"format": file_format}):
        rows = export_rows(client.get(EXPORT, params=params, headers=auth), file_format)
        assert len(rows) >= len(items) + 1, "导出须含表头与核对明细"
        assert not STACK_TEXT.search("\n".join("\t".join(row) for row in rows))
        for item in items:
            labels = [label for _, label in choices(item)]
            assert any(
                item["raw_doc_no"] in row
                and item["question"] in row
                and all(label in "\n".join(row) for label in labels)
                for row in rows
            ), f"导出缺少单号 {item['raw_doc_no']} 的原问题或业务选项"


def test_ac06_workspaces_isolate_quality_results_reconciliation_and_exports(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        a = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        b = create_workspace(client, token, "factory-b", "工厂 B")["id"]
        auth_a, auth_b = headers(token, a), headers(token, b)
        load_otc_workbook(client, auth_a)
        run_id = record_id(run_quality_check(client, auth_a), "id")
        items = reconciliation_items(client, auth_a, run_id)
        assert items
        item = items[0]

        assert quality_history(client, auth_b) == []
        latest = client.get(LATEST, headers=auth_b)
        assert_status(latest, 200, 403, 404)
        if latest.status_code == 200:
            assert latest.json() is None, "工厂 B 无体检运行，不应返回工厂 A 的最新结果"
        assert reconciliation_items(client, auth_b) == []
        cross_run = {"run_id": run_id}
        assert_status(client.get(RECONCILIATION, headers=auth_b, params=cross_run), 403, 404)
        assert_status(
            client.get(EXPORT, headers=auth_b, params={**cross_run, "format": "csv"}), 403, 404
        )
        assert_status(
            client.patch(
                f"{RECONCILIATION}/{item['id']}",
                headers=auth_b,
                json={"selected_option": choices(item)[0][0]},
            ),
            403,
            404,
        )
        assert reconciliation_items(client, auth_a, run_id) == items


def test_ac06_enterprise_role_without_permission_cannot_run_checks(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, workspace, auth = workspace_client
    employee = unprivileged_headers(client, auth, workspace, "quality-viewer")
    assert_status(client.post(CHECKS, headers=employee), 403)
    assert quality_history(client, auth) == []


def test_ac06_enterprise_role_without_permission_cannot_confirm_reconciliation(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, workspace, auth = workspace_client
    load_otc_workbook(client, auth)
    employee = unprivileged_headers(client, auth, workspace, "quality-viewer")
    run_id = record_id(run_quality_check(client, auth), "id")
    items = reconciliation_items(client, auth, run_id)
    assert items
    item = items[0]
    denied = client.patch(
        f"{RECONCILIATION}/{item['id']}",
        headers=employee,
        json={"selected_option": choices(item)[0][0]},
    )
    assert_status(denied, 403)
    assert reconciliation_items(client, auth, run_id) == items
