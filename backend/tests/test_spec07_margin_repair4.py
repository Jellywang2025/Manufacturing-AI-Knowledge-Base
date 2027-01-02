"""归属不明的票款不得被连接丢弃，成本修订以实际历史版本为准。"""

from datetime import date, timedelta

import pytest

from app.core.policy import background_web_context
from app.modules.margin.service import MarginStopSource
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
from tests.test_spec07_margin_repair3 import (
    CONTRACT,
    INVOICE_FIELDS,
    PAYMENT_FIELDS,
    activate_scoped_invoices,
)
from tests.test_system_contract import assert_status

ROOT = ORDERS.removesuffix("/orders")


@pytest.mark.parametrize("contract", [None, "CONFIRMED-OTHER-CONTRACT"])
def test_identifiable_invoice_with_unverified_contract_blocks_partial_standard_total(
    huaxing: Huaxing, contract: str | None,
) -> None:
    actor = huaxing.sign_in(DIRECTOR)
    day = date.fromisoformat(huaxing.seed["business_date"])
    prior = (day.replace(day=1) - timedelta(days=1)).replace(day=1).isoformat()
    path = f"{ORDERS}/{EXPEDITE}"
    params = {"order_no": EXPEDITE, "basis": "invoice"}
    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("ROUND4-PROVED-PRIOR", CONTRACT, EXPEDITE, prior, "317"),
    ])
    book = huaxing.client.get(path + "/snapshot-basis", headers=actor, params={"period": prior})
    assert_status(book, 200)
    # 华兴同单 HX-INV-AC03-2 开在业务日前 15 天，月初时也归入上期。
    seeded = 300_000 if (day - timedelta(days=15)).isoformat()[:7] == prior[:7] else 0
    assert book.json()["amounts"]["invoice"] == f"{seeded + 317}.00"
    live = huaxing.client.post(QUERY, headers=actor, json=params)
    assert_status(live, 200)
    assert live.json()["valid_count"] == 1

    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("ROUND4-UNVERIFIED-NOW", contract, EXPEDITE, day.isoformat(), "48.29"),
        ("ROUND4-UNVERIFIED-THEN", contract, EXPEDITE, prior, "78.35"),
    ])
    for result in (huaxing.client.post(QUERY, headers=actor, json=params),
                   huaxing.client.get(ORDERS, headers=actor, params=params)):
        assert_status(result, 200)
        [item] = result.json()["items"]
        assert result.json()["valid_count"] == 0
        assert result.json()["margin"] is None
        assert item["status"] == "missing_basis" and item["revenue"] is None
        assert item["proposal_id"] is None
        detail = huaxing.client.get(path + "/evidence", headers=actor, params={
            "basis": "invoice", "fact_version": item["fact_version"],
        })
        assert_status(detail, 200)
        assert "ROUND4-UNVERIFIED" not in detail.text
    book = huaxing.client.get(path + "/snapshot-basis", headers=actor, params={"period": prior})
    assert_status(book, 200)
    assert book.json()["amounts"]["invoice"] is None


def test_conflicting_credit_blocks_all_margin_bases_without_publishing_record(huaxing: Huaxing) -> None:
    clerk = huaxing.sign_in(CLERK)
    path = f"{ORDERS}/{EXPEDITE}"
    good = huaxing.client.get(path, headers=clerk)
    assert_status(good, 200)
    assert good.json()["status"] == "valid"
    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("ROUND4-CONFLICTING-CREDIT", "OTHER-ORDER-CONTRACT", EXPEDITE, huaxing.seed["business_date"], "-99"),
    ])
    detail = huaxing.client.get(path, headers=clerk)
    assert_status(detail, 200)
    assert detail.json()["status"] == "missing_basis" and detail.json()["proposal_id"] is None
    for basis in ("contract", "invoice", "received"):
        result = huaxing.client.post(QUERY, headers=clerk, json={"order_no": EXPEDITE, "basis": basis})
        assert_status(result, 200)
        [item] = result.json()["items"]
        assert item["margin"] is None and item["fact_version"] != good.json()["fact_version"]
        evidence = huaxing.client.get(path + "/evidence", headers=clerk, params={
            "basis": basis, "fact_version": item["fact_version"], "kind": "red",
        })
        assert_status(evidence, 200)
        assert "ROUND4-CONFLICTING-CREDIT" not in evidence.text


def test_unidentified_receipt_propagates_to_each_possible_invoice_owner(huaxing: Huaxing) -> None:
    actor = huaxing.sign_in(DIRECTOR)
    day = huaxing.seed["business_date"]
    params = {"order_no": EXPEDITE, "basis": "received"}
    initial = huaxing.client.post(QUERY, headers=actor, json=params)
    assert_status(initial, 200)
    assert initial.json()["valid_count"] == 1
    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("ROUND4-DUP-INVOICE", CONTRACT, EXPEDITE, day, "320"),
        ("ROUND4-DUP-INVOICE", "HX-HT-CASH-B", "HX-SO-CASH-B", day, "221"),
    ])
    land_sheet(huaxing.client, huaxing.admin, "payments", PAYMENT_FIELDS, [
        ("ROUND4-AMBIGUOUS-RECEIPT", "ROUND4-DUP-INVOICE", None, day, "190"),
    ])
    for number in (EXPEDITE, "HX-SO-CASH-B"):
        result = huaxing.client.post(QUERY, headers=actor, json={**params, "order_no": number})
        assert_status(result, 200)
        [item] = result.json()["items"]
        assert item["revenue"] is None and item["margin"] is None
        assert "ROUND4-AMBIGUOUS-RECEIPT" not in result.text


@pytest.mark.parametrize("invoice_order", [None, "UNLANDED-ORDER"])
def test_claimed_contract_stays_pending_if_invoice_order_is_unverified(
    huaxing: Huaxing, invoice_order: str | None,
) -> None:
    actor = huaxing.sign_in(DIRECTOR)
    day = huaxing.seed["business_date"]
    params = {"order_no": EXPEDITE}
    for basis in ("invoice", "received"):
        initial = huaxing.client.post(QUERY, headers=actor, json={**params, "basis": basis})
        assert_status(initial, 200)
        assert initial.json()["valid_count"] == 1
    land_sheet(huaxing.client, huaxing.admin, "invoices", INVOICE_FIELDS, [
        ("ROUND4-ORDER-NOT-PROVED", CONTRACT, invoice_order, day, "420"),
    ])
    land_sheet(huaxing.client, huaxing.admin, "payments", PAYMENT_FIELDS, [
        ("ROUND4-INVOICE-NOT-PROVED", "ROUND4-ORDER-NOT-PROVED", None, day, "170"),
    ])
    for basis in ("invoice", "received"):
        result = huaxing.client.post(QUERY, headers=actor, json={**params, "basis": basis})
        assert_status(result, 200)
        [item] = result.json()["items"]
        assert result.json()["valid_count"] == 0 and item["revenue"] is None
        assert "ROUND4-ORDER-NOT-PROVED" not in result.text and "ROUND4-INVOICE-NOT-PROVED" not in result.text


def test_signed_invoice_sources_preserve_cross_scope_duplicates_and_retire_stop(huaxing: Huaxing) -> None:
    director, clerk = huaxing.sign_in(DIRECTOR), huaxing.sign_in(CLERK)
    day = huaxing.seed["business_date"]
    director_id = huaxing.account(DIRECTOR)["user_id"]
    with huaxing.sessions() as db:
        clerk_dept = db.get_one(User, huaxing.account(CLERK)["user_id"]).dept_id
        other_dept = db.get_one(User, huaxing.account(CHAIR)["user_id"]).dept_id

    fields = [*INVOICE_FIELDS, "department_id"]
    other_table = "invoices_branch"
    paired = ("ROUND4-OTHER-PAIR", "HX-HT-CASH-B", "HX-SO-CASH-B", day, "29", clerk_dept)
    for table in ("invoices", other_table):
        land_sheet(huaxing.client, huaxing.admin, table, fields, [paired])
    draft = huaxing.client.get(f"{VERSIONS}/{huaxing.seed['mapping_version_id']}", headers=huaxing.admin).json()["draft"]
    draft["bindings"].append({
        "object": "invoices", "kind": "detail", "source": {"table_name": "raw_" + other_table},
        "fields": {name: name for name in fields},
    })
    draft["joins"].append({"from_table": "raw_" + other_table, "from_column": "sales_order_no",
                           "to_table": "raw_sales_orders", "to_column": "sales_order_no"})
    draft["joins"].append({"from_table": "raw_" + other_table, "from_column": "invoice_no",
                           "to_table": "raw_invoices", "to_column": "invoice_no"})
    approved = activate(huaxing.client, huaxing.admin, draft)
    for basis, table, field in (
        ("contract", "raw_sales_orders", "order_amount"),
        ("invoice", "raw_invoices", "invoice_amount"),
        ("invoice", "raw_" + other_table, "invoice_amount"),
    ):
        assert_status(huaxing.client.put(ROOT + "/revenue-sources", headers=director, json={
            "mapping_id": approved["id"], "basis": basis, "table_name": table,
            "amount_field": field, "revision": 0, "reference": "两套发票台账均按净额核对",
        }), 200)
    land_sheet(huaxing.client, huaxing.admin, other_table, fields, [
        ("ROUND4-BRANCH-VALID", CONTRACT, EXPEDITE, day, "17", clerk_dept),
    ])
    policy = huaxing.client.get(ROOT + "/policy", headers=director).json()
    assert_status(huaxing.client.put(ROOT + "/policy", headers=director, json={
        **policy, "basis": "invoice",
    }), 200)
    path = f"{ORDERS}/{EXPEDITE}"
    present = huaxing.client.get(path, headers=clerk)
    assert_status(present, 200)
    assert present.json()["revenue"] == "300017.00"
    save = huaxing.client.put(path + "/costs", headers=clerk, json={
        "fact_version": present.json()["fact_version"], "cost": "240000", "expedite": "48000", "freight": "9135.27",
        "discount": "6000", "red_aligned": True, "evidence": "双来源开票核对",
    })
    assert_status(save, 200)
    stop = MarginStopSource()
    with huaxing.sessions() as db:
        actor = background_web_context(db, huaxing.workspace, director_id)
        assert stop.load(db, actor, EXPEDITE, lock=False) is not None

    land_sheet(huaxing.client, huaxing.admin, other_table, fields, [
        ("HX-INV-AC03-2", None, EXPEDITE, day, "254", other_dept),
    ])
    after = huaxing.client.get(path, headers=clerk)
    assert_status(after, 200)
    assert after.json()["status"] == "missing_basis" and after.json()["revenue"] is None
    assert after.json()["proposal_id"] is None
    evidence = huaxing.client.get(path + "/evidence", headers=clerk, params={
        "basis": "invoice", "fact_version": after.json()["fact_version"],
    })
    assert_status(evidence, 200)
    assert [entry["record_id"] for entry in evidence.json()["items"]] == ["ROUND4-BRANCH-VALID"]
    with huaxing.sessions() as db:
        actor = background_web_context(db, huaxing.workspace, director_id)
        assert stop.load(db, actor, EXPEDITE, lock=False) is None


def test_cost_history_freezes_exact_credit_evidence_and_revision(huaxing: Huaxing) -> None:
    director = huaxing.sign_in(DIRECTOR)
    day = huaxing.seed["business_date"]
    row_path = f"{ORDERS}/{EXPEDITE}"
    clerk_id = huaxing.account(CLERK)["user_id"]
    with huaxing.sessions.begin() as db:
        clerk_dept = db.get_one(User, clerk_id).dept_id
        scope = Role(workspace_id=huaxing.workspace, code="round4-books-scope",
                     name="查核财务行域", data_scope=DataScope.ALL)
        db.add(scope)
        db.flush()
        scope_id = scope.id
        db.add(UserRole(user_id=clerk_id, role_id=scope_id))
    clerk = huaxing.sign_in(CLERK)
    land_sheet(huaxing.client, huaxing.admin, "invoices", [*INVOICE_FIELDS, "original_invoice", "department_id"], [
        ("ROUND4-LINKED-CREDIT", CONTRACT, EXPEDITE, day, "-1000", "HX-INV-AC03-2", clerk_dept),
    ])
    activate_scoped_invoices(huaxing, director)
    approvals = huaxing.client.get(ROOT + "/revenue-sources", headers=director).json()
    confirmation = {
        "mapping_id": approvals["mapping_id"], "basis": "invoice", "table_name": "raw_invoices",
        "revision": 1, "amount_field": "invoice_amount", "red_reference_field": "original_invoice",
        "reference": "ROUND4-PRIVATE-INVOICE-APPROVAL",
    }
    assert_status(huaxing.client.put(ROOT + "/revenue-sources", headers=director, json=confirmation), 200)
    pending = huaxing.client.get(row_path, headers=clerk).json()
    form = {"fact_version": pending["fact_version"], "cost": "240000", "expedite": "48000", "freight": "9135.27",
            "discount": "6000", "red_aligned": True, "region": "华西", "evidence": "ROUND4-PRIVATE-COST-REFERENCE"}
    settled = huaxing.client.put(row_path + "/costs", headers=clerk, json=form)
    assert_status(settled, 200)
    assert settled.json()["status"] == "valid"
    history = huaxing.client.get(ROOT + "/history", headers=director, params={"status": "costs", "q": EXPEDITE})
    assert_status(history, 200)
    event = history.json()["items"][0]
    path = f"{ROOT}/history/{event['id']}"
    receipt = huaxing.client.get(path, headers=director)
    assert_status(receipt, 200)
    before, after = receipt.json()["before"], receipt.json()["after"]
    assert before["fact_version"] == pending["fact_version"]
    assert after["fact_version"] == settled.json()["fact_version"]
    assert after["version"] == before["version"] + 1
    assert after["region"] == "华西" and after["red_aligned"] is True and after["red_witness"]
    assert after["reference"] == form["evidence"]
    [credit] = after["red_evidence"]
    assert credit["record_id"] == "ROUND4-LINKED-CREDIT" and credit["position"]
    assert credit["original"]["record_id"] == "HX-INV-AC03-2" and credit["original"]["batch"]
    assert credit["approval"]["revision"] == 2
    assert credit["approval"]["reference"] == confirmation["reference"]

    confirmation.update(revision=2, reference="ROUND4-PRIVATE-NEW-SIGNOFF")
    assert_status(huaxing.client.put(ROOT + "/revenue-sources", headers=director, json=confirmation), 200)
    latest = huaxing.client.get(row_path, headers=clerk).json()
    revoked = huaxing.client.put(row_path + "/costs", headers=clerk, json={
        **form, "fact_version": latest["fact_version"], "red_aligned": False, "region": "华北",
        "evidence": "ROUND4-PRIVATE-REVOKED",
    })
    assert_status(revoked, 200)
    assert revoked.json()["status"] == "missing_basis"
    history = huaxing.client.get(ROOT + "/history", headers=director, params={"status": "costs", "q": EXPEDITE})
    changed, original = history.json()["items"][:2]
    changed_path = f"{ROOT}/history/{changed['id']}"
    changed_detail = huaxing.client.get(changed_path, headers=director).json()
    assert changed_detail["before"] == after
    assert changed_detail["after"]["submitted_fact_version"] == latest["fact_version"]
    assert changed_detail["after"]["red_aligned"] is False and changed_detail["after"]["red_witness"] is None
    assert changed_detail["after"]["region"] == "华北"
    assert original["id"] == event["id"]
    assert huaxing.client.get(path, headers=director).json() == receipt.json()
    public = huaxing.client.get(changed_path, headers=clerk)
    assert_status(public, 200)
    assert "ROUND4-PRIVATE-" not in public.text
    assert public.json()["before"]["red_evidence"][0]["record_id"] == "ROUND4-LINKED-CREDIT"
    with huaxing.sessions.begin() as db:
        db.delete(db.get_one(UserRole, (clerk_id, scope_id)))
    assert_status(huaxing.client.get(row_path, headers=clerk), 200)
    assert_status(huaxing.client.get(path, headers=clerk), 404)
    assert_status(huaxing.client.get(changed_path, headers=clerk), 404)
    restricted = huaxing.client.get(ROOT + "/history", headers=clerk, params={"status": "costs", "q": EXPEDITE})
    assert_status(restricted, 200)
    assert restricted.json()["total"] == 0
