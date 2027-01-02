"""第七条实景旅程用同一华兴空间、原件、岗位和处置记录。"""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from knowledge_qa_support import recognized
from openpyxl import load_workbook
from sqlalchemy import select

from app.modules.exploration.models import ExplorationAsset
from app.modules.harness.models import HistoryEntry, Outbox
from app.modules.system.models import AuditLog
from tests import test_spec07_exploration_protected as web
from tests.fixtures.otc.generate import generate
from tests.spec07_excerpt_lines import matching_excerpt_lines
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_deferred import independent_database, readonly_hint
from tests.test_system_contract import API, OpenClient, admin_token, assert_status, serialized

QUESTION = "HT-2026-018 违约金条款 + 华东区上月毛利下滑原因 + 帮我起草华东重工暂停发货提案卡"
ASSETS = f"{API}/exploration/assets"


def test_manual_order_and_signoff_kit(tmp_path: Path) -> None:
    workbook, supplement = tmp_path / "台账.xlsx", tmp_path / "签收补录.xlsx"
    generate(workbook, date(2026, 12, 30), signoff=supplement)
    orders = load_workbook(workbook, read_only=True)
    receipt = load_workbook(supplement, read_only=True)
    try:
        rows = orders["hx_sales_orders"].values
        columns = next(rows)
        values = {row[columns.index("sales_order_no")]: row[columns.index("consignee_name")] for row in rows}
        assert [number for number, name in values.items() if name == "华东重工"] == ["HX-SO-CASH-A"]
        assert list(receipt.worksheets[0].values) == [
            ("shipment_no", "signed_date"), ("HX-SH002", "2026-12-20"),
        ]
    finally:
        orders.close()
        receipt.close()


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_story_seven_reads_terms_margin_and_stops_for_the_chair(
    isolated_env: dict[str, str], open_client: OpenClient,
) -> None:
    with open_client() as client:
        site = web.sandbox(client, admin_token(client, isolated_env), "hx-story-seven")
        chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
        space, document = site.seed["knowledge_space_id"], site.seed["document_ids"]["penalty"]
        assert document != site.seed["document_ids"]["terms"]
        original = recognized(client, chair, document)
        wait_for_template_indexes(client, {document})
        initial = web.business_writes(site)
        form = site.question(QUESTION, space_id=space)
        plan = client.post(web.PLAN, headers=chair, json=form)
        assert_status(plan, 200)
        assert {step["tool"] for step in plan.json()["plan"]} == {"margin", "documents", "draft_stop"}
        reply = client.post(web.QUERY, headers=chair, json={**form, "follow_up": plan.json()["follow_up"]})
        assert_status(reply, 200)
        result = reply.json()
        assert result["status"] in {"ok", "partial"}
        assert web.metrics(result)["margin_change"] == Decimal(-45000)
        assert "加急" in result["answer"]
        citations = [item for item in result["evidence"] if item.get("document_id") == document]
        assert citations and "万分之五" in serialized(citations)
        # 制度原文按页和行框定位，只有正式字段证据才有 evidence_id。
        source = web.get(site, chair, f"{API}/knowledge/documents/{document}")
        for item in citations:
            assert matching_excerpt_lines(item, source, original), (
                f'原件 {item.get("document_id")} 第 {item.get("page_no")} 页引用缺少逐字定位证据'
            )
        draft = result["draft"]
        assert draft["action"] == "pause_shipment" and draft["order_no"] == "HX-SO-CASH-A"
        assert web.business_writes(site) == initial

        asset_checks = {
            "合同引文只读": all(item.get("read_only") is True for item in citations),
            "答复有只读提示": readonly_hint(result),
            "独立经营步骤可存": set(result["saveable"]) == {"margin"},
        }
        markers = (QUESTION, "HT-2026-018", "万分之五", *(item["excerpt"] for item in citations))
        for kind, title in (("guide", "华东异常损耗复核步骤"), ("monitor", "华东异常损耗监控")):
            saved = client.post(ASSETS, headers=chair, json={
                "title": title, "kind": kind, "follow_up": result["follow_up"],
            })
            assert_status(saved, 201)
            asset_id = saved.json()["id"]
            detail = web.get(site, chair, f"{ASSETS}/{asset_id}")
            assert detail["title"] == title
            with independent_database(site) as db:
                persisted = db.get_one(ExplorationAsset, asset_id).path
            route = persisted["route"]
            asset_checks[f"{kind} 只保留毛利路由"] = isinstance(route, dict) and route["tools"] == ["margin"]
            asset_checks[f"{kind} 无合同原问原文"] = all(
                marker not in serialized(data) for marker in markers for data in (detail, persisted)
            )
            if kind == "guide":
                library = web.get(site, chair, f"{API}/knowledge/rule-assets?kind=guide")
                guide = next(row for row in library["items"] if row["id"] == saved.json()["guide_id"])
                assert guide["status"] == "pending" and guide["title"] != title
                asset_checks["共享模板为独立毛利安全标题"] = guide["title"] == "毛利查证指导书"
                asset_checks["共享模板无合同原问原文"] = all(marker not in serialized(guide) for marker in markers)
            assert_status(client.get(f"{ASSETS}/{asset_id}", headers=sales), 403, 404)

        receipt = client.post(web.DRAFTS, headers=chair, json=draft)
        assert_status(receipt, 201)
        web.assert_pending(site, chair, receipt.json(), draft)
        card = receipt.json()
        proposal = card["proposal_id"]
        endpoint = f"{API}/harness/proposals/{proposal}/decisions"
        command = {"version": card["version"], "fact_version": card["fact_version"], "action": "approve"}
        assert_status(client.post(endpoint, headers=sales, json=command), 403, 404)
        decision = client.post(endpoint, headers=chair, json=command)
        assert_status(decision, 200)
        assert decision.json()["status"] == "approved"
        assert_status(client.post(endpoint, headers=chair, json=command), 409)
        with site.app.state.session_factory() as db:
            assert db.scalars(select(HistoryEntry.action).where(
                HistoryEntry.proposal_id == proposal, HistoryEntry.actor_id == site.account("老板")["user_id"],
            )).all() == ["approve"]
            assert db.scalars(select(Outbox.event_id).where(
                Outbox.workspace_id == site.id, Outbox.proposal_id == proposal,
                Outbox.event_type == "proposal.approved",
            )).all() == [decision.json()["event_id"]]
            assert db.scalars(select(AuditLog.user_id).where(
                AuditLog.workspace_id == site.id, AuditLog.resource_id == proposal,
                AuditLog.action == "harness.decision.approve",
            )).all() == [site.account("老板")["user_id"]]
        print(f"华兴同厂混问资产核对={asset_checks}")
        assert all(asset_checks.values()), asset_checks
