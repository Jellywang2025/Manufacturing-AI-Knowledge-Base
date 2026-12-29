from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_system_contract import API, assert_status, headers, login

from tests.sqlite_case_template import PreparedAdminClient


@pytest.mark.slow
def test_huaxing_sales_and_finance_work_from_their_own_originals(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        created = client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(token),
            json={"code": "hx-commitments"},
        )
        assert created.status_code == 201, created.json().get("detail", "华兴沙箱未成功创建")
        workspace = created.json()["workspace"]["id"]
        today = date.fromisoformat(created.json()["business_date"])
        accounts = {row["role"]: row for row in created.json()["accounts"]}

        def sign_in(role: str) -> dict[str, str]:
            account = accounts[role]
            session = login(client, account["username"], account["initial_password"])
            return headers(session["access_token"], workspace)

        sales = sign_in("销售专员")
        finance = sign_in("财务专员")
        deliveries = f"{API}/otc/commitments"
        receipts = f"{API}/otc/bank-receipts"
        assert_status(client.get(receipts, headers=sales), 403)
        assert_status(client.get(deliveries, headers=finance), 403)
        response = client.get(deliveries, headers=sales, params={"q": "HX-SO-DELIVERY"})
        assert_status(response, 200)
        (delivery,) = response.json()
        url = f"{deliveries}/{delivery['id']}"
        meeting = client.post(f"{url}/reschedules", headers=sales, json={
            "reason": "customer_requested",
            "new_customer_promised_receipt_date": (today + timedelta(days=12)).isoformat(),
            "evidence_reference": "华兴采购书面改期函一号",
        })
        assert_status(meeting, 201)
        assert_status(client.put(f"{url}/segments/01", headers=sales, json={
            "shipped_quantity": 35, "signed_quantity": 25, "evidence_reference": "华兴签收回单一号",
        }), 200)
        record = client.get(url, headers=sales).json()
        assert record["contract_no"] == "HX-HT-DELIVERY"
        assert record["source"]["batch_id"] == created.json()["batches"]["hx_contracts"]
        assert record["order_source"]["batch_id"] == created.json()["batches"]["hx_sales_orders"]
        assert record["is_breached"] is False
        assert record["reschedules"][0]["id"] == meeting.json()["id"]
        assert record["segments"][0]["pending_quantity"] == 25
        assert record["segments"][0]["signed_quantity"] == 25
        panorama = f"{API}/workspaces/{workspace}/history"
        response = client.get(panorama, headers=sales, params={
            "category": "business", "kind": "otc_commitment_reschedule", "status": "negotiated",
        })
        assert_status(response, 200)
        (history,) = response.json()["items"]
        assert history["id"] == meeting.json()["id"]
        reread = client.get(history["detail_url"], headers=sales)
        assert_status(reread, 200)
        assert reread.json()["reschedules"][0]["evidence_reference"] == "华兴采购书面改期函一号"
        assert_status(client.get(history["detail_url"], headers=finance), 403)

        response = client.get(receipts, headers=finance, params={"bank_transaction_no": "HX-BANK-500000"})
        assert_status(response, 200)
        (receipt,) = response.json()
        assert receipt["status"] == "unclaimed"
        response = client.get(f"{API}/otc/claim-contracts", headers=finance, params={"q": "HX-HT-CASH"})
        assert_status(response, 200)
        contracts = {item["contract_no"]: item["contract_id"] for item in response.json()}
        assert set(contracts) == {"HX-HT-CASH-A", "HX-HT-CASH-B"}
        allocations = [
            {"contract_id": contracts["HX-HT-CASH-A"], "amount": "300000.00"},
            {"contract_id": contracts["HX-HT-CASH-B"], "amount": "200000.00"},
        ]
        path = f"{receipts}/{receipt['id']}/claims"
        confirmed = client.post(path, headers=finance, json={
            "evidence_reference": "华兴集团书面代付委托一号", "allocations": allocations,
        })
        assert_status(confirmed, 201)
        reread = client.get(path, headers=finance)
        assert_status(reread, 200)
        (group,) = reread.json()
        assert group["id"] == confirmed.json()["id"]
        assert {line["contract_no"]: line["amount"] for line in group["allocations"]} == {
            "HX-HT-CASH-A": "300000.00", "HX-HT-CASH-B": "200000.00",
        }
        response = client.get(panorama, headers=finance, params={
            "category": "business", "kind": "otc_bank_claim", "status": "claimed",
        })
        assert_status(response, 200)
        (history,) = response.json()["items"]
        assert history["id"] == confirmed.json()["id"]
        reread = client.get(history["detail_url"], headers=finance)
        assert_status(reread, 200)
        assert reread.json()[0]["allocations"] == group["allocations"]
        assert_status(client.get(history["detail_url"], headers=sales), 403)
        response = client.get(f"{API}/analysis/overview", headers=headers(token, workspace))
        assert_status(response, 200)
        assert {row["sales_order_no"]: row["labels"] for row in response.json()["orders"]} == {
            "SO-001": ["已确认延期", "发收有差异"], "SO-002": ["缺签收凭据"],
            "HX-SO-DELIVERY": ["临期未发齐"],
            "HX-SO-CASH-A": [], "HX-SO-CASH-B": [],
        }
        kpis = response.json()["kpis"]
        assert Decimal(kpis["confirmed_overdue_amount"]) == Decimal("180000.01")
        assert Decimal(kpis["insufficient_evidence_amount"]) == 1_200_000

        forms = f"{API}/ontology/forms"
        assert_status(client.get(forms, headers=sales), 403)
        response = client.get(forms, headers=finance)
        assert_status(response, 200)
        (form,) = response.json()
        assert form["code"] == "invoice_check"
        entry = client.post(f"{forms}/{form['id']}/entries", headers=finance, json={
            "object_version": form["version"],
            "values": {
                "invoice_number": "HX-INV-AC03-2", "verified_amount": "300000.00",
                "checked_on": today.isoformat(), "result": "一致",
            },
        })
        assert_status(entry, 201)
        listing = client.get(panorama, headers=finance, params={"kind": "form_entry"})
        assert_status(listing, 200)
        (item,) = listing.json()["items"]
        assert item["id"] == entry.json()["id"]
        assert_status(client.get(item["detail_url"], headers=sales), 403)
        assert client.get(item["detail_url"], headers=finance).json()["values"]["invoice_number"] == "HX-INV-AC03-2"

        for action, label in (
            ("ontology.form.submit", "提交业务对象补录"),
            ("otc.commitment.reschedule", "登记客户协商改期"),
            ("otc.bank_claim.created", "确认代付拆单认领"),
        ):
            audit = client.get(f"{API}/system/audit-logs", headers=headers(token, workspace), params={"action": action})
            assert_status(audit, 200)
            (event,) = audit.json()
            assert event["action_label"] == label
            assert "HX-INV-AC03-2" not in audit.text and "300000.00" not in audit.text
