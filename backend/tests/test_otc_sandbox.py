from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from os import environ
from pathlib import Path
from time import monotonic, sleep

import pypdfium2 as pdfium
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Client
from knowledge_qa_support import recognized, upload_original
from openpyxl import Workbook, load_workbook
from sqlalchemy import select
from test_04b_report_exports import docx_text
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

from app.infra.worker_queue import Task
from app.modules.analytics.overview_service import business_date
from app.modules.ingestion.cde_catalog import XLSX_MIME
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.sandbox import otc
from tests.fixtures.otc.generate import generate
from tests.sqlite_case_template import PreparedAdminClient, wait_for_template_indexes
from tests.test_ontology_mapping_contract import activate


@pytest.mark.slow
def test_otc_sandbox_dispatches_non_scan_originals_first(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        response = client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(token), json={"code": "otc-dispatch"},
        )
        assert_status(response, 201)
        case = response.json()
        documents = case["document_ids"]
        assert documents["red_seal"] < documents["price"] < documents["terms"]
        app = client.app
        assert isinstance(app, FastAPI)
        with app.state.session_factory() as db:
            queued = db.execute(
                select(RecognitionJob.document_id, RecognitionJob.force_ocr)
                .join(Task, Task.id == RecognitionJob.worker_task_id)
                .where(
                    Task.workspace_id == case["workspace"]["id"],
                    Task.kind == "recognize",
                    RecognitionJob.document_id.in_(documents.values()),
                )
                .order_by(Task.available_at, Task.id)
            ).all()
        assert queued == [
            (documents["terms"], False),
            (documents["penalty"], False),
            (documents["red_seal"], True),
            (documents["price"], True),
        ]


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
        audit = client.get(
            f"{API}/system/audit-logs", headers=headers(token, workspace),
            params={"action": "sandbox.otc.create"},
        )
        assert_status(audit, 200)
        assert audit.headers["X-Total-Count"] == "1"
        (event,) = audit.json()
        assert event["resource_id"] == workspace
        assert event["action_label"] == "创建实景演示工作空间"
        assert event["diff"] == {
            "before": {}, "after": {"code": form["code"], "name": case["workspace"]["name"]},
        }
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
            "HX-SO-DELIVERY": ["临期未发齐"],
            "HX-SO-CASH-A": [], "HX-SO-CASH-B": [],
        }
        assert Decimal(details["kpis"]["insufficient_evidence_amount"]) == 1_200_000
        assert Decimal(details["kpis"]["confirmed_overdue_amount"]) == Decimal("180000.01")

        private = f"{API}/knowledge/documents/{case['document_ids']['price']}"
        assert_status(client.get(private, headers=commerce), 200)
        assert_status(client.get(f"{private}/preview", headers=commerce), 403, 404)
        assert_status(client.get(f"{private}/preview", headers=sales), 403, 404)
        recognized(client, chair, case["document_ids"]["terms"])
        question = observe_answer(client, chair, case["knowledge_space_id"], "HX-HT001 客户签收对账核对多少件？")
        assert question["citations"]
        assert all(row["document_id"] == case["document_ids"]["terms"] for row in question["citations"])
        refusal = observe_answer(client, sales, case["knowledge_space_id"], "HX-HT002 保密结算底价是多少？")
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

        assert "HX-SH002" in yellow.text
        repair_signoff(client, sales, fde, day)
        repaired = client.get(readiness, headers=fde)
        assert_status(repaired, 200)
        assert repaired.json()["status"] == "yellow"
        warnings = {item["code"]: item["message"] for item in repaired.json()["warnings"]}
        assert "MO-088" in warnings["missing_production_allocation"]
        assert "未结案" in warnings["missing_receipt_date"]
        assert "HX-SH002" not in warnings["missing_receipt_date"]
        activate_ruling(client, chair, case["ruling_card_id"], day)
        report = assert_case_export(client, chair, day)
        assert_signed_delivery_exports(client, chair, report, day - timedelta(days=10))
        shared_with = sign_in("销售总监")
        share = client.post(f"{report}/share", headers=chair, json={
            "user_ids": [accounts["销售总监"]["user_id"]], "department_ids": [],
            "acknowledge_restricted": True,
        })
        assert_status(share, 204)
        share_events = client.get(f"{report}/share-history", headers=chair, params={"limit": 1})
        assert_status(share_events, 200)
        assert share_events.headers["X-Total-Count"] == "1"
        assert share_events.json()[0]["diff"]["after"]["user_ids"] == [accounts["销售总监"]["user_id"]]
        assert_status(client.get(f"{report}/share-history", headers=shared_with), 404)
        owner_audit = client.get(panorama, headers=chair, params={"category": "business", "kind": "report_share"})
        assert_status(owner_audit, 200)
        assert owner_audit.json()["total"] == 1
        assert_status(client.get(report, headers=shared_with), 200)
        assert_status(client.get(f"{report}/export?format=docx", headers=shared_with), 200)
        assert_status(client.delete(f"{report}/shares?confirm=true", headers=chair), 204)
        assert_status(client.get(report, headers=shared_with), 403)
        for kind in ("json", "md", "docx", "xlsx", "pdf"):
            denied = client.get(f"{report}/export", headers=shared_with, params={"format": kind})
            assert_status(denied, 403)
            assert denied.json()["detail"] == "当前可查范围没有此报告"
        revoked = client.get(f"{report}/share-history", headers=chair)
        assert_status(revoked, 200)
        assert revoked.headers["X-Total-Count"] == "2"
        assert [event["action"] for event in revoked.json()] == [
            "analytics.report.revoke", "analytics.report.share",
        ]
        for actor, expected in ((chair, 2), (shared_with, 0)):
            events = client.get(
                panorama, headers=actor, params={"category": "business", "kind": "report_share"},
            )
            assert_status(events, 200)
            assert events.json()["total"] == expected
            assert len(events.json()["items"]) == expected

        if environ.get("OCR_PYTHON") and environ.get("OCR_MODELS_DIR"):
            # 原生扫描在原业务验收之后核验，保留首问的冷态路径。
            documents = case["document_ids"]
            assert_sandbox_scans_ready(client, chair, (documents["red_seal"], documents["price"]))
            restricted_progress = f"{private}/recognition"
            for actor in (sales, commerce):
                assert_status(client.get(restricted_progress, headers=actor), 403, 404)
            wait_for_template_indexes(client, set(documents.values()))


def assert_sandbox_scans_ready(
    client: Client | TestClient, auth: dict[str, str], document_ids: tuple[int, int],
) -> None:
    pending = set(document_ids)
    deadline = monotonic() + 150
    while pending and monotonic() < deadline:
        for document_id in sorted(pending):
            response = client.get(f"{API}/knowledge/documents/{document_id}/recognition", headers=auth)
            assert_status(response, 200)
            progress = response.json()
            state = progress["status"]
            if state == "READY":
                pages = progress["pages"]
                assert (
                    0 < len(pages) == progress["current_page"] == progress["total_pages"]
                ), document_id
                assert all(
                    page["source"] == "LOCAL_CPU" and any(line["text"].strip() for line in page["lines"])
                    for page in pages
                ), document_id
                pending.remove(document_id)
            else:
                assert state in ("QUEUED", "PROCESSING"), (document_id, state)
        if pending:
            sleep(0.5)
    assert not pending, f"华兴原生扫描未在时限内就绪：{sorted(pending)}"


def assert_signed_delivery_exports(
    client: Client | TestClient, owner: dict[str, str], report: str, signed: date,
) -> None:
    def download(kind: str) -> bytes:
        response = client.get(f"{report}/export", headers=owner, params={"format": kind})
        assert_status(response, 200)
        assert response.headers["cache-control"] == "no-store"
        return response.content

    # Markdown 对单号、日期和小数的标点作了转义。
    markdown = download("md").decode("utf-8").replace(r"\-", "-").replace(r"\.", ".")
    word = docx_text(download("docx"))
    workbook = load_workbook(BytesIO(download("xlsx")), read_only=True)
    try:
        excel = "\n".join(
            str(value) for sheet in workbook for row in sheet.values for value in row
        )
    finally:
        workbook.close()
    with pdfium.PdfDocument(download("pdf")) as pdf:
        pages = []
        for page in pdf:
            text = page.get_textpage()
            pages.append(text.get_text_range())
            text.close()
            page.close()
    for content in (markdown, word, excel, "".join(pages)):
        compact = "".join(content.split())
        assert "华兴交付裁决复盘" in compact and "履约分析" in compact
        assert "HX-SH002" in compact and "签收日期来源人工补录" in compact
        assert f"签收日期{signed.isoformat()}" in compact
        assert "765.43" not in compact


def repair_signoff(
    client: Client | TestClient, sales: dict[str, str], fde: dict[str, str], day: date,
) -> None:
    gaps = f"{API}/ingestion/data-gaps"
    before = client.get(f"{API}/ingestion/quality/checks/latest", headers=fde)
    gap = client.post(gaps, headers=sales, json={
        "gap_type": "missing_receipt_date", "title": "SO-002 缺签收日期",
        "affected_scope": "HX-SH002", "owner_name": "销售专员",
        "degradation_strategy": "凭据不足暂不确认延期",
    })
    assert_status(gap, 201)
    def upload_date(signed_on: date) -> None:
        book = Workbook()
        sheet = book.active
        assert sheet is not None
        sheet.append(["shipment_no", "signed_date"])
        sheet.append(["HX-SH002", signed_on.isoformat()])
        with BytesIO() as content:
            book.save(content)
            uploaded = client.post(
                f"{gaps}/{gap.json()['id']}/supplements", headers=sales,
                files={"file": ("签收补录.xlsx", content.getvalue(), XLSX_MIME)},
            )
        assert_status(uploaded, 201)

    for offset in (11, 10):
        signed_on = day - timedelta(days=offset)
        upload_date(signed_on)
        latest = client.get(f"{API}/analysis/overview", headers=fde).json()
        second = next(order for order in latest["orders"] if order["sales_order_no"] == "SO-002")
        assert second["labels"] == []
        assert second["shipments"][0]["signed_date"] == signed_on.isoformat()
        assert Decimal(second["shipments"][0]["signed_quantity"]) == 90
    after = client.get(f"{API}/ingestion/quality/checks/latest", headers=fde)
    assert_status(before, 200)
    assert_status(after, 200)
    after_check = after.json()
    assert after_check["id"] != before.json()["id"]
    assert any(row["issue_type"] == "missing_receipt_date" for row in before.json()["issues"])
    assert not any(row["issue_type"] == "missing_receipt_date" for row in after_check["issues"])
    assert after_check["alignment_rate"] >= before.json()["alignment_rate"]


def activate_ruling(client: Client | TestClient, auth: dict[str, str], card: int, day: date) -> None:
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


def assert_case_export(client: Client | TestClient, auth: dict[str, str], day: date) -> str:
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
    return report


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
        pending = client.get(f"{API}/ontology/rulings", headers=chair, params={
            "status": "pending", "from": f"{day.isoformat()}T00:00:00+08:00", "limit": 1,
        })
        assert_status(pending, 200)
        assert pending.headers["X-Total-Count"] == "1"
        assert pending.json()[0]["id"] == ruling.json()["id"]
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
        answer = observe_answer(client, chair, space.json()["id"], "HX-HT001 客户签收数量是多少件？")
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


def observe_answer(client: Client | TestClient, auth: dict[str, str], space_id: int, question: str):
    path = f"{API}/knowledge/spaces/{space_id}/questions"
    answer = client.post(path, headers=auth, json={"question": question})
    for attempt in range(2):
        if answer.status_code != 409 or answer.json().get("detail") != "问答索引暂未就绪，请稍后重试":
            break
        print(f"华兴问答第 {attempt + 1} 次返回 409：{answer.json()['detail']}")
        sleep(0.5)
        answer = client.post(path, headers=auth, json={"question": question})
    assert_status(answer, 201)
    return answer.json()


@pytest.mark.slow
@pytest.mark.skipif(not (environ.get("OCR_PYTHON") and environ.get("OCR_MODELS_DIR")),
                    reason="需配置项目冻结的离线 OCR 运行时和权重")
def test_otc_red_seal_requires_manual_value_and_preserves_corrected_citation(
    prepared_admin_client: PreparedAdminClient,
) -> None:
    with prepared_admin_client() as (client, token):
        response = client.post(f"{API}/workspaces/sandbox/otc", headers=headers(token),
                               json={"code": "huaxing-ocr"})
        assert_status(response, 201)
        case = response.json()
        workspace = case["workspace"]["id"]
        accounts = {account["role"]: account for account in case["accounts"]}

        def auth(role: str) -> dict[str, str]:
            account = accounts[role]
            session = login(client, account["username"], account["initial_password"])
            return headers(session["access_token"], workspace)

        finance, chair = auth("财务专员"), auth("老板")
        document_id = case["document_ids"]["red_seal"]
        document = f"{API}/knowledge/documents/{document_id}"
        space_id = case["knowledge_space_id"]
        deadline = monotonic() + 150
        state = "QUEUED"
        while monotonic() < deadline:
            progress = client.get(f"{document}/recognition", headers=finance)
            assert_status(progress, 200)
            state = progress.json()["status"]
            if state in ("READY", "FAILED"):
                break
            sleep(0.5)
        assert state == "READY"
        assert not has_formal_amount(client, finance, document, "780000")
        correct_scan_amount(client, finance, space_id, document_id, "780000")
        old = observe_answer(client, chair, space_id, "HX-HT001 合同总金额是多少？")
        sources = [row for row in old["citations"] if row["document_id"] == document_id]
        assert any(row["evidence_id"] and row["page_no"] == 1 and row["bbox"] for row in sources)
        correct_scan_amount(client, finance, space_id, document_id, "180000")
        reloaded = client.get(f"{API}/knowledge/spaces/{space_id}/questions/{old['id']}", headers=chair)
        assert_status(reloaded, 200)
        assert reloaded.json()["answer"] == old["answer"]
        revised = [row for row in reloaded.json()["citations"]
                   if row.get("corrected") and row["document_id"] == document_id]
        assert any(str(row["replacement"]["value"]) == "180000" and row["bbox"] for row in revised)


def has_formal_amount(client: Client | TestClient, auth: dict[str, str], document: str, amount: str) -> bool:
    response = client.get(f"{document}/formal-evidence", headers=auth)
    assert_status(response, 200)
    return any(row["field"] == "contract_total" and str(row["value"]) == amount for row in response.json())


def correct_scan_amount(
    client: Client | TestClient, auth: dict[str, str], space_id: int, document_id: int, value: str,
) -> None:
    queue = client.get(f"{API}/knowledge/spaces/{space_id}/review-items", headers=auth)
    assert_status(queue, 200)
    item = next(row for row in queue.json()
                if row["document_id"] == document_id and row["field"] == "contract_total")
    anchor = next(row for row in item["evidence"] or item["context"] if "合同总金额" in row["text"])
    document = f"{API}/knowledge/documents/{document_id}"
    confirmed = client.post(f"{document}/review-decisions", headers=auth, json={"items": [
        {"item_id": item["id"], "action": "CORRECT", "value": value, "revision": item["revision"],
         "source": {"page_no": anchor["page_no"], "bbox": anchor["bbox"], "text": f"合同总金额：{value}元"}},
    ]})
    assert_status(confirmed, 204)
    assert has_formal_amount(client, auth, document, value)
