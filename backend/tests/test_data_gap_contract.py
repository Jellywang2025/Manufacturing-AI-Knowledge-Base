import csv
import io
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.infra.minio_client import LocalFsStorageProvider
from app.infra.raw_warehouse import TRACE
from tests.raw_warehouse_support import raw_at, rows_at
from tests.test_ingestion_quality_contract import (
    dimension_results,
    load_otc_workbook,
    quality_issues,
    restarted_admin_headers,
    run_quality_check,
    unprivileged_headers,
)
from tests.test_ingestion_raw_contract import (
    CSV_MIME,
    INGESTION,
    XLSX_MIME,
    Auth,
    record_id,
    records_from,
    xlsx_grids,
)
from tests.test_ingestion_raw_contract import workspace_client as ingestion_workspace_client
from tests.test_system_contract import (
    API,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_workspace,
    headers,
    persisted_rows,
)

GAPS = f"{INGESTION}/data-gaps"
RECEIPT = "missing_receipt_date"
ALLOCATION = "missing_production_allocation"
TEMPLATE_COLUMNS = {
    RECEIPT: {"shipment_no", "signed_date"},
    ALLOCATION: {"work_order_no", "sales_order_no", "allocated_qty"},
}
RECEIPT_ROW = {"shipment_no": "SH-02", "signed_date": "2026-05-17"}
ALLOCATION_ROW = {"work_order_no": "WO-03", "sales_order_no": "0040", "allocated_qty": 20}
SUPPLEMENT_COLUMNS = {"source_system", "raw_doc_no", "ingest_batch_id", "ingested_at"}
workspace_client = ingestion_workspace_client

type UploadFile = tuple[str, bytes, str]


def gap_payload(gap_type: str) -> dict[str, str]:
    return {
        "title": {
            RECEIPT: "客户回单未登记签收日期",
            ALLOCATION: "合产工单实际分配数量待补",
            "custom": "订单复核人未登记",
        }[gap_type],
        "gap_type": gap_type,
        "affected_scope": "试点客户近一个月的履约统计",
        "degradation_strategy": "暂按可追溯单据出数，在报表中提示受影响范围。",
        "owner_name": "车间数据经办人",
    }


def create_gap(client: TestClient, auth: Auth, workspace: ObjectId, gap_type: str) -> JsonObject:
    payload = gap_payload(gap_type)
    response = client.post(GAPS, headers=auth, json=payload)
    assert_status(response, 200, 201)
    gap = response.json()
    record_id(gap, "id")
    assert gap["workspace_id"] == workspace and gap["status"] == "OPEN"
    assert gap["supplement_row_count"] == 0 and "supplement_table" in gap
    for field, value in payload.items():
        assert gap[field] == value, f"新建缺口未返回 {field}"
    return gap


def read_gap(client: TestClient, auth: Auth, gap_id: ObjectId) -> JsonObject:
    response = client.get(f"{GAPS}/{gap_id}", headers=auth)
    assert_status(response, 200)
    return response.json()


def list_gaps(client: TestClient, auth: Auth) -> list[JsonObject]:
    response = client.get(GAPS, headers=auth)
    assert_status(response, 200)
    return records_from(response.json())


def export_template(
    client: TestClient, auth: Auth, gap_id: ObjectId, gap_type: str
) -> tuple[bytes, str, list[str]]:
    response = client.get(f"{GAPS}/{gap_id}/template", headers=auth, params={"format": "xlsx"})
    assert_status(response, 200)
    candidates = [
        (name, grid[0])
        for name, grid in xlsx_grids(response.content).items()
        if grid and TEMPLATE_COLUMNS[gap_type] <= set(grid[0])
    ]
    assert len(candidates) == 1, f"模板须有一张补录表，含 {TEMPLATE_COLUMNS[gap_type]}"
    sheet, columns = candidates[0]
    assert 3 <= len(columns) <= 5, f"补录表头须为 3–5 列：{columns}"
    assert all(column.strip() for column in columns) and len(columns) == len(set(columns))
    assert not SUPPLEMENT_COLUMNS.intersection(columns), "追溯字段由系统生成，无需经办人填写"
    return response.content, sheet, columns


def fill_template(
    template: tuple[bytes, str, list[str]], data: Mapping[str, str | int], file_format: str
) -> UploadFile:
    content, sheet, columns = template
    values = [data.get(column) for column in columns]
    if file_format == "csv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerow(values)
        return "业务补录.csv", stream.getvalue().encode("utf-8"), CSV_MIME

    output = io.BytesIO()
    with closing(load_workbook(io.BytesIO(content))) as workbook:
        for index, value in enumerate(values, start=1):
            workbook[sheet].cell(row=2, column=index, value=value)
        workbook.save(output)
    return "业务补录.xlsx", output.getvalue(), XLSX_MIME


def raw_objects(env: dict[str, str], workspace: ObjectId) -> set[str]:
    root = Path(env["STORAGE_LOCAL_ROOT"]) / "raw-uploads" / str(workspace)
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def audit_ids(tmp_path: Path) -> set[int]:
    return {row["id"] for row in persisted_rows(tmp_path, "sys_audit_log")}


def assert_scope_audit(
    tmp_path: Path,
    previous: set[int],
    workspace: ObjectId,
    actor: ObjectId,
    *resource_ids: ObjectId,
) -> None:
    resource_keys = {str(identifier) for identifier in resource_ids}
    assert any(
        row["id"] not in previous
        and row["workspace_id"] == workspace
        and row["user_id"] == actor
        and str(row["resource_id"]) in resource_keys
        and row["action"].strip()
        and row["created_at"]
        for row in persisted_rows(tmp_path, "sys_audit_log")
    ), f"操作须写入包含工作空间、经办人和资源 {resource_ids} 的审计记录"


def actor_id(client: TestClient, auth: Auth) -> ObjectId:
    response = client.get(f"{API}/auth/me", headers=auth)
    assert_status(response, 200)
    return response.json()["user_id"]


def assert_supplement_row(
    env: dict[str, str],
    workspace: ObjectId,
    table: str,
    expected: Mapping[str, str | int],
) -> ObjectId:
    with raw_at(env, workspace) as raw:
        _, _, name = table.rpartition(".")
        columns = (*TRACE, *raw.columns(name))
        assert SUPPLEMENT_COLUMNS <= set(columns), "补录行缺少强制追溯列"
        rows = [dict(zip(columns, row, strict=True)) for row in rows_at(raw, name, columns)]

    doc_field = "shipment_no" if "shipment_no" in expected else "work_order_no"
    doc_no = expected[doc_field]
    matches = [row for row in rows if row.get(doc_field) == doc_no]
    assert len(matches) == 1, f"补录表须保留 {doc_no} 的业务行"
    row = matches[0]
    aliases = {"signed_date": "customer_signed_at", "allocated_qty": "allocated_quantity"}
    for field, value in expected.items():
        actual = row.get(field, row.get(aliases.get(field, field)))
        if field == "signed_date":
            assert str(actual)[:10] == value, "签收日期落仓值与客户回单不一致"
        elif field == "allocated_qty":
            assert actual is not None and Decimal(str(actual)) == value, "分配数量落仓值错误"
        else:
            assert actual == value, f"补录行丢失业务单号 {value}"

    assert isinstance(row["source_system"], str) and row["source_system"].strip()
    assert isinstance(row["raw_doc_no"], str) and str(doc_no) in row["raw_doc_no"]
    assert row["ingested_at"] is not None
    datetime.fromisoformat(str(row["ingested_at"]))
    return record_id({"ingest_batch_id": row["ingest_batch_id"]}, "ingest_batch_id")


def test_ac07_data_gap_crud_and_audit_survive_restart(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        actor = actor_id(client, auth)

        before = audit_ids(tmp_path)
        gap = create_gap(client, auth, workspace, "custom")
        gap_id = record_id(gap, "id")
        assert_scope_audit(tmp_path, before, workspace, actor, gap_id)
        assert read_gap(client, auth, gap_id) == gap
        assert {item["id"] for item in list_gaps(client, auth)} == {gap_id}

        update = {
            "title": "订单复核人缺口待处理",
            "affected_scope": "本季度试点订单的履约复核",
            "degradation_strategy": "先按销售部门确认过的订单出数。",
            "owner_name": "销售主管",
        }
        before = audit_ids(tmp_path)
        patched = client.patch(f"{GAPS}/{gap_id}", headers=auth, json=update)
        assert_status(patched, 200, 204)
        assert_scope_audit(tmp_path, before, workspace, actor, gap_id)

    with open_client() as restarted:
        auth = restarted_admin_headers(restarted, isolated_env, workspace)
        detail = read_gap(restarted, auth, gap_id)
        assert detail["workspace_id"] == workspace and detail["gap_type"] == "custom"
        assert detail["status"] == "OPEN"
        listed = list_gaps(restarted, auth)
        assert len(listed) == 1 and listed[0]["id"] == gap_id
        for field, value in update.items():
            assert detail[field] == listed[0][field] == value, f"缺口的 {field} 未持久化"

        before = audit_ids(tmp_path)
        assert_status(restarted.delete(f"{GAPS}/{gap_id}", headers=auth), 200, 204)
        assert_scope_audit(tmp_path, before, workspace, actor, gap_id)

    with open_client() as restarted:
        auth = restarted_admin_headers(restarted, isolated_env, workspace)
        assert_status(restarted.get(f"{GAPS}/{gap_id}", headers=auth), 404, 410)
        assert list_gaps(restarted, auth) == []
        assert_scope_audit(tmp_path, before, workspace, actor, gap_id)


@pytest.mark.parametrize("gap_type", [RECEIPT, ALLOCATION])
def test_ac07_template_contains_only_three_to_five_business_columns(
    workspace_client: tuple[TestClient, ObjectId, Auth], gap_type: str
) -> None:
    client, workspace, auth = workspace_client
    gap_id = record_id(create_gap(client, auth, workspace, gap_type), "id")
    export_template(client, auth, gap_id, gap_type)


def upload_and_verify_supplement(
    client: TestClient,
    auth: Auth,
    workspace: ObjectId,
    env: dict[str, str],
    tmp_path: Path,
    gap_type: str,
    business_row: Mapping[str, str | int],
    file_format: str,
) -> tuple[ObjectId, str]:
    gap_id = record_id(create_gap(client, auth, workspace, gap_type), "id")
    template = export_template(client, auth, gap_id, gap_type)
    upload = fill_template(template, business_row, file_format)
    actor = actor_id(client, auth)
    previous_audit = audit_ids(tmp_path)
    previous_objects = raw_objects(env, workspace)
    response = client.post(f"{GAPS}/{gap_id}/supplements", headers=auth, files={"file": upload})
    assert_status(response, 200, 201, 204)

    provider = LocalFsStorageProvider(env["STORAGE_LOCAL_ROOT"])
    fresh_objects = raw_objects(env, workspace) - previous_objects
    assert any(provider.get("raw-uploads", workspace, key) == upload[1] for key in fresh_objects), (
        "原始补录文件须原样存入当前工作空间的 raw-uploads"
    )
    gap = read_gap(client, auth, gap_id)
    assert gap["supplement_row_count"] == 1
    table = gap["supplement_table"]
    assert isinstance(table, str) and table.strip(), "缺口须指向实际的补录表"
    batch_id = assert_supplement_row(env, workspace, table, business_row)
    assert_scope_audit(tmp_path, previous_audit, workspace, actor, gap_id, batch_id)
    return gap_id, table


def test_ac07_supplements_land_with_traceability_and_improve_quality(
    open_client: OpenClient, isolated_env: dict[str, str], tmp_path: Path
) -> None:
    receipt_issue = ("completeness", "raw_shipments", "SH-02", "customer_signed_at")
    allocation_issue = ("alignment", "raw_work_orders", "WO-03")
    unrelated_issue = ("alignment", "raw_sales_orders", "0040", "contract_no")
    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        auth = headers(token, workspace)
        load_otc_workbook(client, auth)
        baseline = run_quality_check(client, auth)
        assert quality_issues(baseline, *receipt_issue)
        assert quality_issues(baseline, *allocation_issue)
        assert quality_issues(baseline, *unrelated_issue)

        receipt_gap, receipt_table = upload_and_verify_supplement(
            client, auth, workspace, isolated_env, tmp_path, RECEIPT, RECEIPT_ROW, "xlsx"
        )
        after_receipt = run_quality_check(client, auth)
        assert not quality_issues(after_receipt, *receipt_issue)
        assert quality_issues(after_receipt, *allocation_issue)
        before_completeness = dimension_results(baseline)["completeness"]
        completeness = dimension_results(after_receipt)["completeness"]
        assert completeness["pass_rate"] > before_completeness["pass_rate"]
        assert completeness["issue_count"] < before_completeness["issue_count"]

        allocation_gap, allocation_table = upload_and_verify_supplement(
            client, auth, workspace, isolated_env, tmp_path, ALLOCATION, ALLOCATION_ROW, "csv"
        )

    with open_client() as restarted:
        auth = restarted_admin_headers(restarted, isolated_env, workspace)
        for gap_id, table, expected in (
            (receipt_gap, receipt_table, RECEIPT_ROW),
            (allocation_gap, allocation_table, ALLOCATION_ROW),
        ):
            persisted = read_gap(restarted, auth, gap_id)
            assert persisted["supplement_table"] == table and persisted["supplement_row_count"] == 1
            assert_supplement_row(isolated_env, workspace, table, expected)

        result = run_quality_check(restarted, auth)
        assert not quality_issues(result, *receipt_issue)
        assert not quality_issues(result, *allocation_issue)
        assert quality_issues(result, *unrelated_issue), "补录不能掩盖仍然存在的合同关联缺口"
        alignment = dimension_results(result)["alignment"]
        before_alignment = dimension_results(after_receipt)["alignment"]
        assert alignment["pass_rate"] > before_alignment["pass_rate"]
        assert alignment["issue_count"] < before_alignment["issue_count"]
        assert result["alignment_rate"] > max(
            baseline["alignment_rate"], after_receipt["alignment_rate"]
        )
        assert result["overall_score"] > baseline["overall_score"]
        assert len(result["issues"]) < len(baseline["issues"])


def test_ac07_workspaces_isolate_gap_details_mutations_templates_and_supplements(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        a = create_workspace(client, token, "factory-a", "工厂 A")["id"]
        b = create_workspace(client, token, "factory-b", "工厂 B")["id"]
        auth_a, auth_b = headers(token, a), headers(token, b)
        gap_a = create_gap(client, auth_a, a, RECEIPT)
        gap_b = create_gap(client, auth_b, b, ALLOCATION)
        assert gap_a["id"] != gap_b["id"]
        assert {gap["id"] for gap in list_gaps(client, auth_a)} == {gap_a["id"]}
        assert {gap["id"] for gap in list_gaps(client, auth_b)} == {gap_b["id"]}

        template = export_template(client, auth_a, gap_a["id"], RECEIPT)
        upload = fill_template(template, RECEIPT_ROW, "xlsx")
        a_objects, b_objects = raw_objects(isolated_env, a), raw_objects(isolated_env, b)
        with raw_at(isolated_env, a) as raw_a, raw_at(isolated_env, b) as raw_b:
            before_tables = (set(raw_a.layouts), set(raw_b.layouts))
        url = f"{GAPS}/{gap_a['id']}"
        assert_status(client.get(url, headers=auth_b), 403, 404)
        assert_status(client.patch(url, headers=auth_b, json={"title": "跨厂修改"}), 403, 404)
        assert_status(client.delete(url, headers=auth_b), 403, 404)
        assert_status(
            client.get(f"{url}/template", headers=auth_b, params={"format": "xlsx"}), 403, 404
        )
        assert_status(
            client.post(f"{url}/supplements", headers=auth_b, files={"file": upload}), 403, 404
        )
        assert read_gap(client, auth_a, gap_a["id"]) == gap_a
        assert read_gap(client, auth_b, gap_b["id"]) == gap_b
        assert raw_objects(isolated_env, a) == a_objects
        assert raw_objects(isolated_env, b) == b_objects
        with raw_at(isolated_env, a) as raw_a, raw_at(isolated_env, b) as raw_b:
            assert (set(raw_a.layouts), set(raw_b.layouts)) == before_tables


def test_ac07_enterprise_role_without_permissions_cannot_create_or_list_gaps(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    client, workspace, auth = workspace_client
    employee = unprivileged_headers(client, auth, workspace, "gap-viewer")
    assert_status(client.post(GAPS, headers=employee, json=gap_payload(RECEIPT)), 403)
    assert_status(client.get(GAPS, headers=employee), 403)
    assert list_gaps(client, auth) == []


def test_ac07_enterprise_role_without_permissions_cannot_read_or_change_a_gap(
    workspace_client: tuple[TestClient, ObjectId, Auth], isolated_env: dict[str, str]
) -> None:
    client, workspace, auth = workspace_client
    employee = unprivileged_headers(client, auth, workspace, "gap-viewer")
    gap = create_gap(client, auth, workspace, RECEIPT)
    url = f"{GAPS}/{gap['id']}"
    upload = fill_template(export_template(client, auth, gap["id"], RECEIPT), RECEIPT_ROW, "csv")
    previous_objects = raw_objects(isolated_env, workspace)
    assert_status(client.get(url, headers=employee), 403)
    assert_status(client.patch(url, headers=employee, json={"title": "未经授权的修改"}), 403)
    assert_status(client.delete(url, headers=employee), 403)
    assert_status(client.get(f"{url}/template", headers=employee, params={"format": "xlsx"}), 403)
    assert_status(client.post(f"{url}/supplements", headers=employee, files={"file": upload}), 403)
    assert read_gap(client, auth, gap["id"]) == gap
    assert raw_objects(isolated_env, workspace) == previous_objects


def test_ac01_bound_custom_gap_rechecks_same_order_and_respects_original(
    workspace_client: tuple[TestClient, ObjectId, Auth],
) -> None:
    from tests.test_ingestion_raw_contract import UPLOADS

    client, _, auth = workspace_client
    upload = client.post(
        UPLOADS, headers=auth,
        data={"source_system": "合成 ERP", "target_table": "raw_sales_orders",
              "doc_no_column": "sales_order_no"},
        files={"file": ("orders.csv", (
            b"sales_order_no,order_amount,promised_date\nA,12.30,\nB,8.00,2026-05-23\n"
        ), CSV_MIME)},
    )
    assert upload.status_code == 201
    response = client.post(GAPS, headers=auth, json=gap_payload("custom") | {
        "target_table": "raw_sales_orders", "target_field": "promised_date",
    })
    assert response.status_code == 201
    gap_id = response.json()["id"]
    before = run_quality_check(client, auth)
    assert quality_issues(before, "completeness", "raw_sales_orders", "A", "promised_date")
    reviewed = read_gap(client, auth, gap_id)
    supplied = client.post(
        f"{GAPS}/{gap_id}/supplements", headers=auth,
        data={"supplement_target_revision": reviewed["supplement_target_revision"]},
        files={"file": ("valid.csv", b"document_no,supplement_value\nA,2026-05-29\nB,invalid\n",
                        CSV_MIME)},
    )
    assert supplied.status_code == 201
    after = client.get(f"{INGESTION}/quality/checks/latest", headers=auth)
    assert after.status_code == 200
    assert after.json()["id"] > before["id"]
    assert not quality_issues(after.json(), "completeness", "raw_sales_orders", "A", "promised_date")
    assert not quality_issues(after.json(), "accuracy", "raw_sales_orders", "B", "promised_date")
