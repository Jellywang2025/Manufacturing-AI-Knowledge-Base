"""正式流水缺据、历史行域和期间边界的回归。"""

from datetime import date, timedelta

from sqlalchemy import select

from app.core.policy import background_web_context
from app.modules.margin.models import Policy
from app.modules.margin.service import recipient_context
from app.modules.system.models import DataScope, Role, User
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
