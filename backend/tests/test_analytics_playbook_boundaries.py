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

from tests.test_analytics_overview_contract import checked, read
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, validate
from tests.test_system_contract import API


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
    assert validate(client, case.admin, draft)["valid"]
    mapping = activate(client, case.admin, draft)["id"]
    department = read(client, case.chair.auth, f"{API}/auth/me")["dept_id"]
    card = client.post(
        RULINGS,
        headers=case.chair.auth,
        json={
            "name": "签收来源批次验收",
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

    result = run_analysis(case, case.chair, FULFILLMENT)
    allocations = [item for item in result["evidence"] if item.get("label") == "合产分配"]
    assert {row["raw_doc_no"] for row in allocations} == {"AL-01", "AL-02"}
    assert all(row["batch_id"] in result["batch_ids"] for row in allocations)
    (receipt,) = [item for item in result["evidence"] if item.get("label") == "签收明细"]
    assert receipt["raw_doc_no"] == "SH-103" and receipt["batch_id"] == receipt_batch
    assert receipt_batch in result["batch_ids"]
    assert result["metrics"]["shipment_difference"] == "15"


def test_unknown_receivable_balance_is_not_a_successful_reconciliation(
    playbook_case: PlaybookCase,
) -> None:
    result = run_analysis(playbook_case, playbook_case.employee, COLLECTION)
    assert result["warnings"] and result["metrics"]["overdue_receivables"] == "0"
    assert result["checks"][0]["passed"] is False
