"""#24 · AC-01—AC-07，同厂的公开 HTTP、MCP 和可选真实 Chrome 联测。"""

import asyncio
import json
import os
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from shutil import which
from subprocess import run
from tempfile import TemporaryDirectory

import httpx
from fastapi.testclient import TestClient
from knowledge_qa_support import ask
from test_analytics_playbook_contract import (
    COLLECTION,
    FULFILLMENT,
    PRIVATE_AMOUNT,
    PRIVATE_FILE,
    PRIVATE_TEXT,
    RESTRICTED_NOTICE,
    RUNS,
    active_version,
    no_material,
    upload_evidence,
)
from test_analytics_reports_contract import REPORTS, SHARE_ACTION
from test_contract_link_transfer_contract import contract_records
from test_fde_checklist_contract import CHECKLISTS
from test_knowledge_library_contract import Member, create_space
from test_mcp_enterprise_contract import (
    ANALYZE,
    GOVERNANCE_TOOL,
    METRICS,
    ORDERS,
    PUBLICATION,
    READ_TOOLS,
    READINESS,
    RECEIVABLES,
    SEARCH,
    SSE,
    WRITE_TOOL,
    anchor_locations,
    assert_tool_denied,
    mcp_session,
    result_data,
    serve_http,
)
from test_mcp_enterprise_contract import local_model as local_model  # noqa: PLC0414
from test_mcp_fde_contract import (
    DRAFT_TOOLS,
    DRAFTS,
    FDE_MESSAGES,
    FDE_SSE,
    ITEM_LIST,
    NOTE,
    TOKENS,
    Credential,
    call_message,
    direct,
    expiry,
    fde_session,
)

from tests.test_analytics_overview_contract import (
    BUSINESS_TZ,
    CONFLICT,
    DELAYED,
    DIFFERENT,
    INSUFFICIENT,
    MANUAL,
    ORDER_FIRST,
    OVERDUE,
    OVERVIEW,
    PAID,
    PAYMENT_FIRST,
    PREFERENCE,
    SETTINGS,
    SHORT,
    SUPPLEMENT_AUDIT,
    TERM,
    TRIGGER,
    UNSIGNED,
    UPCOMING,
    Account,
    account,
    checked,
    land_case,
    orders,
    read,
    read_list,
    receivables,
    supplement_path,
)
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import activate, land_sheet
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    create_department,
    create_role,
    create_workspace,
    headers,
    mcp_token_payload,
    role_payload,
    serialized,
)

REPORT_TITLE = "海川设备回款复盘（合成案例）"


def confirm_delivery(
    client: TestClient,
    owner: Account,
    departments: tuple[ObjectId, ObjectId],
    mapping: ObjectId,
    batch: ObjectId,
    day: str,
) -> ObjectId:
    sales, finance = departments
    result = client.post(
        RULINGS,
        headers=owner.auth,
        json={
            "name": "交付数量裁决",
            "metric_code": "delivered_quantity",
            "owner_user_id": owner.id,
            "mapping_version_id": mapping,
            "batch_id": batch,
            "positions": [
                {"department_id": sales, "method": SHIP},
                {"department_id": finance, "method": SIGN},
            ],
        },
    )
    checked(result, 201)
    return active_version(
        client, owner.auth, f"{RULINGS}/{result.json()['id']}", SHIP, date.fromisoformat(day)
    )


def checked_orders(data: JsonObject, promised: str) -> None:
    by_order = orders(data)
    for number, labels, shipment, unshipped, difference in (
        ("0007", {DELAYED, DIFFERENT}, "SH-101", 30, 5),
        ("0012", {SHORT, DIFFERENT}, "SH-102", 5, 5),
        ("0019", {UNSIGNED}, "SH-103", 0, None),
    ):
        row = by_order[number]
        assert set(row["labels"]) == labels
        assert Decimal(str(row["unshipped_quantity"])) == unshipped
        (outbound,) = row["shipments"]
        assert outbound["shipment_no"] == shipment
        actual = outbound["difference_quantity"]
        assert (None if actual is None else Decimal(str(actual))) == difference
    assert by_order["0007"]["promised_date"] == promised
    assert "未生效参考函件" in serialized(by_order["0007"]["reference_letters"])
    work = next(row for row in data["work_orders"] if row["work_order_no"] == "WO-01")
    assert Decimal(str(work["unallocated_quantity"])) == 10
    assert work["unallocated_label"] == "分配待定"


def browser_check(
    origin: str,
    chair: Account,
    employee: Account,
    admin_name: str,
    drafts: list[JsonObject],
    phase: str,
) -> int | None:
    if not os.environ.get("MAKB_E2E_CHROME"):
        return None
    pnpm = which("pnpm.cmd" if os.name == "nt" else "pnpm")
    assert pnpm, "Chrome 联测需要前端锁定依赖及 pnpm"
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    assert (frontend / "dist" / "index.html").is_file(), "Chrome 联测前请构建前端"
    environment = {
        **os.environ,
        "MAKB_E2E_ORIGIN": origin,
        "MAKB_E2E_CHAIR": chair.username,
        "MAKB_E2E_EMPLOYEE": employee.username,
        "MAKB_E2E_EMPLOYEE_PASSWORD": EMPLOYEE_PASSWORD,
        "MAKB_E2E_ADMIN": admin_name,
        "MAKB_E2E_ADMIN_PASSWORD": CHANGED_PASSWORD,
        "MAKB_E2E_WORKSPACE": str(chair.workspace),
        "MAKB_E2E_REPORT": REPORT_TITLE,
        "MAKB_E2E_DRAFT_URLS": json.dumps([row["review_url"] for row in drafts]),
        "MAKB_E2E_PHASE": phase,
    }
    # 浏览器运行器使用 Node，正常前端单测继续使用项目的 jsdom 配置。
    with TemporaryDirectory(prefix="makb-chrome-config-") as directory:
        config = Path(directory) / "vitest.config.mjs"
        config.write_text("export default { test: { environment: 'node' } };\n", encoding="utf-8")
        result = run(
            [
                pnpm,
                "test",
                "--config",
                str(config),
                "--maxWorkers=1",
                "analytics-e2e-chrome.test.tsx",
            ],
            cwd=frontend,
            env=environment,
            check=False,
            timeout=330,
        )
    print(f"Chrome {phase}: exit={result.returncode}")
    return result.returncode


def test_ac01_through_ac07_order_to_cash_public_journey(
    open_client: OpenClient, isolated_env: dict[str, str], local_model: list[str]
) -> None:
    """从同一组真实落仓单据读回业务变化，并验证两个 MCP 服务面。"""
    today = datetime.now(BUSINESS_TZ).date()

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "e2e-pump", "青禾设备制造（合成案例）")["id"]
        foreign = create_workspace(client, token, "e2e-foreign", "隔离对照工厂")["id"]
        admin, other = headers(token, workspace), headers(token, foreign)
        sales = create_department(client, admin, "销售部")["id"]
        branch = create_department(client, admin, "销售跟单组", sales)["id"]
        finance = create_department(client, admin, "财务部")["id"]
        permissions = {
            "analytics:overview:read",
            "analytics:playbook:read",
            "analytics:report:read",
            "analytics:metric:receivables",
            "knowledge:read",
        }

        def role(
            scope: str,
            code: str,
            *,
            custom: list[ObjectId] | None = None,
            extra: tuple[str, ...] = (),
        ) -> ObjectId:
            payload = role_payload(
                scope, custom_dept_ids=custom, permissions=sorted(permissions | set(extra))
            )
            return create_role(client, admin, {**payload, "code": code, "name": code})["id"]

        chair = account(
            client,
            admin,
            "e2e_chair",
            finance,
            [
                role(
                    "ALL",
                    "e2e-chair",
                    extra=(
                        "analytics:settlement:supplement",
                        "knowledge:manage",
                        "knowledge:upload",
                        "ontology:ruling:read",
                        "ontology:ruling:create",
                        "ontology:ruling:confirm",
                        "ontology:mapping:read",
                        "mcp:publish",
                        "ingestion:gap:read",
                    ),
                )
            ],
        )
        manager = account(
            client, admin, "e2e_manager", sales, [role("DEPT_AND_CHILD", "e2e-manager")]
        )
        department = account(
            client, admin, "e2e_department", sales, [role("DEPT_ONLY", "e2e-department")]
        )
        custom = role("CUSTOM_DEPT", "e2e-sales", custom=[sales])
        custom_reader = account(client, admin, "e2e_custom", finance, [custom])
        own = role("SELF_ONLY", "e2e-own")
        employee = account(client, admin, "e2e_employee", branch, [own])
        union = account(
            client,
            admin,
            "e2e_union",
            finance,
            [custom, own],
        )

        red = read(client, admin, READINESS)
        assert red["status"] == "red" and not red["published"] and red["blockers"]
        checked(client.put(PUBLICATION, headers=admin, json={"published": True}), 409)
        print("AC-05 red: 阻断发布，公开入口列出阻断项")
        admin_name = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
        with serve_http() as origin:
            red_chrome = browser_check(origin, chair, employee, admin_name, [], "red")
        mapping, _, batch = land_case(
            client,
            admin,
            today,
            [
                (manager.id, sales),
                (employee.id, branch),
                (union.id, finance),
                (chair.id, finance),
            ],
        )
        ruling = confirm_delivery(client, chair, (sales, finance), mapping["id"], batch, day(-20))
        assert read(client, admin, f"{API}/ingestion/batches/{batch}")["row_count"] == 3

        original = read(client, chair.auth, OVERVIEW)
        assert original["priority"] == ORDER_FIRST
        assert (original["mapping_version_id"], original["ruling_version_id"]) == (
            mapping["id"],
            ruling,
        )
        checked(
            client.put(PREFERENCE, headers=chair.auth, json={"priority": PAYMENT_FIRST}), 200, 204
        )
        assert read(client, chair.sign_in(client), OVERVIEW)["priority"] == PAYMENT_FIRST
        assert read(client, employee.sign_in(client), OVERVIEW)["priority"] == ORDER_FIRST
        checked_orders(original, day(-3))
        assert SHORT not in orders(original)["ORD-08"]["labels"]
        checked(client.put(SETTINGS, headers=admin, json={"warning_days": 15}), 200, 204)
        assert SHORT in orders(read(client, chair.auth, OVERVIEW))["ORD-08"]["labels"]
        assert read(client, other, OVERVIEW)["warning_days"] == 7
        checked(client.put(SETTINGS, headers=admin, json={"warning_days": 7}), 200, 204)
        print("AC-01: 登录偏好、四标签、缺签收、未生效函件、工单余量及预警配置已读回")

        before = receivables(original)
        assert {
            key: before[key]["status"]
            for key in (
                "HT-77",
                "HT-88",
                "HT-TRIGGER",
                "HT-LATE",
                "HT-TODAY",
                "HT-PAID",
            )
        } == {
            "HT-77": INSUFFICIENT,
            "HT-88": INSUFFICIENT,
            "HT-TRIGGER": INSUFFICIENT,
            "HT-LATE": OVERDUE,
            "HT-TODAY": UPCOMING,
            "HT-PAID": PAID,
        }
        assert TERM in before["HT-77"]["missing_items"] and before["HT-77"]["due_date"] is None
        assert {TERM, CONFLICT} <= set(before["HT-88"]["missing_items"])
        assert TRIGGER in before["HT-TRIGGER"]["missing_items"]
        (ht77,) = contract_records(client, chair.auth, "HT-77")
        path77 = supplement_path(ht77)
        first = {"due_date": day(-2), "explanation": "财务与客户核对了余款到期日。"}
        checked(client.put(path77, headers=employee.auth, json=first), 403)
        assert receivables(read(client, chair.auth, OVERVIEW))["HT-77"] == before["HT-77"]
        checked(client.put(path77, headers=chair.auth, json=first), 204)
        after = receivables(read(client, chair.auth, OVERVIEW))["HT-77"]
        assert (after["status"], Decimal(str(after["outstanding_amount"]))) == (OVERDUE, 700)
        assert (after["source"]["label"], after["source"]["user_id"]) == (MANUAL, chair.id)
        assert datetime.fromisoformat(after["source"]["created_at"]).tzinfo is not None
        print("AC-02: 缺资料保持待补、越权补录拒绝、零附件使 HT-77 转逾期 700")

        full, staff = [Member(actor.id, actor.username, actor.auth) for actor in (chair, employee)]
        documents = create_space(client, admin, "海川合同正式依据", [full, staff])
        public = upload_evidence(
            client,
            full,
            documents,
            "HT-88",
            "海川合同.pdf",
            ("合同总金额：1200元",),
            "contract_total",
            staff,
        )
        private = upload_evidence(
            client,
            full,
            documents,
            "HT-88",
            PRIVATE_FILE,
            (f"合同总金额：{PRIVATE_AMOUNT}元", PRIVATE_TEXT),
            "contract_total",
        )
        checked(client.get(private.url, headers=employee.auth), 403, 404)
        for actor, expected in (
            (chair, 165),
            (manager, 155),
            (department, 150),
            (custom_reader, 150),
            (employee, 5),
            (union, 150),
        ):
            result = client.post(
                RUNS, headers=actor.auth, json={"scene": FULFILLMENT, "business_date": day(0)}
            )
            checked(result, 200, 201)
            material = result.json()
            assert Decimal(str(material["metrics"]["unshipped_quantity"])) == expected
            assert (material["mapping_version_id"], material["ruling_version_id"]) == (
                mapping["id"],
                ruling,
            )
            assert material["checks"] and all(item["passed"] for item in material["checks"])
            assert material["chart"]["series"]
        payload = {"scene": COLLECTION, "business_date": day(0)}
        full_result = client.post(RUNS, headers=chair.auth, json=payload)
        checked(full_result, 200, 201)
        original_run = full_result.json()
        assert PRIVATE_AMOUNT in serialized(local_model[-1]).replace(",", "")
        assert private.id in {row.get("document_id") for row in original_run["evidence"]}
        assert Decimal(str(original_run["metrics"]["overdue_receivables"])) == 1150
        start = len(local_model)
        employee_run = client.post(RUNS, headers=employee.auth, json=payload)
        checked(employee_run, 200, 201)
        limited = employee_run.json()
        assert limited["evidence_notice"] == RESTRICTED_NOTICE
        assert public.id in {row.get("document_id") for row in limited["evidence"]}
        assert private.id not in {row.get("document_id") for row in limited["evidence"]}
        assert local_model[start:] and "HT-88" in serialized(local_model[start:])
        no_material(
            serialized(limited) + serialized(local_model[start:]),
            PRIVATE_FILE,
            PRIVATE_AMOUNT,
            PRIVATE_TEXT,
        )
        for sql in (
            "UPDATE main.raw_overview_sales_orders SET order_quantity=0",
            'SELECT "责任人编号" FROM main.raw_overview_sales_orders',
        ):
            checked(
                client.post(RUNS, headers=employee.auth, json={**payload, "sql": sql}),
                400,
                403,
                422,
            )
        print(
            "AC-03: 五档数据范围及自定义与本人并集，待发量 165/155/150/150/5/150，正式证据和模型输入裁剪"
        )

        saved = client.post(
            REPORTS,
            headers=chair.auth,
            json={"title": REPORT_TITLE, "analysis_id": original_run["analysis_id"]},
        )
        checked(saved, 200, 201)
        report_id = saved.json()["id"]
        report = f"{REPORTS}/{report_id}"
        snapshot = read(client, chair.auth, report)["snapshot"]
        assert snapshot["generated_at"] and snapshot["batch_ids"] and snapshot["warnings"]
        assert snapshot["ruling_version_id"] == ruling
        assert report_id not in {row["id"] for row in read_list(client, employee.auth, REPORTS)}
        checked(client.get(report, headers=employee.auth), 403, 404)
        target = {"user_ids": [employee.id], "department_ids": []}
        audit_before = {row["id"] for row in read_list(client, admin, AUDIT_LOGS)}
        warning = client.post(f"{report}/share", headers=chair.auth, json=target)
        checked(warning, 409, 428)
        assert "受限" in warning.text and "确认" in warning.text
        checked(client.get(report, headers=employee.auth), 403, 404)
        checked(
            client.post(
                f"{report}/share",
                headers=chair.auth,
                json={**target, "acknowledge_restricted": True},
            ),
            200,
            204,
        )
        projected = read(client, employee.sign_in(client), report)
        assert projected["id"] == report_id and projected["snapshot"] is None
        assert "超出当前可查范围" in projected["data_notice"]
        no_material(serialized(projected), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
        checked(client.get(report, headers=manager.auth), 403, 404)
        checked(client.get(report, headers=other), 403, 404)
        checked(client.get(private.url, headers=employee.auth), 403, 404)
        shares = [
            row
            for row in read_list(client, admin, AUDIT_LOGS)
            if row["id"] not in audit_before and row["action"] == SHARE_ACTION
        ]
        assert [(row["user_id"], row["resource_id"]) for row in shares] == [(chair.id, report_id)]
        corrected = {"due_date": day(3), "explanation": "客户确认了修订后的回款日期。"}
        checked(client.put(path77, headers=chair.auth, json=corrected), 204)
        assert receivables(read(client, chair.auth, OVERVIEW))["HT-77"]["status"] == UPCOMING
        history = sorted(
            read_list(client, chair.auth, f"{path77}/history"), key=lambda row: row["version"]
        )
        assert [(row["due_date"], row["attachment_ids"]) for row in history] == [
            (day(-2), []),
            (day(3), []),
        ]
        audit = read_list(client, admin, AUDIT_LOGS)
        assert {row["resource_id"] for row in audit if row["action"] == SUPPLEMENT_AUDIT} == {
            row["id"] for row in history
        }
        assert read(client, chair.auth, report)["snapshot"] == snapshot
        exported = client.get(f"{report}/export", headers=chair.auth, params={"format": "json"})
        checked(exported, 200)
        assert exported.json()["snapshot"] == snapshot
        print("AC-04: 仅本人可见、未确认无分享、指定成员可见、审计一条，补录改版后导出快照不变")

        yellow = read(client, admin, READINESS)
        assert yellow["status"] == "yellow" and not yellow["published"]
        warnings = {item["code"] for item in yellow["warnings"]}
        assert {"missing_receipt_date", "missing_production_allocation"} <= warnings
        checked(client.put(PUBLICATION, headers=admin, json={"published": True}), 409)
        checked(
            client.put(
                PUBLICATION,
                headers=admin,
                json={
                    "published": True,
                    "confirm_warnings": True,
                    "warning_revision": yellow["warning_revision"],
                },
            ),
            200,
            204,
        )
        issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(employee.id))
        assert issued.status_code == 201
        enterprise_id, enterprise = issued.json()["id"], issued.json()["plain_token"]
        governance = client.post(
            TOKENS,
            headers=admin,
            json={"name": "合成治理联调", "expires_at": expiry(timedelta(minutes=15))},
        )
        assert governance.status_code == 201
        fde = Credential(
            governance.json()["id"],
            governance.json()["plain_token"],
            datetime.fromisoformat(governance.json()["expires_at"]),
        )
        visible = read(client, employee.auth, OVERVIEW)
        question = "海川合同总金额"
        web_citations = ask(client, employee.auth, documents, question)

        async def use_both_surfaces(origin: str) -> list[JsonObject]:
            async with mcp_session("http-sse", origin, enterprise) as session:
                assert {tool.name for tool in (await session.list_tools()).tools} == READ_TOOLS
                expected = {
                    ORDERS: set(orders(visible)),
                    RECEIVABLES: set(receivables(visible)),
                }
                for tool, key in ((ORDERS, "sales_order_no"), (RECEIVABLES, "contract_no")):
                    response = result_data(await session.call_tool(tool, {}))
                    assert {row[key] for row in response["rows"]} == expected[tool]
                    assert response["warnings"] and response["limitations"]
                metric = result_data(await session.call_tool(METRICS, {}))
                assert metric["metrics"] and metric["warnings"] and metric["limitations"]
                search = await session.call_tool(SEARCH, {"space_id": documents, "query": question})
                found = result_data(search)
                assert found["warnings"] and found["limitations"]
                assert {row["document_id"] for row in found["citations"]} == {public.id}
                assert anchor_locations(found) == anchor_locations(web_citations)
                no_material(search.model_dump_json(), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
                result = await session.call_tool(ANALYZE, payload)
                analysis = result_data(result)
                assert RESTRICTED_NOTICE in serialized(analysis)
                assert analysis["warnings"] and analysis["limitations"]
                assert analysis["metrics"] == limited["metrics"]
                (citation,) = [
                    row for row in analysis["evidence"] if row.get("document_id") == public.id
                ]
                assert citation["page_no"] == public.source["page_no"]
                assert citation["bbox"] == public.source["bbox"]
                no_material(result.model_dump_json(), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
                await assert_tool_denied(session, GOVERNANCE_TOOL, {})
                await assert_tool_denied(session, WRITE_TOOL, {"record_id": ht77["id"], **first})
            async with httpx.AsyncClient(base_url=origin, timeout=8) as wire:
                assert (await wire.get(FDE_SSE, headers=headers(enterprise))).status_code == 403
                assert (
                    await wire.post(
                        FDE_MESSAGES, headers=headers(enterprise), json=call_message(ITEM_LIST)
                    )
                ).status_code == 403
                assert (await wire.get(SSE, headers=fde.auth())).status_code in {401, 403}
            async with fde_session(origin, fde) as session:
                items = (await direct(session, ITEM_LIST))["items"]
                assert items
                item = items[0]["id"]
                note = "已核对海川订单及签收资料缺口。"
                await direct(session, NOTE, {"item_id": item, "content": note})
                assert note in serialized(
                    read_list(client, admin, f"{CHECKLISTS}/items/{item}/notes")
                )
                return [
                    await direct(session, DRAFT_TOOLS["publication"], {"published": False})
                    for _ in range(3)
                ]

        with serve_http() as origin:
            drafts = asyncio.run(use_both_surfaces(origin))
            print(
                "AC-05 yellow: 订单、回款、指标、文档及归因均附告警，权限与网页一致，写及治理操作拒绝"
            )
            assert read(client, admin, READINESS)["published"] is True
            for draft in drafts:
                assert draft["status"] == "PENDING" and draft["review_url"].startswith("/")
                route = f"{DRAFTS}/{draft['id']}"
                assert read(client, admin, route)["status"] == "PENDING"
                checked(client.post(f"{route}/confirm", headers=fde.auth()), 401, 403)
                checked(client.post(f"{route}/confirm", headers=employee.auth), 403, 404)
                checked(client.post(f"{route}/confirm", headers=other), 403, 404)
            chrome = browser_check(origin, chair, employee, admin_name, drafts, "yellow")
            if chrome != 0:
                for draft, decision in zip(drafts, ("reject", "reject", "confirm"), strict=True):
                    detail = f"{DRAFTS}/{draft['id']}"
                    if read(client, admin, detail)["status"] == "PENDING":
                        if chrome is not None:
                            print(f"Chrome 未办理 {decision}，其余业务链改经网页 HTTP 入口核验")
                        checked(client.post(f"{detail}/{decision}", headers=admin), 200, 204)
            for draft, status in zip(drafts, ("REJECTED", "REJECTED", "CONFIRMED"), strict=True):
                assert read(client, admin, f"{DRAFTS}/{draft['id']}")["status"] == status
            assert not read(client, admin, READINESS)["published"]
            assert (
                sorted(
                    read_list(client, chair.auth, f"{path77}/history"),
                    key=lambda row: row["version"],
                )
                == history
            )
            audit = read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
            fde_audit = [row for row in audit if row.get("fde_mcp_token_id") == fde.id]
            assert any(row["action"] == f"mcp.fde.call.{NOTE}.allowed" for row in fde_audit)
            assert {
                row["resource_id"] for row in fde_audit if row["action"] == "mcp.fde.draft.confirm"
            } == {drafts[-1]["id"]}
            assert any(
                row["mcp_token_id"] == enterprise_id
                and row["action"] == f"mcp.call.{ORDERS}.allowed"
                and row.get("fde_mcp_token_id") is None
                for row in audit
            )
            print("AC-06: 企业凭据治理握手和直调 403，治理备注可读回并审计，网页批准后才停止发布")

            fixed_batch = repair_source_records(client, admin, mapping, day(-6), day(-5))
            confirm_delivery(client, chair, (sales, finance), *fixed_batch, day(-1))
            green = read(client, admin, READINESS)
            assert green["status"] == "green" and not green["published"]
            checked(client.put(PUBLICATION, headers=admin, json={"published": True}), 200, 204)

            async def green_read(transport: str) -> None:
                async with mcp_session(transport, origin, enterprise) as session:
                    data = result_data(await session.call_tool(ORDERS, {}))
                    assert {row["sales_order_no"] for row in data["rows"]} == set(orders(visible))
                    assert not data["warnings"]

            asyncio.run(green_read("http-sse"))
            asyncio.run(green_read("stdio"))

            async def governance_stdio() -> None:
                async with fde_session(origin, fde, "stdio") as session:
                    visible_items = (await direct(session, ITEM_LIST))["items"]
                    assert visible_items == read(client, admin, CHECKLISTS)["items"]

            asyncio.run(governance_stdio())
            checked(client.post(f"{MCP_TOKENS}/{enterprise_id}/revoke", headers=admin), 204)
            response = httpx.get(origin + SSE, headers=headers(enterprise), timeout=8)
            checked(response, 401)
            assert read(client, chair.auth, report)["snapshot"] == snapshot
            print("AC-05 green: 同厂新批次与生效口径解除缺口，无黄灯确认即可发布，吊销立即拒绝")
            green_chrome = browser_check(origin, chair, employee, admin_name, [], "green")
            assert all(code in (None, 0) for code in (red_chrome, chrome, green_chrome)), (
                "AC-07 实际浏览器断言未通过，详见三档记录"
            )


def repair_source_records(
    client: TestClient, admin: dict[str, str], mapping: JsonObject, shipped: str, signed: str
) -> tuple[ObjectId, ObjectId]:
    draft = mapping["draft"]
    repaired = {
        "shipments": [
            ("SH-101", "0007", 30, shipped, signed, 25),
            ("SH-102", "0012", 45, shipped, signed, 40),
            ("SH-103", "0019", 55, shipped, signed, 55),
        ],
        "production_allocations": [
            ("AL-01", "WO-01", "0007", 60),
            ("AL-02", "WO-01", "0012", 40),
        ],
    }
    replacements = {}
    batches = {}
    for binding in draft["bindings"]:
        name = binding["object"]
        if name in repaired:
            source = binding["source"]
            sheet = "confirmed_shipments" if name == "shipments" else "confirmed_allocations"
            columns = list(binding["fields"].values())
            # 当前对象列均为同名映射，组装顺序与原台账逐列对应。
            ordered = {
                "shipments": [
                    "shipment_no",
                    "sales_order_no",
                    "shipped_quantity",
                    "shipped_date",
                    "customer_signed_at",
                    "signed_quantity",
                ],
                "production_allocations": [
                    "allocation_no",
                    "work_order_no",
                    "sales_order_no",
                    "allocated_quantity",
                ],
            }[name]
            assert set(columns) == set(ordered)
            batch = land_sheet(client, admin, sheet, ordered, repaired[name])
            batches[name] = batch
            replacements[source["table_name"]] = f"raw_{sheet}"
            source.update(table_name=f"raw_{sheet}", sheet_name=sheet, batch_id=batch)
    for join in draft["joins"]:
        for key in ("from_table", "to_table"):
            join[key] = replacements.get(join[key], join[key])
    return activate(client, admin, draft)["id"], batches["shipments"]
