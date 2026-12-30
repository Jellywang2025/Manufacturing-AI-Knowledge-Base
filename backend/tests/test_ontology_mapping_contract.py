"""Spec-02 工单 #11，AC-01。通过工作台使用的 HTTP 接口验收。

使用真实工作空间、上传批次与 DuckDB。映射接口归于 /api/v1/ontology/mappings，
实时校验请求承载草稿，保存请求建立独立可回读的生效快照。
"""

import io
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from httpx import Client
from openpyxl import Workbook

from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_ingestion_raw_contract import (
    DATASOURCES,
    FIXTURE_DIR,
    UPLOADS,
    XLSX_MIME,
    Auth,
    create_datasource,
    datasource_payload,
)
from tests.test_system_contract import (
    API,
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

MAPPINGS = f"{API}/ontology/mappings"
VERSIONS = f"{MAPPINGS}/versions"
EXPECTED_OBJECTS = {
    "customers",
    "contracts",
    "opportunities",
    "sales_orders",
    "work_orders",
    "production_allocations",
    "shipments",
    "invoices",
    "payments",
}
EXPECTED_PATHS = {"direct", "framework", "make_to_order", "merged"}

type Cell = str | int | None
type Rows = list[tuple[Cell, ...]]
type Factories = tuple[TestClient, Auth, Auth]
type LandedSources = tuple[tuple[str, tuple[str, ...], ObjectId], ...]


def factory_ids(fixture: Factories) -> tuple[int, int]:
    _, direct, merged = fixture
    return int(direct["X-Workspace-Id"]), int(merged["X-Workspace-Id"])


@pytest.fixture
def factories(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[Factories]:
    def provision(client: TestClient) -> Factories:
        direct, merged = provision_factories(client, isolated_env)
        return client, direct, merged

    def bind(client: TestClient, spaces: tuple[int, int]) -> Factories:
        session = login(client, isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        token = session["access_token"]
        return client, headers(token, spaces[0]), headers(token, spaces[1])

    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, "mapping",
        provision, factory_ids, bind,
    ) as prepared:
        yield prepared


def provision_factories(client: TestClient, env: dict[str, str]) -> tuple[Auth, Auth]:
    token = admin_token(client, env)
    direct = create_workspace(client, token, "direct-factory", "按单生产工厂")
    merged = create_workspace(client, token, "merged-factory", "合产工厂")
    return headers(token, direct["id"]), headers(token, merged["id"])


def land_sheet(
    client: TestClient | Client,
    auth: Auth,
    name: str,
    columns: list[str],
    rows: Rows,
) -> ObjectId:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = name
    sheet.append(columns)
    for row in rows:
        sheet.append(row)
    with io.BytesIO() as stream:
        book.save(stream)
        content = stream.getvalue()

    response = client.post(
        UPLOADS,
        headers=auth,
        files={"file": (f"{name}.xlsx", content, XLSX_MIME)},
        data={
            "source_system": "工厂台账",
            "target_table": f"raw_{name}",
            "sheet_name": name,
            "doc_no_column": columns[0],
        },
    )
    assert_status(response, 201)
    batch = response.json()
    assert batch["target_table"] == f"raw_{name}" and batch["row_count"] == len(rows)
    return batch["batch_id"]


def land_mapping_sources(
    client: TestClient,
    auth: Auth,
    *,
    merged: bool,
    allocated_second: int = 30,
) -> LandedSources:
    contract = "framework" if merged else "direct"
    production = "merged" if merged else "make_to_order"
    sales: Rows = [("0007", "HT-01", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12")]
    if merged:
        sales.append(("0012", "HT-01", "CRM-01", "C-01", "P-01", 40, 400, "2026-05-18"))
    work: Rows = [
        (
            "WO-01",
            production,
            None if merged else "0007",
            "P-01",
            100 if merged else 60,
            "2026-05-11",
        )
    ]
    if merged:
        work.append(("WO-02", production, None, "P-01", 23, "2026-05-12"))

    # 一厂采用直接合同，另一厂用同一框架合同执行两批订单。
    sheets: dict[str, tuple[str, Rows]] = {
        "customers": ("customer_no customer_name", [("C-01", "脱敏客户甲")]),
        "contracts": (
            "contract_no customer_no contract_type signed_date contract_amount",
            [("HT-01", "C-01", contract, "2026-05-01", 1000 if merged else 600)],
        ),
        "opportunities": (
            "opportunity_no customer_no 手工合同号 opportunity_status",
            [("CRM-01", "C-01", "HT-01", "已转项目")],
        ),
        "sales_orders": (
            (
                "sales_order_no contract_no opportunity_no customer_no product_code "
                "order_quantity order_amount promised_date"
            ),
            sales,
        ),
        "sales_order_lines": (
            "line_no 归属订单号 product_code order_quantity",
            [("LINE-01", "0007", "P-01", 60)],
        ),
        "work_orders": (
            "work_order_no production_mode 销售单号 product_code completed_quantity completed_date",
            work,
        ),
        "shipments": (
            "shipment_no sales_order_no shipped_quantity shipped_date customer_signed_at",
            [("SH-01", "0007", 30, "2026-05-11", "2026-05-12")],
        ),
        "invoices": (
            "invoice_no contract_no sales_order_no invoice_date invoice_amount",
            [("INV-01", "HT-01", "0007", "2026-05-12", 300)],
        ),
        "payments": (
            "payment_no invoice_no contract_no payment_date payment_amount",
            [("PAY-01", "INV-01", "HT-01", "2026-05-13", 300)],
        ),
    }
    if merged:
        sheets["production_allocations"] = (
            "allocation_no 分货工单号 分货订单号 分配件数",
            [("AL-01", "WO-01", "0007", 60), ("AL-02", "WO-01", "0012", allocated_second)],
        )

    sources = []
    for table, (headings, rows) in sheets.items():
        columns = headings.split()
        batch = land_sheet(client, auth, table, columns, rows)
        sources.append((table, tuple(columns), batch))
    return tuple(sources)


def mapping_draft(sources: LandedSources, *, merged: bool) -> JsonObject:
    field_names = {
        "手工合同号": "contract_no",
        "销售单号": "sales_order_no",
        "归属订单号": "sales_order_no",
        "分货订单号": "sales_order_no",
        "分货工单号": "work_order_no",
        "分配件数": "allocated_quantity",
    }
    bindings: list[JsonObject] = []
    for table, columns, batch in sources:
        binding: JsonObject = {
            "object": "sales_orders" if table == "sales_order_lines" else table,
            "source": {"table_name": f"raw_{table}"},
            "kind": "main",
            "fields": {field_names.get(column, column): column for column in columns},
        }
        if table in {"opportunities", "production_allocations"}:
            binding["source"].update(batch_id=batch, sheet_name=table)
        if table == "sales_order_lines":
            binding["kind"] = "detail"
        if table == "production_allocations":
            binding["kind"] = "bridge"
        bindings.append(binding)

    def join(table: str, column: str, target: str, key: str) -> JsonObject:
        return {
            "from_table": f"raw_{table}",
            "from_column": column,
            "to_table": f"raw_{target}",
            "to_column": key,
        }

    joins = [
        join("opportunities", "手工合同号", "contracts", "contract_no"),
        join("sales_orders", "contract_no", "contracts", "contract_no"),
        join("sales_order_lines", "归属订单号", "sales_orders", "sales_order_no"),
    ]
    if merged:
        joins.extend(
            [
                join("sales_orders", "opportunity_no", "opportunities", "opportunity_no"),
                join("production_allocations", "分货工单号", "work_orders", "work_order_no"),
                join("production_allocations", "分货订单号", "sales_orders", "sales_order_no"),
            ]
        )
    else:
        joins.append(join("work_orders", "销售单号", "sales_orders", "sales_order_no"))
    paths = ["framework", "merged"] if merged else ["direct", "make_to_order"]
    return {"enabled_paths": paths, "bindings": bindings, "joins": joins}


def landed_mapping(
    client: TestClient,
    auth: Auth,
    *,
    merged: bool,
    allocated_second: int = 30,
) -> JsonObject:
    sources = land_mapping_sources(client, auth, merged=merged, allocated_second=allocated_second)
    return mapping_draft(sources, merged=merged)


def validate(client: TestClient, auth: Auth, mapping: JsonObject) -> JsonObject:
    response = client.post(f"{MAPPINGS}/validate", headers=auth, json=mapping)
    assert_status(response, 200)
    return response.json()


def activate(client: TestClient, auth: Auth, mapping: JsonObject) -> JsonObject:
    response = client.post(VERSIONS, headers=auth, json=mapping)
    assert_status(response, 201)
    return response.json()


def versions(client: TestClient, auth: Auth) -> list[JsonObject]:
    response = client.get(VERSIONS, headers=auth)
    assert_status(response, 200)
    return response.json()


def assert_yaml_matches(content: str, mapping: JsonObject) -> None:
    rendered = yaml.safe_load(content)
    assert set(rendered["enabled_paths"]) == set(mapping["enabled_paths"])
    for key in ("bindings", "joins"):
        assert len(rendered[key]) == len(mapping[key])
        for item in mapping[key]:
            assert item in rendered[key]


def test_ac01_builtin_templates_cover_otc_objects_and_actual_paths(factories: Factories) -> None:
    client, auth, _ = factories
    response = client.get(f"{MAPPINGS}/templates", headers=auth)
    assert_status(response, 200)
    template = response.json()
    assert {item["code"] for item in template["objects"]} >= EXPECTED_OBJECTS
    assert {item["code"] for item in template["paths"]} >= EXPECTED_PATHS


def test_ac01_sources_expose_workspace_duckdb_columns_and_excel_provenance(
    factories: Factories, tmp_path: Path
) -> None:
    client, auth, other = factories
    source = tmp_path / "otc-source.sqlite3"
    shutil.copyfile(FIXTURE_DIR / source.name, source)
    source_id = create_datasource(client, auth, datasource_payload(source)).json()["datasource_id"]
    landed = client.post(
        f"{DATASOURCES}/{source_id}/sync",
        headers=auth,
        json={
            "query": "SELECT sales_order_no, customer_no FROM sales_orders",
            "target_table": "raw_erp_orders",
            "doc_no_column": "sales_order_no",
        },
    )
    assert_status(landed, 201)
    batch = land_sheet(
        client,
        auth,
        "crm_contract_keys",
        ["商机原编号", "手工合同号"],
        [("CRM-01", "HT-001")],
    )

    response = client.get(f"{MAPPINGS}/sources", headers=auth)
    assert_status(response, 200)
    tables = {item["table_name"]: item for item in response.json()}
    assert set(tables["raw_erp_orders"]["columns"]) >= {"sales_order_no", "customer_no"}
    excel = tables["raw_crm_contract_keys"]
    assert set(excel["columns"]) >= {"商机原编号", "手工合同号"}
    matching_sheet = next(item for item in excel["excel_sources"] if item["batch_id"] == batch)
    assert matching_sheet["filename"] == "crm_contract_keys.xlsx"
    assert matching_sheet["sheet_name"] == "crm_contract_keys"

    other_sources = client.get(f"{MAPPINGS}/sources", headers=other)
    assert_status(other_sources, 200)
    assert {item["table_name"] for item in other_sources.json()}.isdisjoint(tables)


def test_ac01_make_to_order_activates_without_an_allocation_table(factories: Factories) -> None:
    client, auth, _ = factories
    mapping = landed_mapping(client, auth, merged=False)
    result = validate(client, auth, mapping)
    assert result["valid"] is True, result["issues"]
    assert result["coverage"]["mapped"] == result["coverage"]["required"] > 0
    assert_yaml_matches(result["yaml"], mapping)
    assert versions(client, auth) == [], "校验草稿不得提前产生生效版本"
    saved = activate(client, auth, mapping)
    assert_yaml_matches(saved["yaml"], mapping)
    assert [item["id"] for item in versions(client, auth)] == [saved["id"]]


@pytest.mark.parametrize("problem", ["缺分配记录绑定", "缺分配订单键"])
def test_ac01_merged_production_requires_both_sides_of_the_bridge(
    factories: Factories,
    problem: str,
) -> None:
    client, _, auth = factories
    mapping = landed_mapping(client, auth, merged=True)
    if problem == "缺分配记录绑定":
        mapping["bindings"] = [item for item in mapping["bindings"] if item["kind"] != "bridge"]
    else:
        mapping["joins"] = [
            item for item in mapping["joins"] if item["from_column"] != "分货订单号"
        ]
    result = validate(client, auth, mapping)
    assert result["valid"] is False
    assert any("分配" in issue["message"] for issue in result["issues"])
    assert_status(client.post(VERSIONS, headers=auth, json=mapping), 409, 422)
    assert versions(client, auth) == []


def test_ac01_merged_production_only_reports_explicit_quantities_and_remainder(
    factories: Factories,
) -> None:
    client, _, auth = factories
    mapping = landed_mapping(client, auth, merged=True)
    result = validate(client, auth, mapping)
    assert result["valid"] is True, result["issues"]
    assert result["coverage"]["mapped"] == result["coverage"]["required"] > 0
    orders = {item["work_order_no"]: item for item in result["allocation_preview"]}
    for work_order, (total, expected, pending) in {
        "WO-01": (100, {"0007": 60, "0012": 30}, 10),
        "WO-02": (23, {}, 23),
    }.items():
        preview = orders[work_order]
        allocations = preview["allocations"]
        assert {item["sales_order_no"]: item["allocated_quantity"] for item in allocations} == (
            expected
        )
        assert preview["completed_quantity"] == total
        assert preview["unallocated_quantity"] == pending
        assert preview["unallocated_label"] == "待分配"
        assert sum(item["allocated_quantity"] for item in allocations) + pending == total
    assert_yaml_matches(activate(client, auth, mapping)["yaml"], mapping)


def test_ac01_overallocation_is_an_explicit_validation_error(factories: Factories) -> None:
    client, _, auth = factories
    mapping = landed_mapping(client, auth, merged=True, allocated_second=41)
    result = validate(client, auth, mapping)
    assert any(
        "WO-01" in issue["message"] and "分配" in issue["message"] for issue in result["issues"]
    )
    for item in result["allocation_preview"]:
        pending = item["unallocated_quantity"]
        allocated = sum(row["allocated_quantity"] for row in item["allocations"])
        assert pending >= 0 and allocated + pending == item["completed_quantity"]


def test_ac01_real_column_validation_updates_coverage_and_yaml(factories: Factories) -> None:
    client, auth, _ = factories
    mapping = landed_mapping(client, auth, merged=False)
    complete = validate(client, auth, mapping)
    assert complete["valid"] is True
    work = next(item for item in mapping["bindings"] if item["object"] == "work_orders")
    work["fields"]["work_order_no"] = "不存在的工单编号列"
    invalid = validate(client, auth, mapping)
    assert invalid["valid"] is False
    assert invalid["coverage"]["required"] == complete["coverage"]["required"]
    assert invalid["coverage"]["mapped"] < complete["coverage"]["mapped"]
    assert any("工单" in issue["message"] for issue in invalid["issues"])
    assert_status(client.post(VERSIONS, headers=auth, json=mapping), 409, 422)
    assert versions(client, auth) == []
    work["fields"]["work_order_no"] = "work_order_no"
    corrected = validate(client, auth, mapping)
    assert corrected["valid"] is True
    assert corrected["coverage"] == complete["coverage"]
    assert_yaml_matches(corrected["yaml"], mapping)


def test_ac01_published_yaml_history_survives_a_new_mapping_and_restart(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        auth, other = provision_factories(client, isolated_env)
        first_mapping = landed_mapping(client, auth, merged=False)
        first = activate(client, auth, first_mapping)
        assert_yaml_matches(first["yaml"], first_mapping)

        revised = {**first_mapping, "bindings": [dict(item) for item in first_mapping["bindings"]]}
        contract = next(item for item in revised["bindings"] if item["object"] == "contracts")
        contract["source"] = {
            "table_name": "raw_contracts_revised",
            "sheet_name": "contracts_revised",
            "batch_id": land_sheet(
                client,
                auth,
                "contracts_revised",
                list(contract["fields"].values()),
                [("HT-01", "C-01", "direct", "2026-05-01", 600)],
            ),
        }
        revised["joins"] = [
            {**join, "to_table": "raw_contracts_revised"}
            if join["to_table"] == "raw_contracts"
            else join
            for join in first_mapping["joins"]
        ]
        second = activate(client, auth, revised)
        assert second["id"] != first["id"] and second["yaml"] != first["yaml"]
        assert_yaml_matches(second["yaml"], revised)

    with open_client() as reopened:
        assert {item["id"] for item in versions(reopened, auth)} == {first["id"], second["id"]}
        for snapshot in (first, second):
            detail = reopened.get(f"{VERSIONS}/{snapshot['id']}", headers=auth)
            assert_status(detail, 200)
            assert detail.json()["yaml"] == snapshot["yaml"]
            denied = reopened.get(f"{VERSIONS}/{snapshot['id']}", headers=other)
            assert_status(denied, 403, 404)
            assert snapshot["yaml"] not in denied.text
        assert versions(reopened, other) == []


def test_ac01_mapping_permissions_are_not_granted_by_workspace_membership(
    factories: Factories,
) -> None:
    client, auth, _ = factories
    dept = create_department(client, auth, "仓库")
    role = create_role(client, auth, role_payload("ALL"))
    create_employee(client, auth, employee_payload("warehouse-operator", dept["id"], role["id"]))
    employee = login(client, "warehouse-operator", EMPLOYEE_PASSWORD)
    denied = headers(employee["access_token"], auth["X-Workspace-Id"])
    assert_status(client.get(f"{MAPPINGS}/sources", headers=denied), 403)
    assert_status(client.get(VERSIONS, headers=denied), 403)
    assert_status(client.post(VERSIONS, headers=denied, json={}), 403)
