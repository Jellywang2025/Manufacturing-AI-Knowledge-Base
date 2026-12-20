from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from knowledge_qa_support import ask, recognized, upload_original
from test_system_contract import (
    API,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
)

from app.modules.analytics.overview_service import business_date
from app.modules.ingestion.cde_catalog import XLSX_MIME
from app.modules.sandbox import otc
from tests.fixtures.otc.generate import generate
from tests.sqlite_case_template import PreparedAdminClient
from tests.test_ontology_mapping_contract import activate


@pytest.mark.slow
def test_otc_sandbox_provisions_real_workspace_and_rejects_replacement(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        path = f"{API}/workspaces/sandbox/otc"
        form = {"code": "demo-ac05"}
        created = client.post(path, headers=headers(token), json=form)
        assert_status(created, 201)
        case = created.json()
        assert case["workspace"]["name"] == "华兴精密机械有限公司"
        assert len(case["accounts"]) == 7
        assert len({row["user_id"] for row in case["accounts"]}) == 7
        assert_status(client.post(path, headers=headers(token), json=form), 409)
        workspace = case["workspace"]["id"]
        overview = client.get(f"{API}/analysis/overview", headers=headers(token, workspace))
        assert_status(overview, 200)
        details = overview.json()
        assert details["kpis"]["unallocated_production_quantity"] == "10"
        assert {order["sales_order_no"] for order in details["orders"]} >= {"SO-001", "SO-002"}


        accounts = {row["role"]: row for row in case["accounts"]}

        def sign_in(role: str) -> dict[str, str]:
            account = accounts[role]
            logged_in = login(client, account["username"], account["initial_password"])
            return headers(logged_in["access_token"], workspace)

        chair = sign_in("老板")
        finance = sign_in("财务专员")
        sales = sign_in("销售专员")
        commerce = sign_in("商务专员")
        assert_status(client.post(path, headers=sales, json={"code": "forbidden-case"}), 403)
        assert_status(client.get(
            f"{API}/workspaces/{workspace + 1}/history", headers=sales,
        ), 403)
        scoped = client.get(f"{API}/analysis/overview", headers=sales).json()
        assert scoped["work_orders"] == []
        assert Decimal(scoped["kpis"]["unallocated_production_quantity"]) == 0
        assert {row["sales_order_no"]: row["labels"] for row in details["orders"]} == {
            "SO-001": ["已确认延期", "发收有差异"], "SO-002": ["缺签收凭据"],
        }
        assert Decimal(details["kpis"]["insufficient_evidence_amount"]) == 1_200_000
        assert Decimal(details["kpis"]["confirmed_overdue_amount"]) == Decimal("180000.01")

        private = f"{API}/knowledge/documents/{case['document_ids']['price']}"
        assert_status(client.get(private, headers=commerce), 200)
        assert_status(client.get(f"{private}/preview", headers=commerce), 403, 404)
        assert_status(client.get(f"{private}/preview", headers=sales), 403, 404)
        recognized(client, chair, case["document_ids"]["terms"])
        question = ask(client, chair, case["knowledge_space_id"], "HX-HT001 客户签收对账核对多少件？")
        assert question["citations"]
        assert all(row["document_id"] == case["document_ids"]["terms"] for row in question["citations"])
        refusal = ask(client, sales, case["knowledge_space_id"], "HX-HT002 保密结算底价是多少？")
        assert refusal["citations"] == []

        contract = next(row for row in details["receivables"] if row["contract_no"] == "HX-HT001")
        day = date.fromisoformat(case["business_date"])
        supplement = f"{API}/analysis/overview/receivables/{contract['id']}/supplement"
        assert_status(client.put(supplement, headers=finance, json={
            "due_date": (day - timedelta(days=15)).isoformat(),
            "explanation": "核对客户实际触发日，确认按验收后30天付款。",
            "payment_node": "验收后30天",
        }), 204)
        after = client.get(f"{API}/analysis/overview", headers=chair).json()["kpis"]
        assert Decimal(after["confirmed_overdue_amount"]) == Decimal("1380000.01")
        assert Decimal(after["insufficient_evidence_amount"]) == 0
        history = client.get(f"{supplement}/history", headers=chair)
        assert_status(history, 200)
        assert history.json()[0]["version"] == 1
        panorama = f"{API}/workspaces/{workspace}/history"
        result = client.get(panorama, headers=chair, params={
            "category": "supplements", "kind": "settlement_revision",
        })
        assert_status(result, 200)
        assert result.json()["total"] == 1
        revision = result.json()["items"][0]
        assert_status(client.get(revision["detail_url"], headers=chair), 200)
        assert_status(client.get(revision["detail_url"], headers=sales), 404)
        sales_page = client.get(panorama, headers=sales, params={
            "category": "supplements", "kind": "settlement_revision",
        })
        assert_status(sales_page, 200)
        assert sales_page.json()["total"] == 0

        readiness = f"{API}/services/mcp/readiness"
        fde = headers(token, workspace)
        yellow = client.get(readiness, headers=fde)
        assert_status(yellow, 200)
        assert yellow.json()["status"] == "yellow"
        drafts = client.get(panorama, headers=fde, params={"category": "governance_drafts"})
        assert_status(drafts, 200)
        assert {row["status"] for row in drafts.json()["items"]} == {"PENDING", "CONFIRMED", "REJECTED"}

        repair_signoff(client, sales, fde, day)
        activate_ruling(client, chair, case["ruling_card_id"], day)
        assert_case_export(client, chair, day)


def repair_signoff(
    client: TestClient, sales: dict[str, str], fde: dict[str, str], day: date,
) -> None:
    gaps = f"{API}/ingestion/data-gaps"
    before = client.get(f"{API}/ingestion/quality/checks/latest", headers=fde)
    gap = client.post(gaps, headers=sales, json={
        "gap_type": "missing_receipt_date", "title": "SO-002 缺签收日期",
        "affected_scope": "HX-SH002", "owner_name": "销售专员",
        "degradation_strategy": "凭据不足暂不确认延期",
    })
    assert_status(gap, 201)
    data = f"shipment_no,signed_date\nHX-SH002,{(day - timedelta(days=11)).isoformat()}\n"
    uploaded = client.post(
        f"{gaps}/{gap.json()['id']}/supplements", headers=sales,
        files={"file": ("签收补录.csv", data.encode(), "text/csv")},
    )
    assert_status(uploaded, 201)
    after = client.get(f"{API}/ingestion/quality/checks/latest", headers=fde)
    assert_status(before, 200)
    assert_status(after, 200)
    after_check = after.json()
    assert after_check["id"] != before.json()["id"]
    assert any(row["issue_type"] == "missing_receipt_date" for row in before.json()["issues"])
    assert not any(row["issue_type"] == "missing_receipt_date" for row in after_check["issues"])
    assert after_check["alignment_rate"] >= before.json()["alignment_rate"]
    latest = client.get(f"{API}/analysis/overview", headers=fde).json()
    second = next(order for order in latest["orders"] if order["sales_order_no"] == "SO-002")
    assert second["labels"] == []


def activate_ruling(client: TestClient, auth: dict[str, str], card: int, day: date) -> None:
    path = f"{API}/ontology/rulings/{card}"
    response = client.get(path, headers=auth)
    assert_status(response, 200)
    assert {row["method"]: Decimal(row["value"]) for row in response.json()["comparison"]} == {
        "shipped_quantity": Decimal(1000), "signed_quantity": Decimal(850),
    }
    confirmed = client.post(
        f"{path}/versions", headers=auth,
        json={"method": "signed_quantity", "effective_on": day.isoformat()},
    )
    assert_status(confirmed, 201)


def assert_case_export(client: TestClient, auth: dict[str, str], day: date) -> None:
    run = client.post(
        f"{API}/analysis/otc/runs", headers=auth,
        json={"scene": "fulfillment", "business_date": day.isoformat()},
    )
    assert_status(run, 201)
    saved = client.post(
        f"{API}/analysis/reports", headers=auth,
        json={"analysis_id": run.json()["analysis_id"], "title": "华兴交付裁决复盘"},
    )
    assert_status(saved, 201)
    report = f"{API}/analysis/reports/{saved.json()['id']}"
    current = client.get(report, headers=auth)
    exported = client.get(f"{report}/export", headers=auth, params={"format": "json"})
    assert_status(current, 200)
    assert_status(exported, 200)
    assert exported.json()["snapshot"] == current.json()["snapshot"]
    assert exported.json()["snapshot"]["ruling_version_id"] is not None


@pytest.mark.slow
def test_otc_workbook_manual_upload_through_report(
    prepared_admin_client: PreparedAdminClient, tmp_path: Path,
) -> None:
    with prepared_admin_client() as (client, token):
        workspace = create_workspace(client, token, "huaxing-manual", "华兴精密机械手工导入")
        auth = headers(token, workspace["id"])
        departments = [create_department(client, auth, label) for label in ("销售部", "商务部")]
        role = create_role(client, auth, role_payload("ALL", permissions=[
            "analytics:overview:read", "analytics:playbook:read", "analytics:report:read",
            "ontology:ruling:read", "ontology:ruling:confirm", "knowledge:read",
        ]))
        employee = create_employee(
            client, auth, employee_payload("manual-case-chair", departments[0]["id"], role["id"]),
        )
        # 使用测试入口声明的口令登录，数据和授权由正常工作台 API 持久化。
        form = employee_payload("manual-case-chair", departments[0]["id"], role["id"])
        chair = headers(login(client, form["username"], form["password"])["access_token"], workspace["id"])
        day = business_date()
        data = otc.sheets(day)
        workbook = tmp_path / "otc-workbook.xlsx"
        generate(workbook, day)
        red = client.get(f"{API}/services/mcp/readiness", headers=auth)
        assert_status(red, 200)
        assert red.json()["status"] == "red"
        batches = {}
        for sheet in data:
            response = client.post(
                f"{API}/ingestion/uploads", headers=auth,
                files={"file": (workbook.name, workbook.read_bytes(), XLSX_MIME)},
                data={"source_system": "华兴标准工作簿", "target_table": f"raw_{sheet.table}",
                      "sheet_name": sheet.sheet_name, "doc_no_column": sheet.columns[0]},
            )
            assert_status(response, 201)
            assert response.json()["row_count"] == len(sheet.rows)
            batches[sheet.sheet_name] = response.json()["batch_id"]
        check = client.post(f"{API}/ingestion/quality/checks", headers=auth)
        assert_status(check, 201)
        assert any(row["raw_doc_no"] == "HX-SH002" for row in check.json()["issues"])
        mapping = activate(client, auth, otc.mapping(data).model_dump(mode="json"))
        ruling = client.post(f"{API}/ontology/rulings", headers=auth, json={
            "name": "SO-001 交付数量认定", "metric_code": "delivered_quantity",
            "owner_user_id": employee["id"], "mapping_version_id": mapping["id"],
            "batch_id": batches["hx_shipments"],
            "positions": [
                {"department_id": departments[0]["id"], "method": "shipped_quantity"},
                {"department_id": departments[1]["id"], "method": "signed_quantity"},
            ],
        })
        assert_status(ruling, 201)
        activate_ruling(client, chair, ruling.json()["id"], day)
        space = client.post(
            f"{API}/knowledge/spaces", headers=auth,
            json={"name": "华兴合同资料", "member_ids": [employee["id"]]},
        )
        assert_status(space, 201)
        doc = upload_original(
            client, auth, space.json()["id"], "华兴交付制度.md",
            "华兴交付制度：HX-HT001 客户签收数量为 850 件。".encode(),
            scope_type="COMPANY",
        )
        recognized(client, chair, doc)
        answer = ask(client, chair, space.json()["id"], "HX-HT001 客户签收数量是多少件？")
        assert answer["citations"][0]["document_id"] == doc
        assert_case_export(client, chair, day)

@pytest.mark.slow
def test_otc_storage_failure_rolls_back_and_can_be_retried_on_another_business_day(
    prepared_admin_client: PreparedAdminClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with prepared_admin_client() as (client, token):
        app = client.app
        assert isinstance(app, FastAPI)
        provider = app.state.storage_provider
        put = provider.put

        calls = 0

        def unavailable(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("受控存储失败")
            return put(*args, **kwargs)
        path = f"{API}/workspaces/sandbox/otc"
        auth = headers(token)
        form = {"code": "otc-retry"}
        monkeypatch.setattr(provider, "put", unavailable)
        failure = client.post(path, headers=auth, json=form)
        assert_status(failure, 503)
        assert all(row["code"] != form["code"] for row in client.get(f"{API}/workspaces", headers=auth).json())
        monkeypatch.setattr(provider, "put", put)
        january = date(2027, 1, 8)
        monkeypatch.setattr("app.modules.sandbox.service.business_date", lambda: january)
        created = client.post(path, headers=auth, json=form)
        assert_status(created, 201)
        assert created.json()["business_date"] == january.isoformat()
        workspace = created.json()["workspace"]["id"]
        ledger = client.get(f"{API}/knowledge/contracts", headers=headers(token, workspace), params={
            "contract_no": "HX-HT001",
        })
        assert_status(ledger, 200)
        assert ledger.json()[0]["signed_date"] == (january - timedelta(days=62)).isoformat()
