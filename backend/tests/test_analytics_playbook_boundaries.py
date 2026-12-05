from datetime import timedelta

from test_analytics_playbook_contract import (
    COLLECTION,
    FULFILLMENT,
    PlaybookCase,
    active_version,
    run_analysis,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_knowledge_library_contract import document_url

from tests.test_analytics_overview_contract import DAYS, checked, read
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, validate
from tests.test_system_contract import API, JsonObject


def publish_mapping_and_ruling(case: PlaybookCase, draft: JsonObject) -> None:
    client = case.client
    accepted = validate(client, case.admin, draft)
    assert accepted["valid"], accepted["issues"]
    mapping = activate(client, case.admin, draft)["id"]
    department = read(client, case.chair.auth, f"{API}/auth/me")["dept_id"]
    card = client.post(
        RULINGS,
        headers=case.chair.auth,
        json={
            "name": "原单来源与口径核对",
            "metric_code": "delivered_quantity",
            "owner_user_id": case.chair.id,
            "mapping_version_id": mapping,
            "batch_id": case.shipment_batch,
            "positions": [
                {"department_id": case.sales, "method": SHIP},
                {"department_id": department, "method": SIGN},
            ],
        },
    )
    checked(card, 201)
    active_version(client, case.chair.auth, f"{RULINGS}/{card.json()['id']}", SHIP, case.today)


def test_fulfillment_snapshot_carries_receipt_and_allocation_sources(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    main = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    name = "playbook_receipt_detail"
    table = f"raw_{name}"
    fields = ("shipment_no", "customer_signed_at", "signed_quantity")
    receipt_batch = land_sheet(
        client,
        case.admin,
        name,
        list(fields),
        [("SH-103", (case.today - timedelta(days=2)).isoformat(), 50)],
    )
    draft["bindings"].append(
        {
            "object": "shipments",
            "kind": "detail",
            "source": {"batch_id": receipt_batch, "table_name": table, "sheet_name": name},
            "fields": {field: field for field in fields},
        }
    )
    draft["joins"].append(
        {
            "from_table": table,
            "from_column": "shipment_no",
            "to_table": main["source"]["table_name"],
            "to_column": main["fields"]["shipment_no"],
        }
    )
    sales = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    del sales["fields"]["product_code"]
    detail = "playbook_order_products"
    product_batch = land_sheet(
        client,
        case.admin,
        detail,
        ["line_no", "sales_order_no", "product_code"],
        [
            *((f"PD-{number}", number, "P-01") for number in ("0007", "0012", "0019", "0030")),
            *((f"PD-{number}", f"ORD-{number:02}", "P-02") for number in DAYS),
        ],
    )
    draft["bindings"].append(
        {
            "object": "sales_orders",
            "kind": "detail",
            "source": {
                "batch_id": product_batch,
                "table_name": f"raw_{detail}",
                "sheet_name": detail,
            },
            "fields": {key: key for key in ("line_no", "sales_order_no", "product_code")},
        }
    )
    draft["joins"].append(
        {
            "from_table": f"raw_{detail}",
            "from_column": "sales_order_no",
            "to_table": sales["source"]["table_name"],
            "to_column": sales["fields"]["sales_order_no"],
        }
    )
    publish_mapping_and_ruling(case, draft)

    result = run_analysis(case, case.chair, FULFILLMENT)
    allocations = [item for item in result["evidence"] if item.get("label") == "合产分配"]
    assert {row["raw_doc_no"] for row in allocations} == {"AL-01", "AL-02"}
    assert all(row["batch_id"] in result["batch_ids"] for row in allocations)
    (receipt,) = [item for item in result["evidence"] if item.get("label") == "签收明细"]
    assert receipt["raw_doc_no"] == "SH-103" and receipt["batch_id"] == receipt_batch
    assert receipt_batch in result["batch_ids"]
    assert result["metrics"]["shipment_difference"] == "15"
    products = [item for item in result["evidence"] if item.get("label") == "合产对应订单明细"]
    assert {item["raw_doc_no"] for item in products} == {"PD-0007", "PD-0012"}
    assert all(item["batch_id"] == product_batch for item in products)
    assert product_batch in result["batch_ids"]


def test_unknown_receivable_balance_is_not_a_successful_reconciliation(
    playbook_case: PlaybookCase,
) -> None:
    result = run_analysis(playbook_case, playbook_case.employee, COLLECTION)
    assert result["warnings"] and result["metrics"]["overdue_receivables"] == "0"
    assert result["checks"][0]["passed"] is False


def test_blank_customer_blocks_automatic_link_and_unknown_fulfillment_is_not_zero(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    sources = {item["object"]: item for item in draft["bindings"]}
    for field in ("customers", "sales_orders"):
        source = sources[field]["source"]
        sources[field]["source"] = {"table_name": source["table_name"]}
    publish_mapping_and_ruling(case, draft)
    land_sheet(
        client, case.admin, "overview_customers", ["customer_no", "customer_name"], [("C-01", None)]
    )
    linked = read(
        client, case.chair.auth, document_url(case.documents["delivery"].id, "contract-link")
    )
    assert linked["status"] == "NEEDS_REVIEW"
    full = run_analysis(case, case.chair, FULFILLMENT)
    assert all(row.get("document_id") != case.documents["delivery"].id for row in full["evidence"])
    assert full["framework_execution"]["rate"] is None
    assert "缺少框架合同约定数量" in str(full["framework_execution"]["reasons"])
    employee_dept = read(client, case.employee.auth, f"{API}/auth/me")["dept_id"]
    order_fields = sources["sales_orders"]["fields"]
    land_sheet(
        client,
        case.admin,
        "overview_sales_orders",
        list(order_fields.values()),
        [
            tuple(
                {
                    "sales_order_no": "0012",
                    "contract_no": "HT-01",
                    "opportunity_no": "CRM-01",
                    "product_code": "P-01",
                    "order_quantity": 75,
                    "owner_user_id": case.employee.id,
                    "department_id": employee_dept,
                }.get(key)
                for key in order_fields
            ),
        ],
    )
    partial = run_analysis(case, case.employee, FULFILLMENT)
    assert partial["metrics"]["unshipped_quantity"] is None
    assert partial["warnings"] and not any(item["passed"] for item in partial["checks"])
