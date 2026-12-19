from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from json import dumps, loads

import pytest
from test_analytics_playbook_contract import (
    COLLECTION,
    FULFILLMENT,
    RUNS,
    PlaybookCase,
    active_version,
    run_analysis,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_reports_contract import REPORTS
from test_contract_link_transfer_contract import contract_records
from test_knowledge_library_contract import document_url

from app.modules.analytics.playbook_service import (
    AnalysisResult,
    Chart,
    FactRow,
    attribution_options,
    bind_raw_evidence,
)
from app.modules.analytics.playbook_traces import RawEvidence
from tests.test_analytics_overview_contract import DAYS, checked, read
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, Rows, activate, land_sheet, validate
from tests.test_system_contract import API, JsonObject


def publish_mapping_and_ruling(
    case: PlaybookCase, draft: JsonObject, *, effective: date | None = None
) -> None:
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
    active_version(
        client, case.chair.auth, f"{RULINGS}/{card.json()['id']}", SHIP, effective or case.today
    )


@pytest.mark.case_account_logins("chair")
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
    prompt = loads(loads(case.traffic.prompts[-1])[-1]["content"])["资料"]
    offered = loads(prompt)
    shipment = next(row for row in offered["rows"] if row["number"] == "SH-103")
    assert shipment["facts"]["发收差额"] == "5"
    option = next(row for row in offered["归因候选"] if row["row_index"] == shipment["row_index"])
    assert {result["evidence"][index]["label"] for index in option["evidence_indices"]} == {
        "发货原单", "签收明细"
    }


@pytest.mark.case_account_logins("employee")
def test_unknown_receivable_balance_is_not_a_successful_reconciliation(
    playbook_case: PlaybookCase,
) -> None:
    result = run_analysis(playbook_case, playbook_case.employee, COLLECTION)
    assert result["warnings"] and result["metrics"]["overdue_receivables"] == "0"
    assert result["checks"][0]["passed"] is False


@pytest.mark.parametrize("invalid_quantity", [False, True])
@pytest.mark.case_account_logins("chair")
def test_order_quantity_detail_export_keeps_lines_from_the_same_original(
    playbook_case: PlaybookCase,
    invalid_quantity: bool,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    sales = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    sales["fields"].pop("order_quantity")
    name = "audit_quantity_lines"
    table = f"raw_{name}"
    values: Rows = [
        ("0007", 60), ("0012", 50), ("0019", 55), ("0030", 10),
        ("ORD-15", 4), ("ORD-15", "数量待核" if invalid_quantity else 7),
    ]
    values.extend((f"ORD-{day:02}", 10) for day in DAYS if day != 15)
    batch = land_sheet(client, case.admin, name, ["sales_order_no", "order_quantity"], values)
    draft["bindings"].append({
        "object": "sales_orders", "kind": "detail",
        "source": {"table_name": table, "batch_id": batch, "sheet_name": name},
        "fields": {"sales_order_no": "sales_order_no", "order_quantity": "order_quantity"},
    })
    draft["joins"].append({
        "from_table": table, "from_column": "sales_order_no",
        "to_table": sales["source"]["table_name"], "to_column": sales["fields"]["sales_order_no"],
    })
    publish_mapping_and_ruling(case, draft)
    run = run_analysis(case, case.chair, FULFILLMENT)
    order = next(row for row in run["rows"] if row["number"] == "ORD-15")
    if invalid_quantity:
        assert "订单数量" not in order["facts"] and "待发量" not in order["facts"]
    else:
        assert order["facts"]["订单数量"] == "11"
    saved = client.post(
        REPORTS, headers=case.chair.auth,
        json={"analysis_id": run["analysis_id"], "title": "订单数量明细回溯"},
    )
    checked(saved, 201)
    snapshot = read(client, case.chair.auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    label = "订单数量待核明细" if invalid_quantity else "订单数量明细"
    originals = [row for row in snapshot["evidence"]
                 if row.get("label") == label and row["business_no"] == "ORD-15"]
    assert {row["observed_quantity"] for row in originals} == {"4", None if invalid_quantity else "7"}
    assert {row["raw_doc_no"] for row in originals} == {"ORD-15"}
    assert all(row["batch_id"] == batch for row in originals) and batch in snapshot["batch_ids"]
    if invalid_quantity:
        assert next(row for row in originals if row["observed_quantity"] is None)["review_reason"]


@pytest.mark.case_account_logins("chair")
def test_order_quantity_conflicts_keep_each_authorized_original_in_the_export(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.chair.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    sales = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    sales["source"] = {"table_name": sales["source"]["table_name"]}
    publish_mapping_and_ruling(case, draft)
    department = read(client, auth, f"{API}/auth/me")["dept_id"]
    fields = sales["fields"]

    def source(order: str, amount: int, promised: str) -> tuple:
        values = {
            "sales_order_no": order, "contract_no": "HT-01", "opportunity_no": "CRM-01",
            "customer_no": "C-01", "product_code": "P-01", "order_quantity": amount,
            "order_amount": 100, "promised_date": promised,
            "department_id": department, "owner_user_id": case.chair.id,
        }
        return tuple(values.get(field) for field in fields)

    promised = [(case.today + timedelta(days=offset)).isoformat() for offset in (1, 2)]
    batch = land_sheet(
        client, case.admin, "overview_sales_orders", list(fields.values()),
        [source("ORD-AUDIT", 4, promised[0]), source("ORD-AUDIT", 7, promised[1]),
         source("ORD-AUDIT", 7, promised[1])],
    )
    run = run_analysis(case, case.chair, FULFILLMENT)
    index = next(i for i, row in enumerate(run["rows"]) if row["number"] == "ORD-AUDIT")
    assert "待发量" not in run["rows"][index]["facts"]
    saved = client.post(
        REPORTS, headers=auth, json={"analysis_id": run["analysis_id"], "title": "订单待核来源"},
    )
    checked(saved, 201)
    snapshot = read(client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    originals = [item for item in snapshot["evidence"] if item.get("raw_doc_no") == "ORD-AUDIT"]
    assert {
        (item["observed_quantity"], item["observed_date"], item["observed_repetitions"])
        for item in originals
    } == {("4", promised[0], 1), ("7", promised[1], 2)}
    assert all(item["batch_id"] == batch and item["fact_row_index"] == index for item in originals)
    assert batch in snapshot["batch_ids"]


@pytest.mark.case_account_logins("chair", "dept_reader")
def test_partial_order_quantity_keeps_readable_lines_without_a_partial_total(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.dept_reader.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    sales = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    sales["fields"].pop("order_quantity")
    name = "department_order_quantity"
    table = f"raw_{name}"
    fields = ("sales_order_no", "order_quantity", "department_id")
    columns = ["line_no", *fields]
    batch = land_sheet(client, case.admin, name, columns, [("LINE-READABLE", "0007", 4, case.sales)])
    other_department = read(client, case.chair.auth, f"{API}/auth/me")["dept_id"]
    restricted = land_sheet(
        client, case.admin, name, columns, [("LINE-OTHER-DEPARTMENT", "0007", 7, other_department)],
    )
    draft["bindings"].append({
        "object": "sales_orders", "kind": "detail", "source": {"table_name": table},
        "fields": {field: field for field in fields},
    })
    draft["joins"].append({
        "from_table": table, "from_column": "sales_order_no",
        "to_table": sales["source"]["table_name"], "to_column": sales["fields"]["sales_order_no"],
    })
    publish_mapping_and_ruling(case, draft)
    run = run_analysis(case, case.dept_reader, FULFILLMENT)
    order = next(row for row in run["rows"] if row["number"] == "0007")
    assert "订单数量" not in order["facts"] and "待发量" not in order["facts"]
    saved = client.post(
        REPORTS, headers=auth, json={"analysis_id": run["analysis_id"], "title": "部门订单数量待核"},
    )
    checked(saved, 201)
    snapshot = read(client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    (visible,) = [item for item in snapshot["evidence"] if item.get("label") == "订单数量待核明细"]
    assert visible["raw_doc_no"] == "LINE-READABLE" and visible["observed_quantity"] == "4"
    assert batch in snapshot["batch_ids"] and restricted not in snapshot["batch_ids"]
    assert "LINE-OTHER-DEPARTMENT" not in str(snapshot)


@pytest.mark.case_account_logins("chair")
def test_historical_receivable_excludes_later_contracts_and_flags_unknown_effectivity(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.chair.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    contract = next(binding for binding in draft["bindings"] if binding["object"] == "contracts")
    contract["source"] = {"table_name": contract["source"]["table_name"]}
    day = case.today - timedelta(days=5)
    publish_mapping_and_ruling(case, draft, effective=day)

    def run() -> JsonObject:
        response = client.post(RUNS, headers=auth, json={"scene": COLLECTION, "business_date": day.isoformat()})
        checked(response, 201)
        return response.json()

    initial = Decimal(run()["metrics"]["overdue_receivables"])
    department = read(client, auth, f"{API}/auth/me")["dept_id"]
    fields = contract["fields"]
    rows = []
    for number, signed in (
        ("NEW-LATER", day + timedelta(days=2)),
        ("NEW-UNKNOWN", None),
        ("NEW-EFFECTIVE", day - timedelta(days=7)),
    ):
        data = {
            "contract_no": number, "customer_no": "C-01", "contract_type": "framework",
            "signed_date": signed.isoformat() if signed else None,
            "contract_amount": 100, "receivable_amount": 100, "payment_node": "验收后付款",
            "payment_trigger_date": (day - timedelta(days=3)).isoformat(),
            "payment_due_date": (day - timedelta(days=1)).isoformat(),
            "department_id": department, "owner_user_id": case.chair.id,
        }
        rows.append(tuple(data.get(key) for key in fields))
    land_sheet(client, case.admin, "overview_contracts", list(fields.values()), rows)
    result = run()
    assert Decimal(result["metrics"]["overdue_receivables"]) == initial + 100
    assert {row["number"]: row["category"] for row in result["rows"] if row["number"].startswith("NEW-")} == {
        "NEW-UNKNOWN": "资料不足·待补依据", "NEW-EFFECTIVE": "已确认逾期",
    }
    assert "NEW-LATER" not in str(result) and "NEW-LATER" not in case.traffic.prompts[-1]
    assert any("NEW-UNKNOWN" in warning and "生效日期待核" in warning for warning in result["warnings"])
    future_same_number = list(rows[-1])
    future_same_number[list(fields).index("signed_date")] = (day + timedelta(days=1)).isoformat()
    future_batch = land_sheet(
        client, case.admin, "overview_contracts", list(fields.values()), [tuple(future_same_number)]
    )
    rerun = run()
    assert rerun["metrics"] == result["metrics"]
    assert future_batch not in rerun["batch_ids"]
    assert all(item.get("batch_id") != future_batch for item in rerun["evidence"])


@pytest.mark.case_account_logins("chair")
def test_payment_sources_follow_the_contract_and_keep_unparseable_ledger_originals(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    payment = next(binding for binding in draft["bindings"] if binding["object"] == "payments")
    payment["source"] = {"table_name": payment["source"]["table_name"]}
    publish_mapping_and_ruling(case, draft)
    result = run_analysis(case, case.chair, COLLECTION)
    prompt = loads(loads(case.traffic.prompts[-1])[-1]["content"])["资料"]
    offered = loads(prompt)
    row = next(item for item in offered["rows"] if item["number"] == "HT-LATE")
    assert row["facts"]["未收金额"] == "450"
    option = next(item for item in offered["归因候选"] if item["row_index"] == row["row_index"])
    original = next(result["evidence"][i] for i in option["evidence_indices"]
                    if result["evidence"][i].get("raw_doc_no") == "PAY-LATE")
    assert original["observed_amount"] == "250" and original["fact_row_index"] == row["row_index"]

    fields = payment["fields"]
    twins = [
        {
            "payment_no": "PAY-SHARED", "contract_no": contract,
            "payment_date": case.today.isoformat(), "payment_amount": 30,
        }
        for contract in ("HT-LATE", "HT-SOON")
    ]
    duplicate_batch = land_sheet(
        client, case.admin, "overview_payments", list(fields.values()),
        [tuple(values.get(field) for field in fields) for values in twins],
    )
    same_numbers = run_analysis(case, case.chair, COLLECTION)
    links = [item for item in same_numbers["evidence"] if item.get("batch_id") == duplicate_batch]
    assert len(links) == 2 and {item["raw_doc_no"] for item in links} == {"PAY-SHARED"}
    prompt = loads(loads(case.traffic.prompts[-1])[-1]["content"])["资料"]
    offered = {item["row_index"]: item["evidence_indices"] for item in loads(prompt)["归因候选"]}
    for item in links:
        assert offered[item["fact_row_index"]].count(same_numbers["evidence"].index(item)) == 1
    assert {same_numbers["rows"][item["fact_row_index"]]["number"] for item in links} == {
        "HT-LATE", "HT-SOON"
    }
    repeated_values = {**twins[0], "payment_no": "PAY-REPEATED"}
    repeat_batch = land_sheet(
        client, case.admin, "overview_payments", list(fields.values()),
        [tuple(repeated_values.get(field) for field in fields)] * 2,
    )
    repeated = run_analysis(case, case.chair, COLLECTION)
    assert Decimal(repeated["metrics"]["overdue_receivables"]) == 0
    (group,) = [item for item in repeated["evidence"] if item.get("batch_id") == repeat_batch]
    assert group["observed_repetitions"] == 2 and group["label"] == "回款待核原单"
    values = {
        "payment_no": "PAY-BAD", "contract_no": "HT-LATE",
        "payment_date": case.today.isoformat(), "payment_amount": "待核金额",
    }
    batch = land_sheet(
        client, case.admin, "overview_payments", list(fields.values()),
        [tuple(values.get(field) for field in fields)],
    )
    pending = run_analysis(case, case.chair, COLLECTION)
    assert any("HT-LATE" in warning and "到账流水待核" in warning for warning in pending["warnings"])
    assert Decimal(pending["metrics"]["overdue_receivables"]) == 0
    bad = next(item for item in pending["evidence"] if item.get("raw_doc_no") == "PAY-BAD")
    assert bad["batch_id"] == batch and batch in pending["batch_ids"]
    assert bad["label"] == "回款待核原单" and bad["observed_amount"] is None


@pytest.mark.case_account_logins("chair")
def test_dispatch_conflict_retains_each_permitted_original_and_batch(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    shipment = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    shipment["source"] = {"table_name": shipment["source"]["table_name"]}
    publish_mapping_and_ruling(case, draft)
    fields = shipment["fields"]
    data = {
        "shipment_no": "SH-103", "sales_order_no": "0019", "shipped_quantity": 7,
        "shipped_date": (case.today - timedelta(days=6)).isoformat(),
    }
    alternate_batch = land_sheet(
        client, case.admin, "overview_shipments", list(fields.values()),
        [tuple(data.get(field) for field in fields)],
    )
    bad_date = {
        "shipment_no": "SH-DATE-PENDING", "sales_order_no": "0012", "shipped_quantity": 12,
        "shipped_date": "日期待核",
    }
    incomplete_batch = land_sheet(
        client, case.admin, "overview_shipments", list(fields.values()),
        [tuple(bad_date.get(field) for field in fields)],
    )
    twin_dispatch = [
        {**data, "shipment_no": "SH-SAME", "sales_order_no": order_no}
        for order_no in ("0007", "0012")
    ]
    same_batch = land_sheet(
        client, case.admin, "overview_shipments", list(fields.values()),
        [tuple(item.get(field) for field in fields) for item in twin_dispatch],
    )
    result = run_analysis(case, case.chair, FULFILLMENT)
    assert any("SH-103" in warning and "出库记录需核对" in warning for warning in result["warnings"])
    records = [row for row in result["evidence"] if row.get("label") == "出库待核原单"]
    assert {row["observed_quantity"] for row in records} == {"55", "7", "12"}
    assert {row["batch_id"] for row in records} == {
        case.shipment_batch, alternate_batch, incomplete_batch, same_batch
    }
    assert all(row["batch_id"] in result["batch_ids"] for row in records)
    pending = next(row for row in records if row["batch_id"] == incomplete_batch)
    assert pending["observed_date"] is None
    assert result["rows"][pending["fact_row_index"]]["number"] == "0012"
    twins = [row for row in records if row["batch_id"] == same_batch]
    assert len(twins) == 2 and {row["raw_doc_no"] for row in twins} == {"SH-SAME"}
    assert {result["rows"][row["fact_row_index"]]["facts"]["销售订单"] for row in twins} == {"0007", "0012"}


@pytest.mark.parametrize("embedded_receipt", [False, True])
@pytest.mark.case_account_logins("chair")
def test_conflicting_receipt_originals_are_retained_in_the_export(
    playbook_case: PlaybookCase,
    embedded_receipt: bool,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    main = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    fields = ("shipment_no", "customer_signed_at", "signed_quantity")
    number = "SH-101" if embedded_receipt else "SH-103"
    batches = {case.shipment_batch} if embedded_receipt else set()
    incoming = [("receipt_secondary", 7)]
    if not embedded_receipt:
        incoming.append(("receipt_primary", 4))
    for name, amount in incoming:
        table = f"raw_{name}"
        batch = land_sheet(
            client,
            case.admin,
            name,
            ["receipt_no", *fields],
            [(name, number, (case.today - timedelta(days=2)).isoformat(), amount)],
        )
        batches.add(batch)
        draft["bindings"].append(
            {"object": "shipments", "kind": "detail",
             "source": {"batch_id": batch, "table_name": table, "sheet_name": name},
             "fields": {field: field for field in fields}}
        )
        draft["joins"].append(
            {"from_table": table, "from_column": "shipment_no",
             "to_table": main["source"]["table_name"], "to_column": main["fields"]["shipment_no"]}
        )
    publish_mapping_and_ruling(case, draft)
    run = run_analysis(case, case.chair, FULFILLMENT)
    assert any(number in warning and "相互冲突的签收单" in warning for warning in run["warnings"])
    row = next(item for item in run["rows"] if item["number"] == number)
    assert "已签收量" not in row["facts"]
    saved = client.post(
        REPORTS,
        headers=case.chair.auth,
        json={"analysis_id": run["analysis_id"], "title": "签收冲突留档"},
    )
    checked(saved, 201)
    snapshot = read(client, case.chair.auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    sources = [row for row in snapshot["evidence"] if row.get("label") == "冲突待核签收单"]
    first_record, first_amount = (number, "25") if embedded_receipt else ("receipt_primary", "4")
    assert {row["raw_doc_no"] for row in sources} == {first_record, "receipt_secondary"}
    assert {row["observed_quantity"] for row in sources} == {first_amount, "7"}
    assert {row["batch_id"] for row in sources} == batches <= set(snapshot["batch_ids"])


@pytest.mark.case_account_logins("chair")
def test_unparseable_receipt_details_are_retained_without_claiming_signed_quantity(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.chair.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    main = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    table = "raw_pending_receipts"
    fields = ("shipment_no", "customer_signed_at", "signed_quantity")
    received = (case.today - timedelta(days=2)).isoformat()
    before_dispatch = (case.today - timedelta(days=10)).isoformat()
    batch = land_sheet(
        client, case.admin, "pending_receipts", ["receipt_no", *fields],
        [
            ("RECEIPT-QTY-PENDING", "SH-103", received, "数量待核"),
            ("RECEIPT-DATE-PENDING", "SH-103", "日期待核", 10),
            ("RECEIPT-BEFORE-DISPATCH", "SH-103", before_dispatch, 15),
            ("RECEIPT-LATER", "SH-103", (case.today + timedelta(days=1)).isoformat(), "数量待核"),
        ],
    )
    draft["bindings"].append({
        "object": "shipments", "kind": "detail",
        "source": {"table_name": table, "batch_id": batch, "sheet_name": "pending_receipts"},
        "fields": {field: field for field in fields},
    })
    draft["joins"].append({
        "from_table": table, "from_column": "shipment_no",
        "to_table": main["source"]["table_name"], "to_column": main["fields"]["shipment_no"],
    })
    publish_mapping_and_ruling(case, draft)
    run = run_analysis(case, case.chair, FULFILLMENT)
    assert run["metrics"]["awaiting_receipt_quantity"] == "55"
    index = next(i for i, row in enumerate(run["rows"]) if row["number"] == "SH-103")
    assert "已签收量" not in run["rows"][index]["facts"]
    saved = client.post(
        REPORTS, headers=auth, json={"analysis_id": run["analysis_id"], "title": "签收待核留档"},
    )
    checked(saved, 201)
    snapshot = read(client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    originals = {
        row["raw_doc_no"]: row for row in snapshot["evidence"] if row.get("label") == "签收待核明细"
    }
    assert set(originals) == {
        "RECEIPT-QTY-PENDING", "RECEIPT-DATE-PENDING", "RECEIPT-BEFORE-DISPATCH",
    }
    missing_quantity = originals["RECEIPT-QTY-PENDING"]
    missing_date = originals["RECEIPT-DATE-PENDING"]
    contradictory_date = originals["RECEIPT-BEFORE-DISPATCH"]
    assert missing_quantity["observed_date"] == received and missing_quantity["observed_quantity"] is None
    assert missing_date["observed_date"] is None and missing_date["observed_quantity"] == "10"
    assert contradictory_date["observed_date"] == before_dispatch and "早于出库" in contradictory_date["review_reason"]
    assert all(row["batch_id"] == batch and row["fact_row_index"] == index for row in originals.values())
    assert all(row["review_reason"] for row in originals.values()) and batch in snapshot["batch_ids"]
    assert "RECEIPT-LATER" not in str(snapshot)


@pytest.mark.case_account_logins("chair", "dept_reader", "manager")
def test_receipt_originals_are_retained_when_the_dispatch_date_cannot_be_verified(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.chair.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    shipment = next(binding for binding in draft["bindings"] if binding["object"] == "shipments")
    shipment["source"] = {"table_name": shipment["source"]["table_name"]}
    receipt_fields = ("shipment_no", "customer_signed_at", "signed_quantity", "department_id")
    receipts = "receipts_pending_dispatch"
    table = f"raw_{receipts}"
    columns = ["receipt_no", *receipt_fields]
    land_sheet(
        client, case.admin, receipts, columns,
        [("CONFIRMED", "SH-101", (case.today - timedelta(days=5)).isoformat(), 25, case.sales)],
    )
    draft["bindings"].append({
        "object": "shipments", "kind": "detail", "source": {"table_name": table},
        "fields": {field: field for field in receipt_fields},
    })
    draft["joins"].append({
        "from_table": table, "from_column": "shipment_no",
        "to_table": shipment["source"]["table_name"], "to_column": shipment["fields"]["shipment_no"],
    })
    publish_mapping_and_ruling(case, draft)
    day = (case.today - timedelta(days=2)).isoformat()
    future = (case.today + timedelta(days=1)).isoformat()
    fields = shipment["fields"]
    name = "SH-PENDING-DISPATCH"
    values = {
        "shipment_no": name, "sales_order_no": "0012", "shipped_quantity": 10,
        "shipped_date": "待核出库日期", "customer_signed_at": day, "signed_quantity": 9,
    }
    dispatch_batch = land_sheet(
        client, case.admin, "overview_shipments", list(fields.values()),
        [tuple(values.get(field) for field in fields)],
    )
    batch = land_sheet(
        client, case.admin, receipts, columns,
        [("RECEIPT-FOR-PENDING-DISPATCH", name, day, 8, case.sales),
         ("RECEIPT-IN-FUTURE", name, future, 11, case.sales)],
    )
    run = run_analysis(case, case.chair, FULFILLMENT)
    assert run["metrics"]["delivered_quantity"] == "130"
    assert all(row["number"] != name for row in run["rows"])
    saved = client.post(
        REPORTS, headers=auth, json={"analysis_id": run["analysis_id"], "title": "出库日期待核留档"},
    )
    checked(saved, 201)
    snapshot = read(client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    sources = {
        item["label"]: item for item in snapshot["evidence"]
        if item.get("business_no") == name
    }
    assert set(sources) == {"出库待核原单", "签收待核原单", "签收待核明细"}
    assert sources["出库待核原单"]["batch_id"] == dispatch_batch
    assert sources["签收待核原单"]["observed_quantity"] == "9"
    detail = sources["签收待核明细"]
    assert detail["raw_doc_no"] == "RECEIPT-FOR-PENDING-DISPATCH" and detail["batch_id"] == batch
    assert detail["observed_date"] == day and detail["observed_quantity"] == "8"
    assert "出库日期待核" in detail["review_reason"]
    assert snapshot["rows"][detail["fact_row_index"]]["number"] == "0012"
    assert batch in snapshot["batch_ids"] and "RECEIPT-IN-FUTURE" not in str(snapshot)
    scoped = run_analysis(case, case.dept_reader, FULFILLMENT)
    assert name not in str(scoped) and batch not in scoped["batch_ids"]

    other_department = read(client, auth, f"{API}/auth/me")["dept_id"]
    restricted_batch = land_sheet(
        client, case.admin, receipts, columns,
        [("RECEIPT-OTHER-DEPARTMENT", name, day, 91, other_department),
         ("RECEIPT-PROTECTED-SH-101", "SH-101", day, 93, other_department)],
    )
    manager_auth = case.manager.auth
    partial = run_analysis(case, case.manager, FULFILLMENT)
    assert all(row["number"] != name for row in partial["rows"])
    known_dispatch = next(row for row in partial["rows"] if row["number"] == "SH-101")
    assert "已签收量" not in known_dispatch["facts"]
    known_receipt = next(item for item in partial["evidence"] if item.get("raw_doc_no") == "CONFIRMED")
    assert known_receipt["label"] == "签收待核明细" and known_receipt["observed_quantity"] == "25"
    assert "RECEIPT-FOR-PENDING-DISPATCH" in str(partial)
    assert "RECEIPT-OTHER-DEPARTMENT" not in str(partial)
    assert "RECEIPT-PROTECTED-SH-101" not in str(partial)
    saved = client.post(
        REPORTS, headers=manager_auth,
        json={"analysis_id": partial["analysis_id"], "title": "部门范围签收待核"},
    )
    checked(saved, 201)
    exported = read(client, manager_auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    (visible,) = [
        item for item in exported["evidence"] if item.get("label") == "签收待核明细"
        and item.get("business_no") == name
    ]
    assert visible["raw_doc_no"] == "RECEIPT-FOR-PENDING-DISPATCH" and visible["observed_quantity"] == "8"
    assert batch in exported["batch_ids"] and restricted_batch not in exported["batch_ids"]
    assert "RECEIPT-OTHER-DEPARTMENT" not in str(exported)

    duplicate = {**values, "sales_order_no": "0007"}
    land_sheet(
        client, case.admin, "overview_shipments", list(fields.values()),
        [tuple(duplicate.get(field) for field in fields)],
    )
    ambiguous = run_analysis(case, case.chair, FULFILLMENT)
    assert "RECEIPT-FOR-PENDING-DISPATCH" not in str(ambiguous)
    assert batch not in ambiguous["batch_ids"]


def test_attribution_does_not_offer_an_unrelated_contract_with_the_same_number() -> None:
    chart = Chart(title="数量", unit="件", categories=[], series=[])
    result = AnalysisResult(
        scene=FULFILLMENT,
        business_date=date(2031, 3, 30),
        generated_at=datetime(2031, 3, 30, tzinfo=UTC),
        metrics={},
        metric_definitions={},
        chart=chart,
        trend=chart,
        narrative="核对交期",
        rows=[FactRow(
            number="SO-01", category="已确认延期", facts={"待发量": "4"},
            object_code="sales_orders", reason="待发量已超过交期",
        )],
        evidence=[
            RawEvidence(
                raw_doc_no="SO-01", business_no="SO-01", batch_id=1, source_system="台账",
                label="销售订单", object_code="sales_orders",
            ),
            RawEvidence(
                raw_doc_no="SO-01", business_no="SO-01", batch_id=2, source_system="台账",
                label="框架合同约定数量", object_code="contracts",
            ),
        ],
    )
    assert attribution_options(result)[0].evidence_indices == [0]
    bind_raw_evidence(result)
    assert [item.model_dump()["fact_row_index"] for item in result.evidence] == [0, None]
    result.rows.append(
        FactRow(number="SO-01", category="框架合同", facts={"约定数量": "10"}, object_code="contracts")
    )
    bind_raw_evidence(result)
    assert [item.model_dump()["fact_row_index"] for item in result.evidence] == [0, 1]


@pytest.mark.case_account_logins("chair", "employee")
def test_many_payment_originals_leave_room_for_the_authorized_contract_anchor(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.employee.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    payment = next(binding for binding in draft["bindings"] if binding["object"] == "payments")
    payment["source"] = {"table_name": payment["source"]["table_name"]}
    publish_mapping_and_ruling(case, draft)
    fields = payment["fields"]
    transactions = [
        {
            "payment_no": f"PAY-EVIDENCE-{index}", "contract_no": "HT-88",
            "payment_date": case.today.isoformat(), "payment_amount": 5,
        }
        for index in range(6)
    ]
    land_sheet(
        client, case.admin, "overview_payments", list(fields.values()),
        [tuple(values.get(field) for field in fields) for values in transactions],
    )
    result = run_analysis(case, case.employee, COLLECTION)
    row_index = next(i for i, row in enumerate(result["rows"]) if row["number"] == "HT-88")
    prompt = loads(loads(loads(case.traffic.prompts[-1])[-1]["content"])["资料"])
    option = next(item for item in prompt["归因候选"] if item["row_index"] == row_index)
    authorized = next(
        index for index, item in enumerate(result["evidence"])
        if item.get("document_id") == case.documents["public"].id
    )
    assert authorized in option["evidence_indices"][:3]
    assert result["attribution"]["row_index"] == row_index
    assert authorized in result["attribution"]["evidence_indices"]
    raw = next(i for i in option["evidence_indices"] if result["evidence"][i]["label"] == "回款原单")
    assert all(item.get("document_id") != case.documents["private"].id for item in result["evidence"])

    case.traffic.answer = dumps({
        "row_index": row_index, "evidence_indices": [raw, authorized], "action_index": 2,
    })
    chosen = run_analysis(case, case.employee, COLLECTION)
    assert chosen["attribution"]["evidence_indices"] == [raw, authorized]
    saved = client.post(
        REPORTS, headers=auth,
        json={"analysis_id": chosen["analysis_id"], "title": "到账与合同原文归因留档"},
    )
    checked(saved, 201)
    snapshot = read(client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    assert snapshot["attribution"]["evidence_indices"] == [raw, authorized]


@pytest.mark.case_account_logins("chair")
def test_stale_manual_contract_link_follows_standard_reviewability(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    sources = {item["object"]: item for item in draft["bindings"]}
    sources["customers"]["source"] = {"table_name": sources["customers"]["source"]["table_name"]}
    contract = sources["contracts"]
    fields = contract["fields"]
    client_department = read(client, case.chair.auth, f"{API}/auth/me")["dept_id"]
    rows = []
    for customer, amount in (("C-01", "坏金额甲"), ("C-22", "坏金额乙")):
        contents = {
            "contract_no": "HT-88", "customer_no": customer, "contract_type": "framework",
            "contract_amount": amount, "signed_date": (case.today - timedelta(days=15)).isoformat(),
            "department_id": client_department, "owner_user_id": case.chair.id,
        }
        rows.append(tuple(contents.get(key) for key in fields))
    contract["source"] = {"table_name": contract["source"]["table_name"]}
    land_sheet(
        client, case.admin, "overview_customers", ["customer_no", "customer_name"],
        [("C-22", "合成客户甲")],
    )
    publish_mapping_and_ruling(case, draft)
    # 生效后收到异常批次，既有映射仍可继续读取并标记歧义。
    land_sheet(client, case.admin, "overview_contracts", list(fields.values()), rows)
    choices = contract_records(client, case.chair.auth, "HT-88")
    ambiguous_amounts = [item for item in choices if item["contract_amount"] is None]
    assert len(ambiguous_amounts) == 2
    selected = next(item for item in ambiguous_amounts if item["customer_name"] != "合成客户甲")
    original = case.documents["public"]
    href = document_url(original.id, "contract-link")
    checked(client.put(href, headers=case.chair.auth, json={"record_id": selected["id"]}), 200)
    assert any(row.get("document_id") == original.id for row in run_analysis(
        case, case.chair, COLLECTION
    )["evidence"])
    land_sheet(
        client, case.admin, "overview_customers", ["customer_no", "customer_name"],
        [("C-22", selected["customer_name"])],
    )
    # 两个客户名称均不可确认，原始无效金额无法在正式台账区分记录。
    land_sheet(
        client, case.admin, "overview_customers", ["customer_no", "customer_name"],
        [("C-01", None)],
    )
    assert read(client, case.chair.auth, href)["status"] == "NEEDS_REVIEW"
    run = run_analysis(case, case.chair, COLLECTION)
    assert all(row.get("document_id") != original.id for row in run["evidence"])


@pytest.mark.case_account_logins("chair", "employee")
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
