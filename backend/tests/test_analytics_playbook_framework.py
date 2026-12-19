import os
from datetime import timedelta
from decimal import Decimal
from json import loads
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request
from test_analytics_playbook_contract import (
    FULFILLMENT,
    RUNS,
    PlaybookCase,
    active_version,
    run_analysis,
    upload_evidence,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_playbook_live_ui import test_live_otc_workbench as run_live_workbench
from test_analytics_reports_contract import REPORTS
from test_contract_link_transfer_contract import contract_records
from test_knowledge_library_contract import Member, create_space, document_url

from app.core.policy import get_permission_context
from app.modules.analytics.playbook_service import calculate_otc_facts
from tests.test_analytics_overview_contract import checked, read
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, Rows, activate, land_sheet, validate
from tests.test_system_contract import API


def prepare_contract_quantity(
    case: PlaybookCase,
    agreed: int,
    *,
    dated: bool = True,
    future_batches: bool = False,
    scoped_shipments: bool = False,
) -> tuple[str, int | str]:
    client, admin = case.client, case.admin
    draft = read(client, admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    draft["enabled_paths"].append("direct")
    bindings = {item["object"]: item for item in draft["bindings"]}
    employee_dept = read(client, case.employee.auth, f"{API}/auth/me")["dept_id"]
    chair_dept = read(client, case.chair.auth, f"{API}/auth/me")["dept_id"]
    framework_owner, framework_dept = (
        (case.dept_reader.id, case.sales) if scoped_shipments else (case.chair.id, chair_dept)
    )

    def day(offset: int) -> str:
        return (case.today + timedelta(days=offset)).isoformat()

    contract_fields = (
        "contract_no",
        "customer_no",
        "contract_type",
        "signed_date",
        "contract_amount",
        "contract_quantity",
        "owner_user_id",
        "department_id",
    )
    names = ("HT-77", "HT-88", "HT-TODAY", "HT-LATE", "HT-SOON", "HT-TRIGGER", "HT-PAID")
    contract_table = "framework_execution_contracts" if future_batches else "overview_contracts"
    contract_batch = land_sheet(
        client,
        admin,
        contract_table,
        list(contract_fields),
        [
            ("HT-01", "C-01", "framework", day(-30), 1000, agreed, case.employee.id, employee_dept),
            (
                "HT-31",
                "C-01",
                "framework",
                day(-30) if dated else None,
                900,
                50,
                framework_owner,
                framework_dept,
            ),
            *(
                (key, "C-01", "direct", day(-30), 800, 1000, case.chair.id, chair_dept)
                for key in names
            ),
        ],
    )
    bindings["contracts"]["fields"] = {key: key for key in contract_fields}
    if future_batches:
        source = bindings["contracts"]["source"]["table_name"]
        table = f"raw_{contract_table}"
        bindings["contracts"]["source"] = {"table_name": table}
        for join in draft["joins"]:
            for key in ("from_table", "to_table"):
                if join[key] == source:
                    join[key] = table
    else:
        bindings["contracts"]["source"]["batch_id"] = contract_batch
    land_sheet(
        client,
        admin,
        "overview_opportunities",
        ["opportunity_no", "customer_no", "contract_no"],
        [("CRM-DIRECT", "C-01", "HT-77"), ("CRM-FRAME", "C-01", "HT-31")],
    )
    bindings["opportunities"]["source"] = {"table_name": "raw_overview_opportunities"}
    sales_fields = bindings["sales_orders"]["fields"]
    land_sheet(
        client,
        admin,
        "overview_sales_orders",
        list(sales_fields.values()),
        [
            tuple(
                {
                    "sales_order_no": order,
                    "contract_no": contract,
                    "opportunity_no": opportunity,
                    "product_code": "P-01",
                    "order_quantity": 100,
                    "order_amount": 500,
                    "promised_date": day(1),
                    "owner_user_id": owner,
                    "department_id": department,
                }.get(key)
                for key in sales_fields
            )
            for order, contract, opportunity, owner, department in (
                ("OTC-DIRECT", "HT-77", "CRM-DIRECT", case.chair.id, chair_dept),
                ("OTC-FRAME", "HT-31", "CRM-FRAME", framework_owner, framework_dept),
            )
        ],
    )
    bindings["sales_orders"]["source"] = {"table_name": "raw_overview_sales_orders"}
    shipment_fields = [
        "shipment_no", "sales_order_no", "shipped_quantity", "shipped_date",
        "customer_signed_at", "signed_quantity",
    ]
    shipments: Rows = [
        ("SH-DIRECT", "OTC-DIRECT", 80, day(-1), day(0), 78),
        ("SH-FRAME", "OTC-FRAME", 20, day(-1), day(0), 10),
    ]
    if scoped_shipments:
        shipment_fields.append("department_id")
        shipments = [
            (*shipments[0], chair_dept),
            (*shipments[1], framework_dept),
            ("SH-FRAME-RESTRICTED", "OTC-FRAME", 40, day(-1), day(0), 35, chair_dept),
        ]
        bindings["shipments"]["fields"]["department_id"] = "department_id"
    land_sheet(client, admin, "overview_shipments", shipment_fields, shipments)
    bindings["shipments"]["source"] = {"table_name": "raw_overview_shipments"}
    source_name = "playbook_framework_receipts"
    source_table = f"raw_{source_name}"
    receipt_fields = ("shipment_no", "customer_signed_at", "signed_quantity")
    receipt_batch = land_sheet(
        client,
        admin,
        source_name,
        list(receipt_fields),
        [
            ("SH-103", day(-2), 50),
        ],
    )
    draft["bindings"].append(
        {
            "object": "shipments",
            "kind": "detail",
            "source": {
                "batch_id": receipt_batch,
                "table_name": source_table,
                "sheet_name": source_name,
            },
            "fields": {key: key for key in receipt_fields},
        }
    )
    draft["joins"].append(
        {
            "from_table": source_table,
            "from_column": "shipment_no",
            "to_table": "raw_overview_shipments",
            "to_column": "shipment_no",
        }
    )
    checked_mapping = validate(client, admin, draft)
    assert checked_mapping["valid"], checked_mapping["issues"]
    mapping_id = activate(client, admin, draft)["id"]
    card = client.post(
        RULINGS,
        headers=case.chair.auth,
        json={
            "name": "框架合同交付裁决",
            "metric_code": "delivered_quantity",
            "owner_user_id": case.chair.id,
            "mapping_version_id": mapping_id,
            "batch_id": case.shipment_batch,
            "positions": [
                {"department_id": case.sales, "method": SHIP},
                {"department_id": chair_dept, "method": SIGN},
            ],
        },
    )
    checked(card, 201)
    card_path = f"{RULINGS}/{card.json()['id']}"
    active_version(client, case.chair.auth, card_path, SHIP, case.today - timedelta(days=1))
    return card_path, contract_batch


def test_framework_contract_rate_uses_scoped_orders_and_current_delivery_ruling(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    card, contract_batch = prepare_contract_quantity(case, 200)
    shipped = run_analysis(case, case.chair, FULFILLMENT)
    assert shipped["framework_execution"] == {
        "unit": "ratio",
        "rate": "0.6",
        "delivered_quantity": "150",
        "agreed_quantity": "250",
        "reasons": [],
    }
    assert shipped["metrics"]["framework_execution_rate"] == "0.6"
    assert shipped["metrics"]["delivered_quantity"] == "230"
    denominators = [item for item in shipped["evidence"] if item.get("label") == "框架合同约定数量"]
    assert {item["raw_doc_no"] for item in denominators} == {"HT-01", "HT-31"}
    assert all(item["batch_id"] == contract_batch for item in denominators)
    assert contract_batch in shipped["batch_ids"]
    employee = run_analysis(case, case.employee, FULFILLMENT)
    assert employee["metrics"]["framework_execution_rate"] is None
    assert "范围无法完整核对" in str(employee["framework_execution"]["reasons"])
    assert employee["framework_execution"]["agreed_quantity"] is None
    (visible,) = [
        item for item in employee["evidence"]
        if item.get("label") == "框架合同约定数量待核"
    ]
    assert visible["raw_doc_no"] == "HT-01" and visible["observed_quantity"] is None

    active_version(case.client, case.chair.auth, card, SIGN, case.today)
    signed = run_analysis(case, case.chair, FULFILLMENT)
    assert signed["metrics"]["framework_execution_rate"] == "0.5"
    assert signed["framework_execution"]["delivered_quantity"] == "125"
    assert signed["metrics"]["delivered_quantity"] == "203"

    state = cast(FastAPI, case.client.app).state
    with state.session_factory() as db:
        request = Request(
            {
                "type": "http",
                "app": case.client.app,
                "headers": [(b"x-workspace-id", str(case.chair.workspace).encode())],
                "query_string": b"",
            }
        )
        token = case.chair.auth["Authorization"].removeprefix("Bearer ")
        context = get_permission_context(
            request,
            db,
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        )
        sent = len(case.traffic.prompts)
        facts = calculate_otc_facts(
            context,
            FULFILLMENT,
            case.today,
            db=db,
            storage=state.storage_provider,
        )
        assert facts.metrics["framework_execution_rate"] == Decimal("0.5")
        assert len(case.traffic.prompts) == sent


def test_legacy_mapping_without_denominator_still_snapshots_visible_framework_originals(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client, auth = case.client, case.chair.auth
    draft = read(client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    contract = next(binding for binding in draft["bindings"] if binding["object"] == "contracts")
    assert "contract_quantity" not in contract["fields"]
    batch = contract["source"]["batch_id"]

    run = run_analysis(case, case.chair, FULFILLMENT)
    assert run["framework_execution"]["rate"] is None
    reason = "当前生效映射缺少框架合同约定数量。"
    assert run["framework_execution"]["reasons"] == [reason]
    saved = client.post(
        REPORTS, headers=auth, json={"analysis_id": run["analysis_id"], "title": "旧映射框架原单"},
    )
    checked(saved, 201)
    snapshot = read(client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    original = next(
        item for item in snapshot["evidence"]
        if item.get("label") == "框架合同约定数量待核" and item["raw_doc_no"] == "HT-01"
    )
    assert original["observed_quantity"] is None and original["review_reason"] == reason
    assert original["observed_date"] and original["batch_id"] == batch and batch in snapshot["batch_ids"]
    employee = run_analysis(case, case.employee, FULFILLMENT)
    assert {
        item["raw_doc_no"] for item in employee["evidence"]
        if item.get("label") == "框架合同约定数量待核"
    } == {"HT-88"}


@pytest.mark.case_account_logins("chair", "employee")
def test_framework_contract_rate_with_zero_denominator_is_unavailable(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    _, batch = prepare_contract_quantity(case, 0)
    result = run_analysis(case, case.chair, FULFILLMENT)
    assert result["metrics"]["framework_execution_rate"] is None
    assert "约定数量为零" in str(result["framework_execution"]["reasons"])
    saved = case.client.post(
        REPORTS, headers=case.chair.auth,
        json={"analysis_id": result["analysis_id"], "title": "约定数待核留档"},
    )
    checked(saved, 201)
    snapshot = read(case.client, case.chair.auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    originals = {
        item["raw_doc_no"]: item for item in snapshot["evidence"]
        if item.get("label") in {"框架合同约定数量", "框架合同约定数量待核"}
    }
    assert set(originals) == {"HT-01", "HT-31"}
    assert all(item["batch_id"] == batch and item["observed_date"] for item in originals.values())
    assert originals["HT-31"]["observed_quantity"] == "50"
    assert originals["HT-01"]["observed_quantity"] == "0"
    assert originals["HT-01"]["review_reason"] in snapshot["framework_execution"]["reasons"]
    assert batch in snapshot["batch_ids"]


@pytest.mark.case_account_logins("chair", "employee")
def test_framework_without_a_verified_signing_date_is_not_counted_for_a_past_business_day(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    prepare_contract_quantity(case, 200, dated=False)
    response = case.client.post(
        RUNS,
        headers=case.chair.auth,
        json={"scene": FULFILLMENT, "business_date": (case.today - timedelta(days=1)).isoformat()},
    )
    checked(response, 201)
    result = response.json()["framework_execution"]
    assert result["rate"] is None and result["agreed_quantity"] is None
    assert "缺少可核实的签订日期" in str(result["reasons"])


def test_missing_shipment_scope_keeps_the_contract_reference_without_the_denominator(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    _, batch = prepare_contract_quantity(case, 200, scoped_shipments=True)
    full = run_analysis(case, case.chair, FULFILLMENT)
    assert full["framework_execution"]["rate"] == "0.76"
    assert any(row.get("raw_doc_no") == "SH-FRAME-RESTRICTED" for row in full["evidence"])
    auth = case.dept_reader.auth
    scoped = run_analysis(case, case.dept_reader, FULFILLMENT)
    assert scoped["framework_execution"]["rate"] is None
    assert scoped["framework_execution"]["agreed_quantity"] is None
    assert "完整发收依据" in str(scoped["framework_execution"]["reasons"])
    assert "SH-FRAME-RESTRICTED" not in str(scoped)

    saved = case.client.post(
        REPORTS, headers=auth,
        json={"analysis_id": scoped["analysis_id"], "title": "本部门发收待核留档"},
    )
    checked(saved, 201)
    snapshot = read(case.client, auth, f"{REPORTS}/{saved.json()['id']}/export")["snapshot"]
    (original,) = [
        row for row in snapshot["evidence"] if row.get("label") == "框架合同约定数量待核"
    ]
    assert original["raw_doc_no"] == "HT-31" and original["batch_id"] == batch
    assert original["observed_quantity"] is None and original["observed_date"]
    assert "SH-FRAME-RESTRICTED" not in str(snapshot)


@pytest.mark.case_account_logins("chair", "employee")
def test_later_same_number_contract_does_not_change_historical_framework_execution(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    _, original = prepare_contract_quantity(case, 200, future_batches=True)
    query = {"scene": FULFILLMENT, "business_date": (case.today - timedelta(days=1)).isoformat()}
    result = case.client.post(RUNS, headers=case.chair.auth, json=query)
    checked(result, 201)
    initial = result.json()
    assert initial["framework_execution"]["rate"] == "0.6"
    auth = case.chair.auth
    owner = Member(case.chair.id, case.chair.username, auth)
    space = create_space(case.client, case.admin, "测试合同引用归属", [owner])
    due = case.today + timedelta(days=45)
    late_doc = upload_evidence(
        case.client, owner, space, "HT-01", "晚签流转交货依据.pdf",
        (f"应于{due.year}年{due.month}月{due.day}日交货。",), "delivery_date",
    )
    (former,) = contract_records(case.client, auth, "HT-01")
    id_before = case.documents["delivery"].id
    checked(case.client.put(
        document_url(id_before, "contract-link"), headers=auth, json={"record_id": former["id"]}
    ), 200)
    department = read(case.client, case.chair.auth, f"{API}/auth/me")["dept_id"]
    # 源系统仍显示昨日，折算业务时区后是次日签订。
    late_signed = f"{query['business_date']}T23:30:00-05:00"
    late = land_sheet(
        case.client, case.admin, "framework_execution_contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount",
         "contract_quantity", "owner_user_id", "department_id"],
        [("HT-01", "C-01", "framework", late_signed, 900, 500, case.chair.id, department)],
    )
    new_record = next(
        item for item in contract_records(case.client, auth, "HT-01")
        if item["signed_date"] == late_signed
    )
    checked(case.client.put(
        document_url(late_doc.id, "contract-link"), headers=auth,
        json={"record_id": new_record["id"]},
    ), 200)
    repeated = case.client.post(RUNS, headers=case.chair.auth, json=query)
    checked(repeated, 201)
    snapshot = repeated.json()
    assert snapshot["framework_execution"] == initial["framework_execution"]
    assert original in snapshot["batch_ids"] and late not in snapshot["batch_ids"]
    assert {item["document_id"] for item in snapshot["evidence"] if item["kind"] == "document"} == {id_before}
    prompt = loads(loads(case.traffic.prompts[-1])[-1]["content"])["资料"]
    basis = loads(prompt)["合同依据"]
    assert len(basis) == 1 and basis[0]["合同号"] == "HT-01"


@pytest.mark.skipif(
    not os.environ.get("MAKB_S2_UI_FRAMEWORK"),
    reason="需要工单 #21 独占 Chrome 验证脚本",
)
@pytest.mark.slow
def test_chrome_framework_contract_execution_rate(playbook_case: PlaybookCase) -> None:
    assert os.environ.get("MAKB_S2_CHROME_SCRIPT")
    agreed = 0 if os.environ["MAKB_S2_UI_FRAMEWORK"] == "zero" else 200
    prepare_contract_quantity(playbook_case, agreed)
    run_live_workbench(playbook_case)
