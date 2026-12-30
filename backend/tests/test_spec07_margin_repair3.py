"""正式流水缺据、历史行域和期间边界的回归。"""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.policy import background_web_context
from app.modules.margin.models import Policy
from app.modules.margin.service import recipient_context
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.system.models import DataScope, Role, User, UserRole
from tests.test_ontology_mapping_contract import VERSIONS, activate, land_sheet
from tests.test_spec07_margin_protected import (  # noqa: F401
    CHAIR,
    CLERK,
    DIRECTOR,
    EXPEDITE,
    ORDERS,
    QUERY,
    Huaxing,
    huaxing_fixture,
)
from tests.test_system_contract import assert_status

ROOT = ORDERS.removesuffix("/orders")
CONTRACT = "HX-HT-CASH-A"
PAYMENT_FIELDS = ["payment_no", "invoice_no", "contract_no", "payment_date", "payment_amount"]
INVOICE_FIELDS = ["invoice_no", "contract_no", "sales_order_no", "invoice_date", "invoice_amount"]


def test_orphan_receipt_makes_partially_supported_denominator_unavailable(huaxing: Huaxing) -> None:
    auth = huaxing.sign_in(DIRECTOR)
    day = huaxing.seed["business_date"]
    params = {"order_no": EXPEDITE, "basis": "received"}
    initial = huaxing.client.post(QUERY, headers=auth, json=params)
    assert_status(initial, 200)
    assert initial.json()["valid_count"] == 1 and initial.json()["items"][0]["revenue"] is not None
    land_sheet(huaxing.client, huaxing.admin, "payments", PAYMENT_FIELDS, [
        ("AUDIT-UNALLOCATED", "NOT-IN-LEDGER", CONTRACT, day, "35.12"),
    ])
    after = huaxing.client.post(QUERY, headers=auth, json=params)
    assert_status(after, 200)
    assert after.json()["valid_count"] == 0
    assert after.json()["items"][0]["revenue"] is None
    assert after.json()["items"][0]["margin"] is None
    assert after.json()["items"][0]["fact_version"] != initial.json()["items"][0]["fact_version"]

    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("NOT-IN-LEDGER", CONTRACT, EXPEDITE, day, "125.00"),
    ])
    recovered = huaxing.client.post(QUERY, headers=auth, json=params)
    assert_status(recovered, 200)
    assert recovered.json()["valid_count"] == 1
    assert Decimal(recovered.json()["items"][0]["revenue"]) == Decimal(initial.json()["items"][0]["revenue"]) + Decimal("35.12")


def test_receipt_with_known_invoice_but_no_contract_cannot_disappear(huaxing: Huaxing) -> None:
    auth = huaxing.sign_in(DIRECTOR)
    day = huaxing.seed["business_date"]
    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("AUDIT-RECEIPT-PARENT", CONTRACT, EXPEDITE, day, "1000"),
    ])
    params = {"order_no": EXPEDITE, "basis": "received"}
    initial = huaxing.client.post(QUERY, headers=auth, json=params)
    assert_status(initial, 200)
    assert initial.json()["valid_count"] == 1
    land_sheet(huaxing.client, huaxing.admin, "payments", PAYMENT_FIELDS, [
        ("AUDIT-NO-CONTRACT", "AUDIT-RECEIPT-PARENT", None, day, "50.00"),
    ])
    result = huaxing.client.post(QUERY, headers=auth, json=params)
    assert_status(result, 200)
    assert result.json()["valid_count"] == 0
    assert result.json()["items"][0]["revenue"] is None


def test_future_and_earliest_period_have_neutral_public_validation(huaxing: Huaxing) -> None:
    auth = huaxing.sign_in(DIRECTOR)
    day = date.fromisoformat(huaxing.seed["business_date"])
    future = (day.replace(day=28) + timedelta(days=4)).replace(day=1).isoformat()
    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS,
               [("AUDIT-FUTURE-INVOICE", CONTRACT, EXPEDITE, future, "55000")])
    for params in ({"period": future, "basis": "invoice"}, {"period": "0001-01-15", "metric": "margin_change"}):
        params["order_no"] = EXPEDITE
        assert_status(huaxing.client.get(ORDERS, headers=auth, params=params), 422)
        assert_status(huaxing.client.post(QUERY, headers=auth, json=params), 422)


def activate_scoped_invoices(huaxing: Huaxing, actor: dict[str, str]) -> None:
    previous = huaxing.client.get(f"{VERSIONS}/{huaxing.seed['mapping_version_id']}", headers=huaxing.admin)
    assert_status(previous, 200)
    draft = previous.json()["draft"]
    invoice = next(binding for binding in draft["bindings"] if binding["object"] == "invoices")
    invoice["fields"]["department_id"] = "department_id"
    mapping = activate(huaxing.client, huaxing.admin, draft)
    for basis, table, field in (
        ("contract", "raw_sales_orders", "order_amount"),
        ("invoice", "raw_invoices", "invoice_amount"),
        ("received", "raw_payments", "payment_amount"),
    ):
        assert_status(huaxing.client.put(ROOT + "/revenue-sources", headers=actor, json={
            "mapping_id": mapping["id"], "basis": basis, "table_name": table, "revision": 0,
            "amount_field": field, "reference": "各表净额签认",
        }), 200)


def test_seal_keeps_invoice_row_domain_across_list_evidence_and_history(huaxing: Huaxing) -> None:
    director = huaxing.sign_in(DIRECTOR)
    clerk = huaxing.sign_in(CLERK)
    number = "AUTH-SEALED-ORDER"
    day = date.fromisoformat(huaxing.seed["business_date"])
    period = (day.replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
    clerk_id = huaxing.account(CLERK)["user_id"]
    with huaxing.sessions() as db:
        clerk_dept = db.get_one(User, clerk_id).dept_id
        hidden_dept = db.get_one(User, huaxing.account(CHAIR)["user_id"]).dept_id
    land_sheet(huaxing.client, huaxing.admin, "sales_orders", [
        "sales_order_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ], [(number, CONTRACT, 1, "720.00", clerk_id, clerk_dept)])
    land_sheet(huaxing.client, huaxing.admin, "invoices", [*INVOICE_FIELDS, "department_id"], [
        ("AUTH-OPEN-LINE", CONTRACT, number, period, "200", clerk_dept),
        ("AUTH-HIDDEN-LINE", CONTRACT, number, period, "450", hidden_dept),
    ])
    activate_scoped_invoices(huaxing, director)
    path = f"{ORDERS}/{number}"
    now = huaxing.client.get(path, headers=director).json()
    live = huaxing.client.post(QUERY, headers=clerk, json={"order_no": number, "basis": "invoice"}).json()
    assert live["items"][0]["revenue"] is None
    amounts = huaxing.client.get(path + "/snapshot-basis", headers=director, params={"period": period})
    assert_status(amounts, 200)
    book = amounts.json()
    sealed = huaxing.client.post(path + "/snapshots", headers=director, json={
        **book["amounts"], "period": period, "book_version": book["book_version"],
        "fact_version": now["fact_version"], "cost": "350", "expedite": "0", "freight": "5", "discount": "0",
        "red_aligned": True, "evidence": "ARCHIVED-PRIVATE-REASON-CANARY",
    })
    assert_status(sealed, 201)
    params = {"order_no": number, "period": period, "basis": "invoice"}
    full = huaxing.client.get(ORDERS, headers=director, params=params).json()
    assert full["items"][0]["revenue"] == "650.00"
    scoped = huaxing.client.get(ORDERS, headers=clerk, params=params)
    assert_status(scoped, 200)
    assert scoped.json()["valid_count"] == 0 and scoped.json()["margin"] is None
    assert "ARCHIVED-PRIVATE-REASON-CANARY" not in scoped.text
    proof = huaxing.client.get(path + "/evidence", headers=clerk, params={
        "period": period, "basis": "invoice", "fact_version": full["items"][0]["fact_version"],
    })
    assert_status(proof, 409)
    history = huaxing.client.get(ROOT + "/history", headers=clerk, params={"status": "snapshot"})
    assert_status(history, 200)
    assert history.json()["total"] == 0

    with huaxing.sessions.begin() as db:
        reader_scope = Role(workspace_id=huaxing.workspace, code="confirmed-books-reader",
                            name="已封存账本读取范围", data_scope=DataScope.ALL)
        db.add(reader_scope)
        db.flush()
        scope_id = reader_scope.id
        db.add(UserRole(user_id=clerk_id, role_id=scope_id))

    viewer = huaxing.sign_in(CLERK)
    shown = huaxing.client.get(ORDERS, headers=viewer, params=params)
    assert_status(shown, 200)
    assert shown.json()["items"][0]["revenue"] == "650.00"
    assert "ARCHIVED-PRIVATE-REASON-CANARY" not in shown.text
    evidence_params = {
        "period": period, "basis": "invoice", "fact_version": shown.json()["items"][0]["fact_version"],
    }
    shown_evidence = huaxing.client.get(path + "/evidence", headers=viewer, params=evidence_params)
    assert_status(shown_evidence, 200)
    assert any(point["record_id"] == "AUTH-HIDDEN-LINE" for point in shown_evidence.json()["items"])
    assert "ARCHIVED-PRIVATE-REASON-CANARY" not in shown_evidence.text
    allowed_history = huaxing.client.get(ROOT + "/history", headers=viewer, params={"status": "snapshot"})
    assert_status(allowed_history, 200)
    [event] = allowed_history.json()["items"]
    details = ROOT + f"/history/{event['id']}"
    assert "ARCHIVED-PRIVATE-REASON-CANARY" not in allowed_history.text
    assert_status(huaxing.client.get(details, headers=viewer), 200)
    with huaxing.sessions.begin() as db:
        db.delete(db.get_one(UserRole, (clerk_id, scope_id)))
    assert_status(huaxing.client.get(details, headers=viewer), 404)
    assert_status(huaxing.client.get(path + "/evidence", headers=viewer, params=evidence_params), 409)


def test_stop_skips_earlier_director_without_the_official_invoice_scope(huaxing: Huaxing) -> None:
    director = huaxing.sign_in(DIRECTOR)
    first = huaxing.account(DIRECTOR)["user_id"]
    with huaxing.sessions() as db:
        hidden = db.get_one(User, huaxing.account(CHAIR)["user_id"]).dept_id
        own = db.get_one(User, huaxing.account(CLERK)["user_id"]).dept_id
    land_sheet(huaxing.client, huaxing.admin, "invoices", [*INVOICE_FIELDS, "department_id"], [
        ("AUTH-STOP-LEDGER", CONTRACT, EXPEDITE, huaxing.seed["business_date"], "1000", hidden),
    ])
    activate_scoped_invoices(huaxing, director)
    with huaxing.sessions.begin() as db:
        db.add(Policy(workspace_id=huaxing.workspace, version=2, basis="invoice", redline="0.1", include_expedite=True))
        role = db.scalar(select(Role).where(Role.workspace_id == huaxing.workspace, Role.code == "finance-director"))
        assert role is not None
        role.data_scope = DataScope.DEPT_ONLY
        db.get_one(User, first).dept_id = own
        db.flush()
        nominee = recipient_context(db, background_web_context(db, huaxing.workspace, first), EXPEDITE)
        assert nominee is not None and nominee.user_id == huaxing.account(CHAIR)["user_id"]


def test_cost_history_cannot_follow_a_reused_order_number_to_another_contract(huaxing: Huaxing) -> None:
    number = EXPEDITE
    clerk = huaxing.sign_in(CLERK)
    path = f"{ORDERS}/{number}"
    original = huaxing.client.get(path, headers=clerk)
    assert_status(original, 200)
    edited = huaxing.client.put(path + "/costs", headers=clerk, json={
        "fact_version": original.json()["fact_version"], "cost": "240000", "expedite": "48000",
        "freight": "9135.27", "discount": "6000", "red_aligned": True, "evidence": "合成成本调整",
    })
    assert_status(edited, 200)
    events = ROOT + "/history"
    listing = huaxing.client.get(events, headers=clerk, params={"status": "costs"})
    assert_status(listing, 200)
    [event] = listing.json()["items"]
    detail = events + f"/{event['id']}"
    assert_status(huaxing.client.get(detail, headers=clerk), 200)

    owner = huaxing.account(CLERK)["user_id"]
    with huaxing.sessions() as db:
        department = db.get_one(User, owner).dept_id
    replacement = land_sheet(huaxing.client, huaxing.admin, "history_new_order", [
        "sales_order_no", "contract_no", "order_quantity", "order_amount", "owner_user_id", "department_id",
    ], [(number, "HX-HT001", 1, "6.00", owner, department)])
    previous = huaxing.client.get(f"{VERSIONS}/{huaxing.seed['mapping_version_id']}", headers=huaxing.admin)
    assert_status(previous, 200)
    draft = previous.json()["draft"]
    sale = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    previous_source = sale["source"]["table_name"]
    sale["source"] = {"table_name": "raw_history_new_order", "batch_id": replacement}
    for join in draft["joins"]:
        for side in ("from_table", "to_table"):
            if join[side] == previous_source:
                join[side] = "raw_history_new_order"
    with huaxing.sessions.begin() as db:
        mapping = db.get_one(MappingVersion, huaxing.seed["mapping_version_id"])
        db.add(MappingVersion(workspace_id=mapping.workspace_id, created_by=mapping.created_by,
                              draft=draft, yaml=mapping.yaml))
    current = huaxing.client.get(path, headers=clerk)
    assert_status(current, 200)
    assert any(point.get("batch") == replacement for point in current.json()["evidence"])
    assert_status(huaxing.client.get(detail, headers=clerk), 404)
    listing = huaxing.client.get(events, headers=clerk, params={"status": "costs"})
    assert_status(listing, 200)
    assert listing.json()["total"] == 0
