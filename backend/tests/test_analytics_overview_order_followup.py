import json

import pytest

from tests.test_analytics_overview_contract import (
    LETTER,
    OVERVIEW,
    OWNERSHIP,
    Case,
    case,  # noqa: F401 - 注册共享业务夹具
    checked,
    orders,
    read,
    read_list,
    receivables,
    supplement_path,
)
from tests.test_ontology_mapping_contract import MAPPINGS, Rows, activate, land_sheet, validate
from tests.test_system_contract import JsonObject

SHIPMENT_COLUMNS = [
    "shipment_no",
    "sales_order_no",
    "shipped_quantity",
    "shipped_date",
    "customer_signed_at",
    "signed_quantity",
]
ORDER_COLUMNS = [
    "sales_order_no",
    "contract_no",
    "opportunity_no",
    "product_code",
    "order_quantity",
    "order_amount",
    "promised_date",
    *OWNERSHIP.values(),
    *LETTER.values(),
]


def active_draft(case_data: Case) -> JsonObject:
    overview = read(case_data.client, case_data.reader.auth, OVERVIEW)
    mapping_id = overview["mapping_version_id"]
    return read(case_data.client, case_data.admin, f"{MAPPINGS}/versions/{mapping_id}")["draft"]


def publish_shipment_rows(case_data: Case, entries: Rows, *, owned: bool = False) -> None:
    draft = active_draft(case_data)
    ownership = OWNERSHIP if owned else {}
    for binding in draft["bindings"]:
        if binding["object"] == "shipments":
            binding["source"] = {"table_name": binding["source"]["table_name"]}
            binding["fields"].update(ownership)
    land_sheet(
        case_data.client,
        case_data.admin,
        "overview_shipments",
        [*SHIPMENT_COLUMNS, *ownership.values()],
        entries,
    )
    check = validate(case_data.client, case_data.admin, draft)
    assert check["valid"], check["issues"]
    activate(case_data.client, case_data.admin, draft)


def publish_detail(
    case_data: Case, object_code: str, key: str, fields: dict[str, str], entries: Rows
) -> None:
    client, admin = case_data.client, case_data.admin
    draft = active_draft(case_data)
    source = f"followup_{object_code}_detail"
    table = f"raw_{source}"
    batch = land_sheet(client, admin, source, list(fields.values()), entries)
    parent = next(binding for binding in draft["bindings"] if binding["object"] == object_code)
    if object_code == "sales_orders":
        parent["fields"].pop("order_quantity")
    draft["bindings"].append(
        {
            "object": object_code,
            "kind": "detail",
            "source": {"table_name": table, "batch_id": batch, "sheet_name": source},
            "fields": fields,
        }
    )
    draft["joins"].append(
        {
            "from_table": table,
            "from_column": fields[key],
            "to_table": parent["source"]["table_name"],
            "to_column": parent["fields"][key],
        }
    )
    validation = validate(client, admin, draft)
    assert validation["valid"], validation["issues"]
    activate(client, admin, draft)


@pytest.mark.case_account_logins("reader")
def test_future_dispatch_is_not_a_shipment_fact_or_missing_receipt(case: Case) -> None:  # noqa: F811
    publish_shipment_rows(case, [("SCHEDULED", "ORD-15", 8, case.day(4), None, None)])
    item = orders(read(case.client, case.reader.auth, OVERVIEW))["ORD-15"]
    assert (item["labels"], item["unshipped_quantity"], item["shipments"]) == ([], "10", [])


@pytest.mark.case_account_logins("reader")
def test_future_signing_is_missing_evidence_but_today_and_history_still_count(case: Case) -> None:  # noqa: F811
    publish_shipment_rows(
        case,
        [
            ("SIGN-AHEAD", "ORD-12", 8, case.day(-2), case.day(4), 5),
            ("SIGN-TODAY", "ORD-15", 8, case.day(0), case.day(0), 5),
            ("SIGN-HISTORY", "ORD-16", 8, case.day(-3), case.day(-1), 5),
            ("SIGN-BEFORE-SHIP", "ORD-30", 8, case.day(-1), case.day(-2), 5),
            ("UNKNOWN-DISPATCH", "ORD-31", 8, None, None, None),
        ],
    )
    items = orders(read(case.client, case.reader.auth, OVERVIEW))
    future = items["ORD-12"]
    assert future["labels"] == ["缺签收凭据"] and future["unshipped_quantity"] == "2"
    (shipment,) = future["shipments"]
    assert shipment["shipped_quantity"] == "8"
    assert (
        shipment["signed_date"]
        is shipment["signed_quantity"]
        is shipment["difference_quantity"]
        is None
    )
    for key in ("ORD-15", "ORD-16"):
        item = items[key]
        assert item["labels"] == ["发收有差异"] and item["unshipped_quantity"] == "2"
        assert item["shipments"][0]["difference_quantity"] == "3"
    inverted = items["ORD-30"]
    assert inverted["labels"] == ["缺签收凭据"]
    assert inverted["shipments"][0]["signed_date"] is None
    undated = items["ORD-31"]
    assert undated["labels"] == []
    assert undated["unshipped_quantity"] is None


def test_ambiguous_order_remains_actionable_and_exposes_only_scoped_source_rows(case: Case) -> None:  # noqa: F811
    client, admin = case.client, case.admin
    draft = active_draft(case)
    pinned = None
    for binding in draft["bindings"]:
        if binding["object"] == "sales_orders":
            pinned = binding["source"]
            binding["source"] = {"table_name": pinned["table_name"]}
    assert pinned is not None
    activate(client, admin, draft)
    before = orders(read(client, case.reader.auth, OVERVIEW))["0007"]
    assert before["order_quantity"] == "60"
    assert before["shipments"][0]["shipment_no"] == "SH-101"

    group = read(client, case.editor.auth, "/api/v1/auth/me")["dept_id"]
    added = land_sheet(
        client,
        admin,
        "overview_sales_orders",
        ORDER_COLUMNS,
        [
            (
                "0007",
                "HT-01",
                "CRM-01",
                "P-01",
                90,
                900,
                case.day(-3),
                case.editor.id,
                group,
                "FINANCE-ONLY-REFERENCE",
                None,
                None,
            ),
        ],
    )
    assert not validate(client, admin, draft)["valid"]
    overview = read(client, case.reader.auth, OVERVIEW)
    full = orders(overview)["0007"]
    assert full["order_quantity"] is None
    assert full["unshipped_quantity"] is None
    assert full["shipments"] == [] and full["labels"] == []
    assert {
        (row["batch_id"], row["raw_doc_no"], row["order_quantity"])
        for row in full["review_sources"]
    } == {(pinned["batch_id"], "0007", "60"), (added, "0007", "90")}

    (work,) = overview["work_orders"]
    assert work["review_order_nos"] == ["0007"]
    assert work["allocations"] == [{"sales_order_no": "0012", "allocated_quantity": "30"}]
    assert (work["unallocated_label"], work["unallocated_quantity"]) == ("分配待定", "70")

    scoped = read(client, case.scoped.auth, OVERVIEW)
    assert not scoped["work_orders"]
    restricted = orders(scoped)["0007"]
    assert restricted["shipments"] == [] and restricted["order_quantity"] is None
    (visible,) = restricted["review_sources"]
    assert (visible["batch_id"], visible["raw_doc_no"], visible["order_quantity"]) == (
        pinned["batch_id"],
        "0007",
        "60",
    )
    assert [row["reference_no"] for row in restricted["reference_letters"]] == ["LF-01"]

    for binding in draft["bindings"]:
        if binding["object"] == "sales_orders":
            binding["source"] = pinned
    activate(client, admin, draft)
    resolved = orders(read(client, case.scoped.auth, OVERVIEW))["0007"]
    assert set(resolved["labels"]) == {"已确认延期", "发收有差异"}
    assert resolved["unshipped_quantity"] == "30"
    assert resolved["shipments"][0]["shipment_no"] == "SH-101"
    assert not resolved.get("review_sources")


@pytest.mark.case_account_logins("reader")
def test_offset_timestamps_follow_the_same_business_day_as_the_overview(case: Case) -> None:  # noqa: F811
    day = case.day(0)
    local_tomorrow = f"{day}T16:30:00Z"
    local_today = f"{case.day(-1)}T16:30:00+00:00"
    publish_shipment_rows(
        case,
        [
            ("FUTURE-DISPATCH", "ORD-15", 8, local_tomorrow, None, None),
            ("FUTURE-RECEIPT", "ORD-12", 8, local_today, local_tomorrow, 5),
            ("TODAY-RECEIPT", "ORD-16", 8, case.day(-1), local_today, 5),
        ],
    )
    result = orders(read(case.client, case.reader.auth, OVERVIEW))
    assert result["ORD-15"]["shipments"] == []
    assert result["ORD-12"]["labels"] == ["缺签收凭据"]
    assert result["ORD-12"]["shipments"][0]["shipped_date"] == day
    assert result["ORD-16"]["shipments"][0]["signed_date"] == day


@pytest.mark.case_account_logins("reader")
def test_unambiguous_receipt_detail_is_used_and_duplicate_main_receipts_are_not(case: Case) -> None:  # noqa: F811
    publish_shipment_rows(
        case,
        [
            ("JOINED-RECEIPT", "ORD-15", 8, case.day(-2), None, None),
            ("CONFLICT-RECEIPT", "ORD-12", 8, case.day(-2), case.day(-1), 5),
            ("CONFLICT-RECEIPT", "ORD-12", 8, case.day(-2), case.day(-1), 6),
        ],
    )
    publish_detail(
        case,
        "shipments",
        "shipment_no",
        {field: field for field in ("shipment_no", "customer_signed_at", "signed_quantity")},
        [("JOINED-RECEIPT", case.day(-1), 5)],
    )
    result = orders(read(case.client, case.reader.auth, OVERVIEW))
    assert result["ORD-15"]["labels"] == ["发收有差异"]
    assert result["ORD-15"]["shipments"][0]["difference_quantity"] == "3"
    assert result["ORD-12"]["labels"] == ["缺签收凭据"]
    (evidence,) = result["ORD-12"]["shipments"]
    assert evidence["shipped_quantity"] == "8"
    assert evidence["signed_quantity"] is evidence["difference_quantity"] is None


def test_order_detail_respects_its_independent_organization_ownership(case: Case) -> None:  # noqa: F811
    editor = read(case.client, case.editor.auth, "/api/v1/auth/me")
    scoped = read(case.client, case.scoped.auth, "/api/v1/auth/me")
    publish_detail(
        case,
        "sales_orders",
        "sales_order_no",
        {"sales_order_no": "sales_order_no", "order_quantity": "order_quantity", **OWNERSHIP},
        [
            ("0007", 60, case.scoped.id, scoped["dept_id"]),
            ("0007", 90, case.editor.id, editor["dept_id"]),
        ],
    )
    visible = orders(read(case.client, case.reader.auth, OVERVIEW))["0007"]
    restricted = orders(read(case.client, case.scoped.auth, OVERVIEW))["0007"]
    assert visible["order_quantity"] == "150"
    assert restricted["order_quantity"] is restricted["unshipped_quantity"] is None


def test_ambiguous_shipment_keeps_a_review_link_without_publishing_conflicting_activity(
    case: Case,  # noqa: F811
) -> None:
    dispatch_day = case.day(-2)
    sign_day = case.day(-1)
    publish_shipment_rows(
        case,
        [
            ("SAME-NUMBER", "ORD-15", 8, dispatch_day, sign_day, 5),
            ("SAME-NUMBER", "ORD-16", 8, dispatch_day, sign_day, 8),
            ("DISPUTED-QTY", "ORD-12", 8, dispatch_day, sign_day, 5),
            ("DISPUTED-QTY", "ORD-12", 9, dispatch_day, sign_day, 5),
            ("SCOPED-LINK", "0007", 8, dispatch_day, sign_day, 5),
            ("SCOPED-LINK", "0012", 90, dispatch_day, sign_day, 90),
            ("FUTURE-MATCH", "ORD-30", 8, dispatch_day, sign_day, 5),
            ("FUTURE-MATCH", "ORD-31", 8, case.day(1), None, None),
        ],
    )
    result = orders(read(case.client, case.reader.auth, OVERVIEW))
    for order_no, shipment_no in (
        ("ORD-15", "SAME-NUMBER"),
        ("ORD-16", "SAME-NUMBER"),
        ("ORD-12", "DISPUTED-QTY"),
    ):
        row = result[order_no]
        assert row["labels"] == row["shipments"] == []
        assert row["unshipped_quantity"] is None
        assert row["review_shipment_nos"] == [shipment_no]
    restricted = orders(read(case.client, case.scoped.auth, OVERVIEW))
    assert "0012" not in restricted
    own = restricted["0007"]
    assert own["review_shipment_nos"] == ["SCOPED-LINK"]
    assert [row["shipment_no"] for row in own["shipments"]] == ["SH-101"]
    assert result["ORD-30"]["shipments"][0]["difference_quantity"] == "3"
    assert not result["ORD-31"]["review_shipment_nos"]


@pytest.mark.case_account_logins("reader")
def test_future_same_number_does_not_detach_an_already_linked_receipt(case: Case) -> None:  # noqa: F811
    publish_shipment_rows(case, [("SIGNED-DETAIL", "ORD-15", 8, case.day(-2), None, None)])
    publish_detail(
        case,
        "shipments",
        "shipment_no",
        {field: field for field in ("shipment_no", "customer_signed_at", "signed_quantity")},
        [("SIGNED-DETAIL", case.day(-1), 5)],
    )
    land_sheet(
        case.client,
        case.admin,
        "overview_shipments",
        SHIPMENT_COLUMNS,
        [("SIGNED-DETAIL", "ORD-16", 8, case.day(1), None, None)],
    )
    current = orders(read(case.client, case.reader.auth, OVERVIEW))
    assert current["ORD-15"]["labels"] == ["发收有差异"]
    assert current["ORD-15"]["shipments"][0]["difference_quantity"] == "3"
    assert not current["ORD-16"]["shipments"]


def test_shipment_main_rows_obey_their_independent_ownership(case: Case) -> None:  # noqa: F811
    other = read(case.client, case.editor.auth, "/api/v1/auth/me")
    own = read(case.client, case.scoped.auth, "/api/v1/auth/me")
    publish_shipment_rows(
        case,
        [
            (
                "VISIBLE-SHIP",
                "0007",
                8,
                case.day(-2),
                case.day(-1),
                5,
                case.scoped.id,
                own["dept_id"],
            ),
            (
                "WITHHELD-SHIP",
                "0007",
                50,
                case.day(-2),
                case.day(-1),
                10,
                case.editor.id,
                other["dept_id"],
            ),
        ],
        owned=True,
    )
    full = orders(read(case.client, case.reader.auth, OVERVIEW))["0007"]
    assert {row["shipment_no"] for row in full["shipments"]} >= {"VISIBLE-SHIP", "WITHHELD-SHIP"}
    partial = orders(read(case.client, case.scoped.auth, OVERVIEW))["0007"]
    assert [row["shipment_no"] for row in partial["shipments"]] == ["VISIBLE-SHIP"]
    assert partial["unshipped_quantity"] is None and not partial["review_shipment_nos"]


def test_missing_receipt_detail_coverage_does_not_confirm_the_main_receipt(case: Case) -> None:  # noqa: F811
    other = read(case.client, case.editor.auth, "/api/v1/auth/me")
    publish_shipment_rows(
        case,
        [
            ("SCOPED-RECEIPT", "0007", 8, case.day(-2), case.day(-1), 5),
            ("CURRENT-VERIFIED", "0007", 8, case.day(-2), case.day(-1), 5),
        ],
    )
    publish_detail(
        case,
        "shipments",
        "shipment_no",
        {
            **{field: field for field in ("shipment_no", "customer_signed_at", "signed_quantity")},
            **OWNERSHIP,
        },
        [
            ("SCOPED-RECEIPT", case.day(-1), 6, case.editor.id, other["dept_id"]),
            ("CURRENT-VERIFIED", case.day(-3), 6, case.editor.id, other["dept_id"]),
            ("CURRENT-VERIFIED", case.day(1), 6, case.editor.id, other["dept_id"]),
        ],
    )
    for viewer in (case.reader, case.scoped):
        order = orders(read(case.client, viewer.auth, OVERVIEW))["0007"]
        shipments = {item["shipment_no"]: item for item in order["shipments"]}
        row = shipments["SCOPED-RECEIPT"]
        assert row["shipped_quantity"] == "8"
        assert row["signed_quantity"] is row["difference_quantity"] is None
        assert shipments["CURRENT-VERIFIED"]["difference_quantity"] == "3"


def test_receivable_totals_require_coverage_of_independently_owned_payments(case: Case) -> None:  # noqa: F811
    own = read(case.client, case.scoped.auth, "/api/v1/auth/me")
    other = read(case.client, case.editor.auth, "/api/v1/auth/me")
    table = "overview_payments"
    batch = land_sheet(
        case.client,
        case.admin,
        table,
        [
            "payment_no",
            "invoice_no",
            "contract_no",
            "payment_date",
            "payment_amount",
            *OWNERSHIP.values(),
        ],
        [
            ("DUE-PAID-FIRST", None, "HT-LATE", case.day(-5), 250, case.scoped.id, own["dept_id"]),
            (
                "DUE-PAID-OTHER",
                None,
                "HT-LATE",
                case.day(-3),
                450,
                case.editor.id,
                other["dept_id"],
            ),
            (
                "FUTURE-STILL-OPEN",
                None,
                "HT-SOON",
                case.day(2),
                800,
                case.editor.id,
                other["dept_id"],
            ),
        ],
    )
    draft = active_draft(case)
    binding = next(binding for binding in draft["bindings"] if binding["object"] == "payments")
    binding["source"] = {"table_name": f"raw_{table}", "batch_id": batch, "sheet_name": table}
    binding["fields"].update(OWNERSHIP)
    assert validate(case.client, case.admin, draft)["valid"]
    activate(case.client, case.admin, draft)
    full = receivables(read(case.client, case.reader.auth, OVERVIEW))
    assert full["HT-LATE"]["status"] == "已结清" and full["HT-LATE"]["paid_amount"] == "700"
    visible = receivables(read(case.client, case.scoped.auth, OVERVIEW))
    restricted = visible["HT-LATE"]
    assert restricted["status"] == "资料不足·待补依据"
    assert restricted["paid_amount"] is restricted["outstanding_amount"] is None
    assert "payment_amount" in restricted["missing_items"]
    assert visible["HT-SOON"]["paid_amount"] == "0"

    settled_path = supplement_path(restricted)
    body = {"confirmed_amount": "900", "explanation": "已核对结算金额。"}
    rejected = (
        case.client.put(settled_path, headers=case.scoped.auth, json=body),
        case.client.post(
            settled_path,
            headers=case.scoped.auth,
            data={"basis": json.dumps(body)},
            files={"attachments": ("结算单.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
        ),
        case.client.put(settled_path, headers=case.editor.auth, json=body),
    )
    assert tuple(response.status_code for response in rejected) == (409, 409, 409)
    for response in rejected:
        assert response.json() == {"detail": "当前合同无需补录结算依据"}
    assert not restricted["can_supplement"]
    assert read_list(case.client, case.editor.auth, f"{settled_path}/history") == []
    assert receivables(read(case.client, case.reader.auth, OVERVIEW))["HT-LATE"] == full["HT-LATE"]

    missing = visible["HT-77"]
    assert missing["can_supplement"] and "payment_term" in missing["missing_items"]
    missing_path = supplement_path(missing)
    first = {"due_date": case.day(-2), "explanation": "已核对余款截止日。"}
    checked(case.client.put(missing_path, headers=case.scoped.auth, json=first), 204)
    fresh = receivables(read(case.client, case.scoped.auth, OVERVIEW))["HT-77"]
    assert fresh["status"] == "已确认逾期" and fresh["can_supplement"]
    later = {"base_version": 1, "due_date": case.day(2), "explanation": "复核余款截止日。"}
    checked(case.client.put(missing_path, headers=case.scoped.auth, json=later), 204)
    versions = read_list(case.client, case.editor.auth, f"{missing_path}/history")
    assert [item["version"] for item in versions] == [2, 1]
    assert all(item["attachments"] == [] for item in versions)


@pytest.mark.case_account_logins("reader")
def test_future_payments_do_not_conflict_and_unknown_dates_wait(case: Case) -> None:  # noqa: F811
    table = "overview_payments"
    draft = active_draft(case)
    binding = next(binding for binding in draft["bindings"] if binding["object"] == "payments")
    binding["source"] = {"table_name": f"raw_{table}"}
    assert validate(case.client, case.admin, draft)["valid"]
    activate(case.client, case.admin, draft)
    before = receivables(read(case.client, case.reader.auth, OVERVIEW))

    land_sheet(
        case.client,
        case.admin,
        table,
        ["payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"],
        [
            ("PAY-CLOSED", None, "HT-PAID", case.day(1), 100),
            ("FUTURE-REVERSAL", None, "HT-TODAY", f"{case.day(0)}T16:01:00Z", -50),
            ("UNDATED-RECEIPT", None, "HT-SOON", None, 400),
            ("CURRENT-REVERSAL", None, "HT-LATE", case.day(0), -30),
        ],
    )
    after = receivables(read(case.client, case.reader.auth, OVERVIEW))
    for contract_no in ("HT-PAID", "HT-TODAY"):
        assert after[contract_no] == before[contract_no]
    for contract_no in ("HT-SOON", "HT-LATE"):
        waiting = after[contract_no]
        assert waiting["status"] == "资料不足·待补依据"
        assert waiting["paid_amount"] is waiting["outstanding_amount"] is None
