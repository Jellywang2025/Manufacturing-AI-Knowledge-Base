import shutil
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.infra.minio_client import LocalFsStorageProvider
from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.models import IngestionBatch
from app.modules.system.models import User
from tests import test_ontology_mapping_contract as mapping_contract
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_ingestion_raw_contract import (
    DATASOURCES,
    FIXTURE_DIR,
    UPLOADS,
    Auth,
    create_datasource,
    datasource_payload,
)
from tests.test_ontology_mapping_contract import (
    MAPPINGS,
    Factories,
    LandedSources,
    land_mapping_sources,
    land_sheet,
    mapping_draft,
    provision_factories,
    validate,
)
from tests.test_system_contract import (
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    JsonObject,
    OpenClient,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    headers,
    login,
    role_payload,
)

factories = mapping_contract.factories
type LandedCase = tuple[TestClient, Auth, JsonObject]
type LandedSetup = tuple[TestClient, Auth, LandedSources]
type OpenLandedCase = Callable[[bool], AbstractContextManager[LandedCase]]


def landed_seed(setup: LandedSetup) -> tuple[int, LandedSources]:
    _, auth, sources = setup
    return int(auth["X-Workspace-Id"]), sources


@pytest.fixture
def open_landed_case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> OpenLandedCase:
    @contextmanager
    def open_case(merged: bool) -> Iterator[LandedCase]:
        def provision(client: TestClient) -> LandedSetup:
            direct, combined = provision_factories(client, isolated_env)
            auth = combined if merged else direct
            return client, auth, land_mapping_sources(client, auth, merged=merged)

        def bind(client: TestClient, seed: tuple[int, LandedSources]) -> LandedSetup:
            workspace, sources = seed
            session = login(client, isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
            return client, headers(session["access_token"], workspace), sources

        with prepared_sqlite_case(
            request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, merged,
            provision, landed_seed, bind,
        ) as (client, auth, sources):
            yield client, auth, mapping_draft(sources, merged=merged)

    return open_case


@pytest.fixture
def direct_mapping(open_landed_case: OpenLandedCase) -> Iterator[LandedCase]:
    with open_landed_case(False) as prepared:
        yield prepared


@pytest.fixture
def merged_mapping(open_landed_case: OpenLandedCase) -> Iterator[LandedCase]:
    with open_landed_case(True) as prepared:
        yield prepared


def test_sql_batch_cannot_claim_the_columns_of_another_batch(
    direct_mapping: LandedCase, tmp_path: Path
) -> None:
    client, auth, draft = direct_mapping
    db = tmp_path / "otc-source.sqlite3"
    shutil.copyfile(FIXTURE_DIR / db.name, db)
    identifier = create_datasource(client, auth, datasource_payload(db)).json()["datasource_id"]
    reply = client.post(
        f"{DATASOURCES}/{identifier}/sync",
        headers=auth,
        json={
            "query": "SELECT customer_no FROM sales_orders",
            "target_table": "raw_customers",
            "doc_no_column": "customer_no",
        },
    )
    assert_status(reply, 201)
    binding = next(item for item in draft["bindings"] if item["object"] == "customers")
    binding["source"]["batch_id"] = reply.json()["batch_id"]

    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("没有独立列记录" in issue["message"] for issue in checked["issues"])
    endpoint = f"{MAPPINGS}/sources/columns"
    denied = client.get(
        endpoint, headers=auth,
        params={"table_name": "raw_customers", "batch_id": reply.json()["batch_id"]},
    )
    assert_status(denied, 422)
    assert "没有独立列记录" in denied.json()["detail"]
    assert_status(client.get(endpoint, headers=auth, params={"table_name": "raw_customers"}), 200)


def test_excel_batch_does_not_inherit_columns_from_another_upload(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    batch = land_sheet(client, auth, "contracts", ["contract_no"], [("HT-02",)])
    binding = next(item for item in draft["bindings"] if item["object"] == "contracts")
    binding["source"].update(batch_id=batch, sheet_name="contracts")

    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("contract_amount" in issue["message"] for issue in checked["issues"])


def test_source_columns_follow_the_requested_batch_and_workspace(
    factories: Factories, isolated_env: dict[str, str]
) -> None:
    client, auth, other_auth = factories
    table = "raw_contracts"
    first = land_sheet(client, auth, "contracts", ["contract_no", "旧版金额"], [("0001", 100)])
    second = land_sheet(client, auth, "contracts", ["contract_no", "新版金额"], [("0002", 150)])
    endpoint = f"{MAPPINGS}/sources/columns"
    selected = {"table_name": table, "batch_id": second, "sheet_name": "contracts"}
    reply = client.get(endpoint, headers=auth, params=selected)
    assert_status(reply, 200)
    assert reply.headers["Cache-Control"] == "no-store"
    assert reply.json() == ["contract_no", "新版金额"]
    assert client.get(endpoint, headers=auth, params={**selected, "batch_id": first}).json() == [
        "contract_no",
        "旧版金额",
    ]
    assert client.get(endpoint, headers=auth, params={"table_name": table}).json() == [
        "contract_no",
        "旧版金额",
        "新版金额",
    ]
    reply = client.get(endpoint, headers=auth, params={**selected, "sheet_name": "另一工作表"})
    assert_status(reply, 422)
    assert "工作表" in reply.json()["detail"]

    land_sheet(client, other_auth, "contracts", ["contract_no", "另一厂列"], [("0001", 70)])
    reply = client.get(endpoint, headers=other_auth, params=selected)
    assert_status(reply, 422)
    assert "新版金额" not in reply.text

    dept = create_department(client, auth, "仓库")
    role = create_role(client, auth, role_payload("ALL"))
    create_employee(client, auth, employee_payload("source-reviewer", dept["id"], role["id"]))
    employee = login(client, "source-reviewer", EMPLOYEE_PASSWORD)
    denied = headers(employee["access_token"], auth["X-Workspace-Id"])
    assert_status(client.get(endpoint, headers=denied, params=selected), 403)

    storage = LocalFsStorageProvider(isolated_env["STORAGE_LOCAL_ROOT"])
    storage.delete("raw-uploads", auth["X-Workspace-Id"], f"{second}/original.xlsx")
    assert_status(client.get(f"{MAPPINGS}/sources", headers=auth), 200)
    reply = client.get(endpoint, headers=auth, params=selected)
    assert_status(reply, 422)
    assert reply.json()["detail"] == "无法核实该批次的原始表头，请检查落仓归档"


@pytest.mark.parametrize("change", ["none", "session", "archive"])
def test_web_csv_column_probe_preserves_landed_columns_and_rechecks_access(
    factories: Factories, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    client, auth, other = factories
    app = client.app
    assert isinstance(app, FastAPI)
    workspace = int(auth["X-Workspace-Id"])
    table = "raw_csv_archive"
    upload = client.post(
        UPLOADS, headers=auth,
        data={"target_table": table, "source_system": "合成上传", "doc_no_column": "编号"},
        files={"file": ("原始.csv", "编号,已落仓值\nA-01,7\n".encode(), "text/csv")},
    )
    assert_status(upload, 201)
    batch_id = upload.json()["batch_id"]
    endpoint = f"{MAPPINGS}/sources/columns"
    selected = {"table_name": table, "batch_id": batch_id}
    storage = app.state.storage_provider
    archive = f"{batch_id}/original.csv"
    storage.put("raw-uploads", workspace, archive, b"unreadable as CSV original")
    actual_exists = storage.exists
    factory = app.state.session_factory
    user_id = client.get("/api/v1/auth/me", headers=auth).json()["user_id"]
    probed: list[tuple[str, int, str]] = []

    def reject_file_read(*_args: object) -> bytes:
        raise AssertionError("字段只能来自已落仓回执")

    def check_file(namespace: str, selected_workspace: int, key: str) -> bool:
        assert not app.state.sqlite_session_lock.locked()
        probed.append((namespace, selected_workspace, key))
        with factory.begin() as db:
            if change == "session":
                user = db.get(User, user_id)
                assert user is not None
                user.auth_version += 1
            elif change == "archive":
                batch = db.get(IngestionBatch, batch_id)
                assert batch is not None
                batch.storage_key = storage.object_key(
                    namespace, other["X-Workspace-Id"], key,
                )
        return actual_exists(namespace, selected_workspace, key)

    monkeypatch.setattr(storage, "get", reject_file_read)
    monkeypatch.setattr(storage, "exists", check_file)
    assert_status(client.get(endpoint, params=selected), 401)
    assert_status(client.get(endpoint, headers=other, params=selected), 422)
    assert_status(client.get(endpoint, headers=auth, params={"table_name": table}), 200)
    assert probed == []
    reply = client.get(endpoint, headers=auth, params=selected)
    assert probed == [("raw-uploads", workspace, archive)]
    assert_status(reply, {"none": 200, "session": 401, "archive": 422}[change])
    if change == "none":
        assert reply.json() == ["编号", "已落仓值"]
        with factory.begin() as db:
            raw = RawWorkspace(db.connection(), workspace)
            db.execute(raw.receipts.delete().where(raw.receipts.c.batch_id == batch_id))
        assert_status(client.get(endpoint, headers=auth, params=selected), 503)
        assert len(probed) == 1
    elif change == "archive":
        assert reply.json()["detail"] == "无法核实该批次的原始表头，请检查落仓归档"
        assert_status(client.get(endpoint, headers=auth, params=selected), 422)
        assert len(probed) == 1


def test_mapping_validation_uses_file_batch_receipt_after_archive_removal(
    direct_mapping: LandedCase, isolated_env: dict[str, str],
) -> None:
    client, auth, draft = direct_mapping
    batch_id = land_sheet(
        client, auth, "customers", ["customer_no", "customer_name"], [("C-01", "脱敏客户甲")],
    )
    binding = next(item for item in draft["bindings"] if item["object"] == "customers")
    binding["source"].update(batch_id=batch_id, sheet_name="customers")
    storage = LocalFsStorageProvider(isolated_env["STORAGE_LOCAL_ROOT"])
    storage.delete("raw-uploads", auth["X-Workspace-Id"], f"{batch_id}/original.xlsx")

    web = client.get(
        f"{MAPPINGS}/sources/columns", headers=auth, params=binding["source"],
    )
    assert_status(web, 422)
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]


def test_inactive_bridge_preserves_only_valid_bound_columns(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    batch = land_sheet(
        client, auth, "production_allocations", ["allocation_no", "实际数量"], [("AL-01", 1000)]
    )
    bridge = {
        "object": "production_allocations",
        "kind": "bridge",
        "source": {
            "table_name": "raw_production_allocations",
            "batch_id": batch,
            "sheet_name": "production_allocations",
        },
        "fields": {"allocated_quantity": "已缺失的数量"},
    }
    draft["bindings"].append(bridge)
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("找不到列 已缺失的数量" in issue["message"] for issue in checked["issues"])
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 422)

    bridge["fields"]["allocated_quantity"] = "实际数量"
    assert validate(client, auth, draft)["valid"]
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_enabled_standard_join_cannot_borrow_a_valid_manual_key(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    work_batch = land_sheet(
        client,
        auth,
        "work_orders",
        list(work["fields"].values()),
        [("WO-01", "make_to_order", "0007", "P-01", 60, "2026-05-11")],
    )
    work["source"].update(batch_id=work_batch, sheet_name="work_orders")
    invoice = next(item for item in draft["bindings"] if item["object"] == "invoices")
    invoice_batch = land_sheet(
        client,
        auth,
        "work_orders",
        [*invoice["fields"].values(), "人工订单键"],
        [("INV-01", "HT-01", "0007", "2026-05-12", 300, "0007")],
    )
    invoice["source"].update(
        table_name="raw_work_orders", batch_id=invoice_batch, sheet_name="work_orders"
    )
    standard = next(join for join in draft["joins"] if join["from_table"] == "raw_work_orders")
    standard["path"] = "make_to_order"
    alternate = {**standard, "from_column": "人工订单键", "path": None}
    draft["joins"].append(alternate)
    assert validate(client, auth, draft)["valid"]
    alternate["path"] = "make_to_order"
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any(
        "业务路径与两端对象或已绑定字段不符" in issue["message"] for issue in checked["issues"]
    )
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 422)


def test_identical_endpoints_require_each_enabled_standard_scope(merged_mapping: LandedCase) -> None:
    client, auth, draft = merged_mapping
    draft["enabled_paths"].append("make_to_order")
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    work_batch = land_sheet(
        client,
        auth,
        "work_orders",
        list(work["fields"].values()),
        [
            ("WO-01", "merged", None, "P-01", 100, "2026-05-11"),
            ("WO-02", "make_to_order", "0007", "P-01", 60, "2026-05-12"),
        ],
    )
    work["source"].update(batch_id=work_batch, sheet_name="work_orders")
    bridge = next(item for item in draft["bindings"] if item["kind"] == "bridge")
    bridge_batch = land_sheet(
        client,
        auth,
        "work_orders",
        ["allocation_no", "分货工单号", "销售单号", "分配件数"],
        [("AL-01", "WO-01", "0007", 60), ("AL-02", "WO-01", "0012", 30)],
    )
    bridge["source"].update(
        table_name="raw_work_orders", batch_id=bridge_batch, sheet_name="work_orders"
    )
    bridge["fields"]["sales_order_no"] = "销售单号"
    draft["joins"] = [
        join for join in draft["joins"] if join["from_table"] != "raw_production_allocations"
    ]
    draft["joins"].append(
        {
            "from_table": "raw_work_orders",
            "from_column": "分货工单号",
            "to_table": "raw_work_orders",
            "to_column": "work_order_no",
            "path": "merged",
        }
    )
    order_key = {
        "from_table": "raw_work_orders",
        "from_column": "销售单号",
        "to_table": "raw_sales_orders",
        "to_column": "sales_order_no",
    }
    draft["joins"].append({**order_key, "path": "make_to_order"})
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("请设置分配记录与订单的对单键" in issue["message"] for issue in checked["issues"])

    draft["joins"].append({**order_key, "path": "merged"})
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert checked["coverage"]["mapped"] == checked["coverage"]["required"]
    assert checked["allocation_preview"][0]["unallocated_quantity"] == 10
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_verified_default_and_named_sheet_are_one_manual_source(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    invoice = next(item for item in draft["bindings"] if item["object"] == "invoices")
    batch = land_sheet(
        client,
        auth,
        "work_orders",
        [*work["fields"].values(), *invoice["fields"].values()],
        [
            (
                "WO-01",
                "make_to_order",
                "0007",
                "P-01",
                60,
                "2026-05-11",
                "INV-01",
                "HT-01",
                "0007",
                "2026-05-12",
                300,
            )
        ],
    )
    work["source"]["batch_id"] = batch
    invoice["source"].update(table_name="raw_work_orders", batch_id=batch, sheet_name="work_orders")
    alternate = {
        "from_table": "raw_work_orders",
        "from_column": "sales_order_no",
        "to_table": "raw_sales_orders",
        "to_column": "sales_order_no",
        "path": None,
    }
    draft["joins"].append(alternate)
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    invoice["source"]["sheet_name"] = "其它工作表"
    assert not validate(client, auth, draft)["valid"]


def test_hand_link_checks_correspondence_in_the_landed_rows(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    manual = next(join for join in draft["joins"] if join["from_table"] == "raw_opportunities")
    manual["from_column"] = "opportunity_no"
    checked = validate(client, auth, draft)

    assert not checked["valid"]
    assert any(
        "raw_opportunities.opportunity_no" in issue["message"]
        and "找不到对应记录" in issue["message"]
        for issue in checked["issues"]
    )


def test_configured_hand_link_reports_unassigned_rows(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    shipments = next(item for item in draft["bindings"] if item["object"] == "shipments")
    batch = land_sheet(
        client,
        auth,
        "shipments",
        list(shipments["fields"].values()),
        [
            ("SN-02", "0007", 10, "2026-05-11", "2026-05-12"),
            ("SN-03", None, 20, "2026-05-12", None),
        ],
    )
    shipments["source"].update(batch_id=batch, sheet_name="shipments")
    draft["joins"].append(
        {
            "from_table": "raw_shipments",
            "from_column": "sales_order_no",
            "to_table": "raw_sales_orders",
            "to_column": "sales_order_no",
        }
    )
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any(
        "raw_shipments.sales_order_no" in issue["message"] and "1 行" in issue["message"]
        for issue in checked["issues"]
    )


def test_make_to_order_detects_one_work_order_with_two_sales_orders(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    sales_batch = land_sheet(
        client,
        auth,
        "sales_orders",
        list(sales["fields"].values()),
        [
            ("0007", "HT-01", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12"),
            ("0012", "HT-01", "CRM-01", "C-01", "P-01", 40, 400, "2026-05-18"),
        ],
    )
    sales["source"].update(batch_id=sales_batch, sheet_name="sales_orders")
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    work_batch = land_sheet(
        client,
        auth,
        "work_orders",
        list(work["fields"].values()),
        [
            ("WO-01", "make_to_order", "0007", "P-01", 60, "2026-05-11"),
            ("WO-01", "make_to_order", "0012", "P-01", 40, "2026-05-12"),
        ],
    )
    work["source"].update(batch_id=work_batch, sheet_name="work_orders")
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("工单号 WO-01 重复" in issue["message"] for issue in checked["issues"])


def test_disabled_framework_join_is_retained_without_blocking_direct_orders(
    direct_mapping: LandedCase,
) -> None:
    client, auth, draft = direct_mapping
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    sales_batch = land_sheet(
        client,
        auth,
        "sales_orders",
        list(sales["fields"].values()),
        [
            ("0007", "HT-01", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12"),
            ("0012", "HT-02", "CRM-UNKNOWN", "C-01", "P-01", 40, 400, "2026-05-18"),
        ],
    )
    sales["source"].update(batch_id=sales_batch, sheet_name="sales_orders")
    contracts = next(item for item in draft["bindings"] if item["object"] == "contracts")
    batch = land_sheet(
        client,
        auth,
        "contracts",
        list(contracts["fields"].values()),
        [
            ("HT-01", "C-01", "direct", "2026-05-01", 600),
            ("HT-02", "C-01", "framework", "2026-05-01", 400),
        ],
    )
    contracts["source"].update(batch_id=batch, sheet_name="contracts")
    draft["joins"].append(
        {
            "from_table": "raw_sales_orders",
            "from_column": "opportunity_no",
            "to_table": "raw_opportunities",
            "to_column": "opportunity_no",
            "path": "framework",
        }
    )
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert "to_table: raw_opportunities" in checked["yaml"]

    draft["enabled_paths"].append("framework")
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("框架订单与商机" in issue["message"] for issue in checked["issues"])

    draft["enabled_paths"].remove("framework")
    del sales["fields"]["opportunity_no"]
    direct_batch = land_sheet(
        client,
        auth,
        "sales_orders",
        list(sales["fields"].values()),
        [("0007", "HT-01", "C-01", "P-01", 60, 600, "2026-05-12")],
    )
    sales["source"]["batch_id"] = direct_batch
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert "from_column: opportunity_no" in checked["yaml"]
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_disabled_standard_join_keeps_explicit_manual_key_validation(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    columns = [*sales["fields"].values(), "人工商机号"]
    batch = land_sheet(
        client,
        auth,
        "sales_orders",
        columns,
        [
            ("0007", "HT-01", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12", "CRM-01"),
            ("0012", "HT-01", "CRM-01", "C-01", "P-01", 40, 400, "2026-05-18", None),
        ],
    )
    sales["source"].update(batch_id=batch, sheet_name="sales_orders")
    draft["joins"].extend(
        [
            {
                "from_table": "raw_sales_orders",
                "from_column": "已停用的历史列",
                "to_table": "raw_opportunities",
                "to_column": "opportunity_no",
                "path": "framework",
            },
            {
                "from_table": "raw_sales_orders",
                "from_column": "人工商机号",
                "to_table": "raw_opportunities",
                "to_column": "opportunity_no",
            },
        ]
    )
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("raw_sales_orders.人工商机号" in issue["message"] for issue in checked["issues"])
    assert all("已停用的历史列" not in issue["message"] for issue in checked["issues"])
    draft["joins"].pop()
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_conflicting_contract_types_block_the_referenced_contract(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    draft["joins"] = [join for join in draft["joins"] if join["from_table"] != "raw_opportunities"]
    contracts = next(item for item in draft["bindings"] if item["object"] == "contracts")
    same_no = land_sheet(
        client,
        auth,
        "contracts",
        list(contracts["fields"].values()),
        [
            ("HT-01", "C-01", "direct", "2026-05-01", 600),
            ("HT-01", "C-01", "framework", "2026-05-01", 400),
        ],
    )
    contracts["source"].update(batch_id=same_no, sheet_name="contracts")
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any(
        "订单与合同" in issue["message"] and "多个记录" in issue["message"]
        for issue in checked["issues"]
    )


def test_manual_join_using_the_standard_column_name_is_not_hidden(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    columns = list(sales["fields"].values())
    del sales["fields"]["opportunity_no"]
    batch = land_sheet(
        client,
        auth,
        "sales_orders",
        columns,
        [
            ("0007", "HT-01", None, "C-01", "P-01", 60, 600, "2026-05-12"),
        ],
    )
    sales["source"].update(batch_id=batch, sheet_name="sales_orders")
    standard = {
        "from_table": "raw_sales_orders",
        "from_column": "历史商机号",
        "to_table": "raw_opportunities",
        "to_column": "opportunity_no",
        "path": "framework",
    }
    manual = {**standard, "from_column": "opportunity_no", "path": None}
    draft["joins"].extend([standard, manual])
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any(
        "raw_sales_orders.opportunity_no" in issue["message"] and "对单键为空" in issue["message"]
        for issue in checked["issues"]
    )
    manual.pop("path")
    assert not validate(client, auth, draft)["valid"]
    manual["path"] = None

    corrected = land_sheet(
        client,
        auth,
        "sales_orders",
        columns,
        [
            ("0007", "HT-01", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12"),
        ],
    )
    sales["source"]["batch_id"] = corrected
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert "path: null" in checked["yaml"]
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_explicit_manual_join_keeps_all_rows_when_it_also_matches_a_standard_relation(
    direct_mapping: LandedCase,
) -> None:
    client, auth, draft = direct_mapping
    contracts = next(item for item in draft["bindings"] if item["object"] == "contracts")
    contracts_batch = land_sheet(
        client,
        auth,
        "contracts",
        list(contracts["fields"].values()),
        [
            ("HT-01", "C-01", "direct", "2026-05-01", 600),
            ("HT-02", "C-01", "framework", "2026-05-02", 400),
        ],
    )
    contracts["source"].update(batch_id=contracts_batch, sheet_name="contracts")
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    sales_batch = land_sheet(
        client,
        auth,
        "sales_orders",
        list(sales["fields"].values()),
        [
            ("0007", "HT-01", None, "C-01", "P-01", 60, 600, "2026-05-12"),
            ("0012", "HT-02", "CRM-01", "C-01", "P-01", 40, 400, "2026-05-18"),
        ],
    )
    sales["source"].update(batch_id=sales_batch, sheet_name="sales_orders")
    edge = {
        "from_table": "raw_sales_orders",
        "from_column": "opportunity_no",
        "to_table": "raw_opportunities",
        "to_column": "opportunity_no",
        "path": None,
    }
    draft["enabled_paths"].append("framework")
    draft["joins"].append(edge)
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("raw_sales_orders.opportunity_no" in issue["message"] for issue in checked["issues"])
    del edge["path"]
    assert not validate(client, auth, draft)["valid"]
    edge["path"] = "framework"
    assert validate(client, auth, draft)["valid"]


def test_empty_contract_key_cannot_be_classified_as_an_inactive_path(direct_mapping: LandedCase) -> None:
    client, auth, draft = direct_mapping
    contracts = next(item for item in draft["bindings"] if item["object"] == "contracts")
    batch = land_sheet(
        client,
        auth,
        "contracts",
        list(contracts["fields"].values()),
        [
            ("HT-01", "C-01", "direct", "2026-05-01", 600),
            (None, "C-01", "framework", "2026-05-02", 400),
        ],
    )
    contracts["source"].update(batch_id=batch, sheet_name="contracts")
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    sales_batch = land_sheet(
        client,
        auth,
        "sales_orders",
        list(sales["fields"].values()),
        [
            ("0007", "HT-01", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12"),
            ("0012", None, "CRM-01", "C-01", "P-01", 40, 400, "2026-05-18"),
        ],
    )
    sales["source"].update(batch_id=sales_batch, sheet_name="sales_orders")
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any(
        "订单与合同" in issue["message"] and "对单键为空" in issue["message"]
        for issue in checked["issues"]
    )


def test_explicit_manual_join_from_an_inactive_bridge_still_checks_its_source(
    direct_mapping: LandedCase,
) -> None:
    client, auth, draft = direct_mapping
    batch = land_sheet(
        client,
        auth,
        "production_allocations",
        [
            "allocation_no",
            "分货工单号",
            "分货订单号",
            "分配件数",
            "人工核对工单号",
        ],
        [("AL-01", "WO-01", "0007", 60, "WO-404")],
    )
    draft["bindings"].append(
        {
            "object": "production_allocations",
            "kind": "bridge",
            "source": {
                "table_name": "raw_production_allocations",
                "batch_id": batch,
                "sheet_name": "production_allocations",
            },
            "fields": {
                "allocation_no": "allocation_no",
                "work_order_no": "分货工单号",
                "sales_order_no": "分货订单号",
                "allocated_quantity": "分配件数",
            },
        }
    )
    standard = {
        "from_table": "raw_production_allocations",
        "from_column": "分货工单号",
        "to_table": "raw_work_orders",
        "to_column": "work_order_no",
    }
    draft["joins"].append({**standard, "path": "merged"})
    assert validate(client, auth, draft)["valid"]
    draft["joins"].append({**standard, "from_column": "人工核对工单号"})
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any(
        "人工核对工单号" in issue["message"] and "找不到对应记录" in issue["message"]
        for issue in checked["issues"]
    )


def test_fractional_allocations_conserve_the_exact_completed_quantity(merged_mapping: LandedCase) -> None:
    client, auth, draft = merged_mapping
    batch = land_sheet(
        client,
        auth,
        "production_allocations",
        ["allocation_no", "分货工单号", "分货订单号", "分配件数"],
        [("AL-03", "WO-01", "0007", "60.123456789012345678"), ("AL-04", "WO-01", "0012", 30)],
    )
    bridge = next(item for item in draft["bindings"] if item["kind"] == "bridge")
    bridge["source"]["batch_id"] = batch

    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    work = next(item for item in checked["allocation_preview"] if item["work_order_no"] == "WO-01")
    assert work["allocations"][0]["allocated_quantity"] == "60.123456789012345678"
    assert work["unallocated_quantity"] == "9.876543210987654322"
    assert (
        sum(Decimal(row["allocated_quantity"]) for row in work["allocations"])
        + Decimal(work["unallocated_quantity"])
        == 100
    )


def test_later_allocation_pages_keep_explicit_totals_and_accept_decimal_padding(
    merged_mapping: LandedCase,
) -> None:
    client, auth, draft = merged_mapping
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    work_rows = [(f"H-{index:03}", "merged", None, "P-01", 1, "2026-05-11") for index in range(100)]
    work_rows.append(("WO-01", "merged", None, "P-01", 100, "2026-05-11"))
    work_batch = land_sheet(client, auth, "work_orders", list(work["fields"].values()), work_rows)
    work["source"].update(batch_id=work_batch, sheet_name="work_orders")
    bridge = next(item for item in draft["bindings"] if item["kind"] == "bridge")
    bridge_batch = land_sheet(
        client,
        auth,
        "production_allocations",
        list(bridge["fields"].values()),
        [
            ("AL-03", "WO-01", "0007", "60." + "0" * 29),
            ("AL-04", "WO-01", "0012", 30),
            ("AL-05", "WO-01", "0012", "0." + "0" * 29),
        ],
    )
    bridge["source"]["batch_id"] = bridge_batch

    first = validate(client, auth, draft)
    assert first["valid"], first["issues"]
    assert len(first["allocation_preview"]) == 100 and first["allocation_count"] == 101
    next_page = client.post(
        f"{MAPPINGS}/validate", headers=auth, json=draft, params={"allocation_page": 2}
    )
    assert_status(next_page, 200)
    second = next_page.json()
    assert second["valid"] and second["coverage"] == first["coverage"]
    preview = second["allocation_preview"]
    assert len(preview) == 1 and preview[0]["work_order_no"] == "WO-01"
    assert preview[0]["unallocated_quantity"] == 10
    assert preview[0]["allocations"][0]["allocated_quantity"] == 60

    zero_batch = land_sheet(
        client,
        auth,
        "production_allocations",
        list(bridge["fields"].values()),
        [
            ("AL-06", "WO-01", "0007", 60),
            ("AL-07", "WO-01", "0012", "0." + "0" * 29),
        ],
    )
    bridge["source"]["batch_id"] = zero_batch
    response = client.post(
        f"{MAPPINGS}/validate", headers=auth, json=draft, params={"allocation_page": 2}
    )
    assert_status(response, 200)
    checked_zero = response.json()
    assert checked_zero["valid"], checked_zero["issues"]
    assert checked_zero["allocation_preview"][0]["unallocated_quantity"] == 40
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_a_minimum_fraction_above_a_large_completed_quantity_blocks_activation(
    merged_mapping: LandedCase,
) -> None:
    client, auth, draft = merged_mapping
    largest = "10000000000000000000000000000"
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    work_batch = land_sheet(
        client,
        auth,
        "work_orders",
        list(work["fields"].values()),
        [
            ("WO-01", "merged", None, "P-01", largest, "2026-05-11"),
        ],
    )
    work["source"].update(batch_id=work_batch, sheet_name="work_orders")
    bridge = next(item for item in draft["bindings"] if item["kind"] == "bridge")
    bridge_batch = land_sheet(
        client,
        auth,
        "production_allocations",
        list(bridge["fields"].values()),
        [
            ("AL-03", "WO-01", "0007", largest),
            ("AL-04", "WO-01", "0012", "0.0000000000000000000000000001"),
        ],
    )
    bridge["source"]["batch_id"] = bridge_batch

    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("分配数量超过完工数量" in issue["message"] for issue in checked["issues"])
    assert not checked["allocation_preview"]


def test_allocation_rejects_a_work_key_shared_with_an_inactive_production_path(
    merged_mapping: LandedCase,
) -> None:
    client, auth, draft = merged_mapping
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    batch = land_sheet(
        client,
        auth,
        "work_orders",
        list(work["fields"].values()),
        [
            ("WO-01", "merged", None, "P-01", 100, "2026-05-11"),
            ("WO-01", "make_to_order", "0007", "P-01", 10, "2026-05-11"),
        ],
    )
    work["source"].update(batch_id=batch, sheet_name="work_orders")
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("工单号 WO-01 重复" in issue["message"] for issue in checked["issues"])
    assert not checked["allocation_preview"]


def test_merged_allocation_to_an_inactive_contract_path_blocks_activation(
    merged_mapping: LandedCase,
) -> None:
    client, auth, draft = merged_mapping
    contracts = next(item for item in draft["bindings"] if item["object"] == "contracts")
    contracts_batch = land_sheet(
        client,
        auth,
        "contracts",
        list(contracts["fields"].values()),
        [
            ("HT-01", "C-01", "framework", "2026-05-01", 400),
            ("HT-02", "C-01", "direct", "2026-05-01", 600),
        ],
    )
    contracts["source"].update(batch_id=contracts_batch, sheet_name="contracts")
    orders = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    orders_batch = land_sheet(
        client,
        auth,
        "sales_orders",
        list(orders["fields"].values()),
        [
            ("0007", "HT-02", "CRM-01", "C-01", "P-01", 60, 600, "2026-05-12"),
            ("0012", "HT-01", "CRM-01", "C-01", "P-01", 40, 400, "2026-05-18"),
        ],
    )
    orders["source"].update(batch_id=orders_batch, sheet_name="sales_orders")
    draft["enabled_paths"] = ["direct", "merged"]

    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("未启用合同路径的订单 0012" in issue["message"] for issue in checked["issues"])
    assert [row["work_order_no"] for row in checked["allocation_preview"]] == ["WO-02"]
    classifier = contracts["fields"].pop("contract_type")
    contracts["declared_path"] = "direct"
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("合同类型" in issue["message"] for issue in checked["issues"])
    contracts["fields"]["contract_type"] = classifier
    del contracts["declared_path"]
    draft["enabled_paths"].append("framework")
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert checked["allocation_preview"][0]["unallocated_quantity"] == 10


def test_single_path_ledgers_can_be_declared_when_they_have_no_classifier(
    direct_mapping: LandedCase,
) -> None:
    client, auth, draft = direct_mapping
    contracts = next(item for item in draft["bindings"] if item["object"] == "contracts")
    del contracts["fields"]["contract_type"]
    contract_batch = land_sheet(
        client,
        auth,
        "contracts",
        list(contracts["fields"].values()),
        [("HT-01", "C-01", "2026-05-01", 600)],
    )
    contracts["source"].update(batch_id=contract_batch, sheet_name="contracts")
    work = next(item for item in draft["bindings"] if item["object"] == "work_orders")
    del work["fields"]["production_mode"]
    work_batch = land_sheet(
        client,
        auth,
        "work_orders",
        list(work["fields"].values()),
        [("WO-01", "0007", "P-01", 60, "2026-05-11")],
    )
    work["source"].update(batch_id=work_batch, sheet_name="work_orders")
    checked = validate(client, auth, draft)
    assert not checked["valid"]
    assert any("合同类型" in issue["message"] for issue in checked["issues"])
    assert any("生产方式" in issue["message"] for issue in checked["issues"])

    contracts["declared_path"] = "direct"
    work["declared_path"] = "make_to_order"
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert_status(client.post(f"{MAPPINGS}/versions", headers=auth, json=draft), 201)


def test_allocation_can_use_product_from_explicit_sales_order_lines(merged_mapping: LandedCase) -> None:
    client, auth, draft = merged_mapping
    sales = next(
        item
        for item in draft["bindings"]
        if item["object"] == "sales_orders" and item["kind"] == "main"
    )
    details = next(item for item in draft["bindings"] if item["kind"] == "detail")
    sales_columns = ["sales_order_no", "contract_no", "opportunity_no"]
    land_sheet(
        client,
        auth,
        "order_headers",
        sales_columns,
        [
            ("0007", "HT-01", "CRM-01"),
            ("0012", "HT-01", "CRM-01"),
        ],
    )
    detail_batch = land_sheet(
        client,
        auth,
        "sales_order_lines",
        ["line_no", "归属订单号", "product_code", "order_quantity"],
        [
            ("LINE-02", "0007", "P-01", 60),
            ("LINE-03", "0012", "P-01", 40),
        ],
    )
    sales["fields"] = {column: column for column in sales_columns}
    sales["source"] = {"table_name": "raw_order_headers"}
    details["source"].update(batch_id=detail_batch, sheet_name="sales_order_lines")
    for join in draft["joins"]:
        for key in ("from_table", "to_table"):
            if join[key] == "raw_sales_orders":
                join[key] = "raw_order_headers"

    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert checked["coverage"]["mapped"] == checked["coverage"]["required"]
    work = next(item for item in checked["allocation_preview"] if item["work_order_no"] == "WO-01")
    assert work["unallocated_quantity"] == 10

    mixed_columns = [*sales_columns, "product_code"]
    mixed_batch = land_sheet(
        client,
        auth,
        "order_headers",
        mixed_columns,
        [
            ("0007", "HT-01", "CRM-01", None),
            ("0012", "HT-01", "CRM-01", "P-01"),
        ],
    )
    first_detail = land_sheet(
        client,
        auth,
        "sales_order_lines",
        ["line_no", "归属订单号", "product_code", "order_quantity"],
        [
            ("LINE-02", "0007", "P-01", 60),
        ],
    )
    sales["fields"]["product_code"] = "product_code"
    sales["source"].update(batch_id=mixed_batch, sheet_name="order_headers")
    details["source"]["batch_id"] = first_detail
    checked = validate(client, auth, draft)
    assert checked["valid"], checked["issues"]
    assert checked["allocation_preview"][0]["unallocated_quantity"] == 10


def test_mapping_role_requires_company_data_scope_and_separate_activation(
    factories: Factories,
) -> None:
    client, auth, _ = factories
    department = create_department(client, auth, "计划部")
    for scope, expected in (("DEPT_ONLY", 403), ("ALL", 200)):
        role = create_role(client, auth, role_payload(scope, permissions=["ontology:mapping:read"]))
        username = f"mapper-{scope.lower()}"
        create_employee(client, auth, employee_payload(username, department["id"], role["id"]))
        employee = headers(
            login(client, username, EMPLOYEE_PASSWORD)["access_token"], auth["X-Workspace-Id"]
        )
        assert_status(client.get(f"{MAPPINGS}/sources", headers=employee), expected)
        assert_status(client.get(f"{MAPPINGS}/versions", headers=employee), expected)
        assert_status(client.post(f"{MAPPINGS}/versions", headers=employee, json={}), 403)
