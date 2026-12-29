"""AC-03 原单身份、读中撤权、订单检索与存量迁移回归。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Literal, cast

import pytest
from fastapi import FastAPI
from otc_commitments_claims_support import (
    CLAIM_READ,
    COMMITMENT_READ,
    COMMITMENT_WRITE,
    COMMITMENTS,
    FIRST,
    FRAMEWORK,
    RECEIPTS,
    SECOND,
    Actor,
    OtcCase,
    another_workspace,
)
from otc_commitments_claims_support import otc_case as shared_otc_case  # noqa: F401 - 注册公开业务夹具
from sqlalchemy import event

from tests.test_knowledge_audit_migration import assert_current_head, migrate
from tests.test_ontology_mapping_contract import (
    VERSIONS,
    Rows,
    activate,
    land_sheet,
    validate,
    versions,
)
from tests.test_otc_claims_contract import claim_form, finance_actor, import_receipt, receipt_form
from tests.test_otc_commitments_contract import commitment_form
from tests.test_system_contract import API, ROLES, assert_status, role_payload


def active_draft(case: OtcCase) -> dict:
    case_client = case.client
    prior = versions(case_client, case.admin)[0]
    response = case_client.get(f"{VERSIONS}/{prior['id']}", headers=case.admin)
    assert_status(response, 200)
    return response.json()["draft"]


def republish_orders(case: OtcCase, *, bulk: bool = False) -> None:
    case_client = case.client
    draft = active_draft(case)
    rows: Rows = [
        ("AC03-ORDER-A", FRAMEWORK, "CRM-AC03", "P1", 100, case.sales),
        ("AC03-ORDER-B", FRAMEWORK, "CRM-AC03", "P2", 80, case.sales),
    ]
    if bulk:
        rows.extend((f"OTC-PAGE-{index:03d}", FRAMEWORK, "CRM-AC03", "P3", 1, case.sales)
                    for index in range(105))
    batch = land_sheet(
        case_client, case.admin, "sales_orders",
        ["sales_order_no", "contract_no", "opportunity_no", "product_code", "order_quantity", "department_id"], rows,
    )
    for binding in draft["bindings"]:
        if binding["object"] == "sales_orders":
            binding["source"].update(batch_id=batch, sheet_name="sales_orders")
    validated = validate(case_client, case.admin, draft)
    assert validated["valid"], validated["issues"]
    activate(case_client, case.admin, draft)


def test_replacing_same_number_order_does_not_reauthorize_original_commitment(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, _ = otc_case
    sales = case.actor("original-order-reader", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE], scope="DEPT_ONLY")
    planner = case.actor("all-order-planner", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE])
    form = {
        **commitment_form(case), "sales_order_no": "AC03-ORDER-B",
        "segments": [{"segment_no": "B-01", "planned_quantity": 80}],
    }
    created = case.client.post(COMMITMENTS, headers=planner.auth, json=form)
    assert_status(created, 201)
    path = f"{COMMITMENTS}/{created.json()['id']}"
    change = {
        "reason": "customer_requested", "new_customer_promised_receipt_date": case.day(8),
        "evidence_reference": "原订单书面函",
    }
    assert_status(case.client.post(f"{path}/reschedules", headers=planner.auth, json=change), 201)
    assert_status(case.client.get(path, headers=sales.auth), 404)
    republish_orders(case)
    assert_status(case.client.get(path, headers=sales.auth), 404)
    assert_status(case.client.get(path, headers=planner.auth), 404)
    assert_status(case.client.post(f"{path}/reschedules", headers=sales.auth, json=change), 404)
    response = case.client.get(COMMITMENTS, headers=sales.auth)
    assert_status(response, 200)
    assert response.headers["X-Total-Count"] == "0"
    history = case.client.get(f"{API}/workspaces/{case.workspace}/history", headers=sales.auth, params={
        "category": "business", "kind": "otc_commitment_reschedule",
    })
    assert_status(history, 200)
    assert history.json()["items"] == []
    adopted = case.client.post(COMMITMENTS, headers=sales.auth, json=form)
    assert_status(adopted, 201)
    assert adopted.json()["id"] != created.json()["id"]
    assert_status(case.client.post(COMMITMENTS, headers=sales.auth, json=form), 409)
    assert_status(case.client.get(path, headers=sales.auth), 404)


@pytest.mark.parametrize("storage", ["sqlite", pytest.param("postgresql", marks=pytest.mark.slow)])
def test_alternate_sales_order_field_cannot_substitute_a_row_in_the_same_batch(
    otc_case: tuple[OtcCase, Actor], storage: str,
) -> None:
    case, _ = otc_case
    client = case.client
    assert cast(FastAPI, client.app).state.database_engine.dialect.name == storage
    planner = case.actor("same-batch-planner", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE])
    sales = case.actor("same-batch-sales", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE], scope="DEPT_ONLY")
    draft = active_draft(case)
    columns = [
        "source_doc", "sales_order_no", "alternate_order_no", "contract_no", "opportunity_no",
        "product_code", "order_quantity", "department_id",
    ]
    batch = land_sheet(client, case.admin, "sales_orders", columns, [
        ("DOC-ONE", "AC03-ORDER-A", "AC03-ORDER-A", FRAMEWORK, "CRM-AC03", "P1", 100, case.sales),
        ("DOC-TWO", "AC03-ORDER-B", "AC03-OTHER-B", FRAMEWORK, "CRM-AC03", "P2", 80, case.other_department),
        ("DOC-TWO", "AC03-OTHER-B", "AC03-ORDER-B", FRAMEWORK, "CRM-AC03", "P2", 80, case.sales),
    ])
    order_binding = next(binding for binding in draft["bindings"] if binding["object"] == "sales_orders")
    order_binding["source"].update(batch_id=batch, sheet_name="sales_orders")
    result = validate(client, case.admin, draft)
    assert result["valid"], result["issues"]
    activate(client, case.admin, draft)
    form = {
        **commitment_form(case), "sales_order_no": "AC03-ORDER-B",
        "segments": [{"segment_no": "B-01", "planned_quantity": 80}],
    }
    created = client.post(COMMITMENTS, headers=planner.auth, json=form)
    assert_status(created, 201)
    path = f"{COMMITMENTS}/{created.json()['id']}"
    first = client.get(path, headers=planner.auth)
    assert_status(first, 200)
    assert first.json()["order_source"] == {"batch_id": batch, "raw_doc_no": "DOC-TWO"}
    assert_status(client.get(path, headers=sales.auth), 404)

    order_binding["fields"]["sales_order_no"] = "alternate_order_no"
    for join in draft["joins"]:
        if join["to_table"] == "raw_sales_orders" and join["to_column"] == "sales_order_no":
            join["to_column"] = "alternate_order_no"
    result = validate(client, case.admin, draft)
    assert result["valid"], result["issues"]
    activate(client, case.admin, draft)
    assert_status(client.get(path, headers=sales.auth), 404)
    assert_status(client.get(path, headers=planner.auth), 404)
    response = client.get(COMMITMENTS, headers=sales.auth)
    assert_status(response, 200)
    assert response.json() == []
    replacement = client.post(COMMITMENTS, headers=sales.auth, json=form)
    assert_status(replacement, 201)
    assert replacement.json()["id"] != created.json()["id"]


def test_order_picker_reaches_authorized_orders_past_first_hundred(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, _ = otc_case
    sales = case.actor("order-picker", case.sales, [COMMITMENT_READ], scope="DEPT_ONLY")
    republish_orders(case, bulk=True)
    path = f"{API}/otc/delivery-contracts/{case.contracts[FRAMEWORK]}/orders"
    response = case.client.get(path, headers=sales.auth, params={"q": "OTC-PAGE-104", "limit": 20})
    assert_status(response, 200)
    assert [row["number"] for row in response.json()] == ["OTC-PAGE-104"]
    assert response.headers["X-Total-Count"] == "1"
    page = case.client.get(path, headers=sales.auth, params={"limit": 20, "offset": 100})
    assert_status(page, 200)
    assert page.headers["X-Total-Count"] == "107"
    assert [item["number"] for item in page.json()] == [f"OTC-PAGE-{i:03d}" for i in range(98, 105)]


@pytest.mark.parametrize("storage", ["sqlite", pytest.param("postgresql", marks=pytest.mark.slow)])
def test_migration_refuses_to_erase_even_a_disabled_receipt(
    otc_case: tuple[OtcCase, Actor], storage: str,
) -> None:
    case, _ = otc_case
    finance = finance_actor(case, "downgrade-guard-finance")
    form = receipt_form(case)
    receipt = import_receipt(case, finance, form)
    assert_status(case.client.post(receipt + "/disable", headers=finance.auth), 204)
    engine = cast(FastAPI, case.client.app).state.database_engine
    assert engine.dialect.name == storage
    # 正式业务入口现已同步写入发件箱，0030 会先拦截。0028 独立降级保护见 test_06b_release_migration。
    with pytest.raises(RuntimeError, match="检测到 Harness 业务数据，拒绝降级"), engine.begin() as db:
        migrate(db, "0027_ontology_metrics_and_objects", downgrade=True)
    with engine.connect() as db:
        assert_current_head(db)
    assert_status(case.client.post(RECEIPTS, headers=finance.auth, json=form), 409)


@pytest.mark.parametrize("storage", ["sqlite", pytest.param("postgresql", marks=pytest.mark.slow)])
def test_claim_readback_binds_both_ids_and_hides_all_amounts_when_any_contract_is_out_of_scope(
    otc_case: tuple[OtcCase, Actor], storage: str,
) -> None:
    case, no_claim_access = otc_case
    client = case.client
    assert cast(FastAPI, client.app).state.database_engine.dialect.name == storage
    finance = finance_actor(case, "readback-finance")
    scoped = case.actor("readback-one-contract", case.finance, [CLAIM_READ], scope="DEPT_ONLY")
    outside = case.actor("readback-other-dept", case.other_department, [CLAIM_READ], scope="DEPT_ONLY")
    form = receipt_form(case)
    first = import_receipt(case, finance, form)
    second = import_receipt(case, finance, {**form, "bank_transaction_no": "AC03-BANK-READBACK-2"})
    assert_status(client.get(first, headers=scoped.auth), 200)
    evidence = "财务原始书面委托"
    posted = client.post(f"{first}/claims", headers=finance.auth, json=claim_form(case, evidence))
    assert_status(posted, 201)
    receipt_id, claim_id = posted.json()["receipt_id"], posted.json()["id"]
    url = f"{first}/claims/{claim_id}"
    assert_status(client.get(f"{second}/claims/{claim_id}", headers=finance.auth), 404)
    other = client.post(
        f"{second}/claims", headers=finance.auth, json=claim_form(case, evidence, second="150000.00"),
    )
    assert_status(other, 201)
    assert_status(client.get(f"{second}/claims/{claim_id}", headers=finance.auth), 404)
    assert_status(client.get(f"{first}/claims/{other.json()['id']}", headers=finance.auth), 404)

    reader = case.actor("readback-viewer", case.finance, [CLAIM_READ])
    response = client.get(url, headers=reader.auth)
    assert_status(response, 200)
    result = response.json()
    assert result["receipt"]["id"] == result["claim"]["receipt_id"] == receipt_id
    assert result["receipt"]["status"] == "claimed"
    assert result["receipt"]["received_amount"] == result["receipt"]["claimed_amount"] == "500000.00"
    assert result["receipt"]["unallocated_amount"] == "0.00"
    assert result["claim"]["id"] == claim_id
    assert result["claim"]["evidence_reference"] == evidence
    assert [(line["contract_id"], line["amount"]) for line in result["claim"]["allocations"]] == [
        (case.contracts[FIRST], "300000.00"), (case.contracts[SECOND], "200000.00"),
    ]
    assert result["receipt"] == client.get(first, headers=reader.auth).json()
    assert [result["claim"]] == client.get(f"{first}/claims", headers=reader.auth).json()
    balance = client.get(f"{second}/claims/{other.json()['id']}", headers=reader.auth)
    assert_status(balance, 200)
    assert balance.json()["receipt"]["claimed_amount"] == "450000.00"
    assert balance.json()["receipt"]["unallocated_amount"] == "50000.00"
    assert_status(client.get(url, headers=no_claim_access.auth), 403)
    for auth in (scoped.auth, outside.auth, another_workspace(case, reader)):
        hidden = client.get(url, headers=auth)
        assert_status(hidden, 404)
        assert set(hidden.json()) == {"detail"}


@pytest.mark.slow
@pytest.mark.parametrize(("resource", "withdrawal"), [
    pytest.param("claim", "logout", id="claim"),
    pytest.param("commitment", "logout", id="commitment"),
    pytest.param("claim-readback", "logout", id="claim-readback-logout"),
    pytest.param("claim-readback", "permission", id="claim-readback-permission"),
])
def test_postgres_read_does_not_return_sensitive_children_after_withdrawal(
    otc_case: tuple[OtcCase, Actor],
    resource: Literal["claim", "claim-readback", "commitment"], withdrawal: Literal["logout", "permission"],
) -> None:
    case, _ = otc_case
    client = case.client
    if resource in {"claim", "claim-readback"}:
        user = finance_actor(case, "withdraw-read-finance")
        url = import_receipt(case, user, receipt_form(case)) + "/claims"
        posted = client.post(url, headers=user.auth, json=claim_form(case, "财务原始书面委托"))
        assert_status(posted, 201)
        if resource == "claim-readback":
            url = f"{url}/{posted.json()['id']}"
        parent_read = "FROM otc_bank_receipt LEFT OUTER JOIN otc_bank_claim"
    else:
        user = case.actor("withdraw-read-sales", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE])
        created = client.post(COMMITMENTS, headers=user.auth, json=commitment_form(case))
        assert_status(created, 201)
        url = f"{COMMITMENTS}/{created.json()['id']}"
        parent_read = "SELECT otc_commitment.id, otc_commitment.workspace_id"

    reached, release = Event(), Event()
    engine = cast(FastAPI, client.app).state.database_engine
    assert engine.dialect.name == "postgresql"

    def pause_parent(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        if parent_read in statement and not reached.is_set():
            reached.set()
            assert release.wait(15)

    event.listen(engine, "after_cursor_execute", pause_parent)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(client.get, url, headers=user.auth)
            try:
                assert reached.wait(8), "未到达读取已授权父记录的边界"
                if withdrawal == "permission":
                    result = client.put(f"{ROLES}/{user.role_id}", headers=case.admin, json={
                        **role_payload("ALL", permissions=[COMMITMENT_READ]), "code": user.username,
                    })
                    assert_status(result, 200)
                else:
                    assert_status(client.post(f"{API}/auth/logout", headers=user.auth), 204)
                assert_status(client.get(f"{API}/auth/me", headers=user.auth), 401)
            finally:
                release.set()
            response = pending.result(timeout=8)
            assert_status(response, 401, 403, 404)
            assert set(response.json()) == {"detail"}
    finally:
        event.remove(engine, "after_cursor_execute", pause_parent)
