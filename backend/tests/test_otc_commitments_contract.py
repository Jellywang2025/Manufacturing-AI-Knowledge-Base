"""#52 / AC-03：四日隔离、协商改期、分批进度与主体责任。"""

from otc_commitments_claims_support import (
    AFFILIATE,
    COMMITMENT_READ,
    COMMITMENT_WRITE,
    COMMITMENTS,
    CUSTOMER,
    FRAMEWORK,
    Actor,
    OtcCase,
)
from otc_commitments_claims_support import (
    otc_case as shared_otc_case,  # noqa: F401 - 注册同一公开业务夹具
)

from tests.test_system_contract import API, JsonObject, assert_status


def commitment_form(case: OtcCase) -> JsonObject:
    return {
        "contract_id": case.contracts[FRAMEWORK],
        "sales_order_no": "AC03-ORDER-A",
        "supplier_confirmed_date": case.day(-14),
        "factory_expected_completion_date": case.day(-9),
        "logistics_in_transit_date": case.day(-5),
        "customer_promised_receipt_date": case.day(-1),
        "contact": {
            "name": "旧经办人", "effective_from": case.day(-40), "effective_to": case.day(-2),
        },
        "payer": {"name": AFFILIATE, "relationship": "affiliated_company"},
        "segments": [
            {"segment_no": "A-01", "planned_quantity": 60},
            {"segment_no": "A-02", "planned_quantity": 40},
        ],
    }


def test_ac03_framework_commitment_keeps_four_dates_and_written_customer_reschedule(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(COMMITMENTS, ledger, COMMITMENT_READ, COMMITMENT_WRITE)
    client = case.client
    sales = case.actor(
        "s3-sales", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE], scope="DEPT_ONLY",
    )
    reader = case.actor("s3-delivery-reader", case.sales, [COMMITMENT_READ], scope="DEPT_ONLY")
    payload = commitment_form(case)

    assert_status(client.post(COMMITMENTS, json=payload), 401)
    assert_status(client.post(COMMITMENTS, headers=reader.auth, json=payload), 403)
    created = client.post(COMMITMENTS, headers=sales.auth, json=payload)
    assert_status(created, 201)
    commitment = created.json()["id"]
    url = f"{COMMITMENTS}/{commitment}"

    initial = client.get(url, headers=reader.auth)
    assert_status(initial, 200)
    dates = (
        "supplier_confirmed_date", "factory_expected_completion_date",
        "logistics_in_transit_date", "customer_promised_receipt_date",
    )
    assert tuple(initial.json()[key] for key in dates) == (
        case.day(-14), case.day(-9), case.day(-5), case.day(-1),
    )
    assert initial.json()["contract_id"] == case.contracts[FRAMEWORK]
    assert initial.json()["sales_order_no"] == "AC03-ORDER-A"
    assert initial.json()["signing_customer_name"] == CUSTOMER
    assert initial.json()["payer"]["name"] == AFFILIATE
    assert initial.json()["payer"]["relationship"] == "affiliated_company"
    assert {row["name"] for row in initial.json()["contacts"]} == {"旧经办人"}
    assert initial.json()["reschedules"] == []

    change = {
        "reason": "customer_requested",
        "new_customer_promised_receipt_date": case.day(6),
        "evidence_reference": "客户采购邮件 AC03-书面-01",
    }
    assert_status(client.post(
        f"{url}/reschedules", headers=sales.auth, json={**change, "evidence_reference": ""},
    ), 422)
    unchanged = client.get(url, headers=reader.auth)
    assert_status(unchanged, 200)
    assert unchanged.json()["customer_promised_receipt_date"] == case.day(-1)
    assert unchanged.json()["reschedules"] == []

    shifted = client.post(f"{url}/reschedules", headers=sales.auth, json=change)
    assert_status(shifted, 201)
    assert_status(client.post(f"{url}/contacts", headers=sales.auth, json={
        "name": "现任经办人", "effective_from": case.day(-1), "effective_to": None,
    }), 201)
    assert_status(client.put(f"{url}/segments/A-01", headers=sales.auth, json={
        "shipped_quantity": 35, "signed_quantity": 25,
    }), 200)

    reread = client.get(url, headers=reader.auth)
    assert_status(reread, 200)
    detail = reread.json()
    assert tuple(detail[key] for key in dates) == (
        case.day(-14), case.day(-9), case.day(-5), case.day(6),
    )
    (revision,) = detail["reschedules"]
    assert revision["id"] == shifted.json()["id"]
    assert revision["old_customer_promised_receipt_date"] == case.day(-1)
    assert revision["new_customer_promised_receipt_date"] == case.day(6)
    assert revision["evidence_reference"] == change["evidence_reference"]
    assert revision["status"] == "negotiated"
    assert detail["is_breached"] is False
    assert detail["signing_customer_name"] == CUSTOMER
    assert detail["payer"]["name"] == AFFILIATE
    assert {
        contact["name"]: (contact["effective_from"], contact["effective_to"])
        for contact in detail["contacts"]
    } == {
        "旧经办人": (case.day(-40), case.day(-2)),
        "现任经办人": (case.day(-1), None),
    }
    assert {
        row["segment_no"]: tuple(row[key] for key in (
            "planned_quantity", "shipped_quantity", "pending_quantity", "signed_quantity",
        ))
        for row in detail["segments"]
    } == {"A-01": (60, 35, 25, 25), "A-02": (40, 0, 40, 0)}

    history = client.get(f"{API}/workspaces/{case.workspace}/history", headers=reader.auth, params={
        "category": "business", "kind": "otc_commitment_reschedule", "status": "negotiated",
        "actor_id": sales.id, "limit": 1, "offset": 0,
    })
    assert_status(history, 200)
    assert history.json()["total"] == 1
    (entry,) = history.json()["items"]
    assert entry["id"] == revision["id"]
    assert entry["actor_id"] == sales.id
    assert entry["parent_id"] == commitment
    assert entry["detail_url"] == url


def test_ac03_commitment_scope_checks_linked_order_and_filters_list_and_history(
    otc_case: tuple[OtcCase, Actor],
) -> None:
    case, ledger = otc_case
    case.require_public_entry(COMMITMENTS, ledger, COMMITMENT_READ, COMMITMENT_WRITE)
    client = case.client
    sales = case.actor(
        "s3-sales", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE], scope="DEPT_ONLY",
    )
    supervisor = case.actor("s3-planner", case.sales, [COMMITMENT_READ, COMMITMENT_WRITE])

    payload = commitment_form(case)
    own = client.post(COMMITMENTS, headers=sales.auth, json=payload)
    assert_status(own, 201)
    foreign = {
        **payload, "sales_order_no": "AC03-ORDER-B",
        "segments": [{"segment_no": "B-01", "planned_quantity": 80}],
    }
    assert_status(client.post(COMMITMENTS, headers=sales.auth, json=foreign), 404)
    allowed = client.post(COMMITMENTS, headers=supervisor.auth, json=foreign)
    assert_status(allowed, 201)
    foreign_url = f"{COMMITMENTS}/{allowed.json()['id']}"
    assert_status(client.get(foreign_url, headers=sales.auth), 404)
    change = {
        "reason": "customer_requested", "new_customer_promised_receipt_date": case.day(7),
        "evidence_reference": "客户采购邮件 AC03-书面-02",
    }
    assert_status(client.post(f"{foreign_url}/reschedules", headers=sales.auth, json=change), 404)
    approved = client.post(f"{foreign_url}/reschedules", headers=supervisor.auth, json=change)
    assert_status(approved, 201)

    params = {"contract_id": case.contracts[FRAMEWORK], "limit": 1, "offset": 0}
    all_rows = client.get(COMMITMENTS, headers=supervisor.auth, params=params)
    assert_status(all_rows, 200)
    assert all_rows.headers["X-Total-Count"] == "2"
    visible = client.get(COMMITMENTS, headers=sales.auth, params=params)
    assert_status(visible, 200)
    assert visible.headers["X-Total-Count"] == "1"
    assert [row["id"] for row in visible.json()] == [own.json()["id"]]
    history_url = f"{API}/workspaces/{case.workspace}/history"
    filters = {"category": "business", "kind": "otc_commitment_reschedule"}
    all_history = client.get(history_url, headers=supervisor.auth, params=filters)
    assert_status(all_history, 200)
    assert [entry["id"] for entry in all_history.json()["items"]] == [approved.json()["id"]]
    scoped_history = client.get(history_url, headers=sales.auth, params=filters)
    assert_status(scoped_history, 200)
    assert scoped_history.json()["total"] == 0
    assert scoped_history.json()["items"] == []
