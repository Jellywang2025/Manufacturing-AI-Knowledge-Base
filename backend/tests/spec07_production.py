"""隔离四容器华兴同案验收。仅显式运行，外部应答与安装版 Chrome 由运行环境提供。"""

import asyncio
import json
import os
import secrets
import subprocess
from datetime import date, timedelta
from decimal import Decimal
from math import ceil
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from httpx import Client
from test_mcp_enterprise_contract import PUBLICATION, READ_TOOLS, mcp_session, result_data
from test_otc_sandbox import (
    activate_ruling,
    assert_case_export,
    assert_sandbox_scans_ready,
    assert_signed_delivery_exports,
    correct_scan_amount,
    has_formal_amount,
    observe_answer,
    repair_signoff,
)
from test_spec07_huaxing import QUESTION
from test_system_contract import API, MCP_TOKENS, assert_status, headers, mcp_token_payload

Auth = dict[str, str]
Case = dict[str, Any]
FRONTEND = Path(__file__).resolve().parents[2] / "frontend" / "tests" / "spec07-journey.mjs"


def login(client: Client, username: str, password: str) -> Case:
    response = client.post(f"{API}/auth/login", json={"username": username, "password": password})
    assert_status(response, 200)
    return response.json()


def sign_in_admin(client: Client) -> str:
    username = os.environ["MAKB_07_FDE"]
    initial = os.environ["MAKB_07_INITIAL"]
    password = os.environ["MAKB_07_OPERATOR"]
    if os.environ.get("MAKB_07_BOOTSTRAP") == "1":
        first = login(client, username, initial)
        assert first["must_change_password"]
        response = client.post(f"{API}/auth/change-password", headers=headers(first["access_token"]),
                               json={"old_password": initial, "new_password": password})
        assert_status(response, 204)
    admin = login(client, username, password)
    assert not admin["must_change_password"]
    return admin["access_token"]


def read(client: Client, auth: Auth, path: str) -> Any:
    response = client.get(f"{API}{path}", headers=auth)
    assert_status(response, 200)
    return response.json()


def check_published_margin(client: Client, fde: Auth, chair: Auth, user: int, gate: Case) -> None:
    assert gate["status"] == "yellow" and not gate["published"]
    params = {"order_no": "SO-001", "basis": "contract"}
    web = client.post(f"{API}/margin/query", headers=chair, json=params)
    assert_status(web, 200)

    async def compare(secret: str) -> None:
        async with mcp_session("http-sse", os.environ["MAKB_07_URL"].rstrip("/"), secret) as session:
            names = {item.name for item in (await session.list_tools()).tools}
            assert names == READ_TOOLS | {"query_margin", "draft_stop", "explore_business"}
            margin = await session.call_tool("query_margin", params)
            assert result_data(margin) == web.json()
            assert "missing_receipt_date" in str(margin.content)

    publication = {"published": True, "confirm_warnings": True, "warning_revision": gate["warning_revision"]}
    assert_status(client.put(PUBLICATION, headers=fde, json=publication), 204)
    try:
        issued = client.post(MCP_TOKENS, headers=fde, json=mcp_token_payload(user))
        assert_status(issued, 201)
        credential = issued.json()
        try:
            asyncio.run(compare(credential["plain_token"]))
        finally:
            assert_status(client.post(f"{MCP_TOKENS}/{credential['id']}/revoke", headers=fde), 200, 204)
    finally:
        assert_status(client.put(PUBLICATION, headers=fde, json={"published": False}), 204)


def settlement(client: Client, chair: Auth, finance: Auth, before: Case, day: date) -> None:
    contract = next(row for row in before["receivables"] if row["contract_no"] == "HX-HT001")
    assert Decimal(before["kpis"]["insufficient_evidence_amount"]) == 1_200_000
    path = f"/analysis/overview/receivables/{contract['id']}/supplement"
    response = client.put(f"{API}{path}", headers=finance, json={
        "due_date": (day - timedelta(days=15)).isoformat(),
        "explanation": "确认按验收后30天付款，核对客户实际签收日。", "payment_node": "验收后30天",
    })
    assert_status(response, 204)
    after = read(client, chair, "/analysis/overview")["kpis"]
    assert Decimal(after["confirmed_overdue_amount"]) == Decimal("1380000.01")
    assert Decimal(after["insufficient_evidence_amount"]) == 0
    assert read(client, chair, f"{path}/history")[0]["version"] == 1


def documents(client: Client, seed: Case, chair: Auth, finance: Auth, sales: Auth, commerce: Auth) -> int:
    space = seed["knowledge_space_id"]
    red, price = (seed["document_ids"][name] for name in ("red_seal", "price"))
    private = f"{API}/knowledge/documents/{price}"
    assert_status(client.get(private, headers=commerce), 200)
    for actor in (sales, commerce):
        assert_status(client.get(f"{private}/preview", headers=actor), 403, 404)
    assert_sandbox_scans_ready(client, chair, (red, price))
    refusal = observe_answer(client, sales, space, "HX-HT002 保密结算底价是多少？")
    assert refusal["citations"] == []
    assert not has_formal_amount(client, finance, f"{API}/knowledge/documents/{red}", "780000")
    correct_scan_amount(client, finance, space, red, "780000")
    previous = observe_answer(client, chair, space, "HX-HT001 合同总金额是多少？")
    assert any(row["document_id"] == red and row["evidence_id"] and row["page_no"] == 1 and row["bbox"]
               for row in previous["citations"])
    correct_scan_amount(client, finance, space, red, "180000")
    revised = read(client, chair, f"/knowledge/spaces/{space}/questions/{previous['id']}")
    assert revised["answer"] == previous["answer"]
    assert any(row["document_id"] == red and row.get("corrected") and row["bbox"]
               and str(row["replacement"]["value"]) == "180000" for row in revised["citations"])
    return previous["id"]


def browser(seed: Case, token: str, folder: Path) -> Case:
    # 凭据仅经本机匿名管道输入，避免进入参数、日志与回执。
    payload = {"workspace": seed["workspace"]["id"], "token": token, "question": QUESTION,
               "space": seed["knowledge_space_id"], "terms": seed["document_ids"]["penalty"]}
    proc = subprocess.run(["node", str(FRONTEND), str(folder)], encoding="utf-8",
                          input=json.dumps(payload), stdout=subprocess.PIPE,
                          timeout=100, check=True)
    return json.loads(proc.stdout)


def cold_pages(folder: Path, workspace: int, chair: str, admin: str, samples: int) -> Case:
    payload = {"workspace": workspace, "chair": chair, "fde": admin, "samples": samples}
    result = subprocess.run(
        ["node", str(FRONTEND.with_name("spec07-cold.mjs")), str(folder)],
        encoding="utf-8", input=json.dumps(payload), stdout=subprocess.PIPE,
        timeout=100 * samples, check=True,
    )
    return json.loads(result.stdout)


def journey(client: Client, admin: str, folder: Path, record: Case) -> None:
    code = f"hx07-{secrets.token_hex(5)}"
    created = client.post(f"{API}/workspaces/sandbox/otc", headers=headers(admin), json={"code": code})
    started = perf_counter()
    assert_status(created, 201)
    seed = created.json()
    workspace = seed["workspace"]["id"]
    record.update(workspace=workspace, code=code)
    day = date.fromisoformat(seed["business_date"])
    accounts = {row["role"]: row for row in seed["accounts"]}

    def actor(role: str) -> str:
        account = accounts[role]
        return login(client, account["username"], account["initial_password"])["access_token"]

    def mark(step: str) -> None:
        record[step] = round(perf_counter() - started, 4)
        print(workspace, step, record[step], flush=True)

    token = actor("老板")
    chair, fde = headers(token, workspace), headers(admin, workspace)
    finance, sales, commerce, director = (headers(actor(role), workspace) for role in (
        "财务专员", "销售专员", "商务专员", "销售总监",
    ))
    details = read(client, chair, "/analysis/overview")
    assert Decimal(details["kpis"]["unallocated_production_quantity"]) == 10
    assert any(row["sales_order_no"] == "SO-002" and row["labels"] == ["缺签收凭据"] for row in details["orders"])
    scoped = read(client, sales, "/analysis/overview")
    assert not scoped["work_orders"] and Decimal(scoped["kpis"]["unallocated_production_quantity"]) == 0
    mark("C")
    status = read(client, fde, "/services/mcp/readiness")
    assert status["status"] == "yellow"
    assert any(w["code"] == "missing_receipt_date" and "HX-SH002" in w["message"] for w in status["warnings"])
    check_published_margin(client, fde, chair, accounts["老板"]["user_id"], status)
    settlement(client, chair, finance, details, day)
    drafts = read(client, fde, f"/workspaces/{workspace}/history?category=governance_drafts")
    assert {row["status"] for row in drafts["items"]} == {"PENDING", "CONFIRMED", "REJECTED"}
    mark("F")
    repair_signoff(client, sales, fde, day)
    status = read(client, fde, "/services/mcp/readiness")
    assert status["status"] == "yellow"
    warnings = {item["code"]: item["message"] for item in status["warnings"]}
    assert "MO-088" in warnings["missing_production_allocation"]
    assert "未结案" in warnings["missing_receipt_date"] and "HX-SH002" not in warnings["missing_receipt_date"]
    mark("B")
    activate_ruling(client, chair, seed["ruling_card_id"], day)
    report = assert_case_export(client, chair, day)
    assert_signed_delivery_exports(client, chair, report, day - timedelta(days=10))
    mark("A")
    assert_status(client.post(f"{report}/share", headers=chair, json={
        "user_ids": [accounts["销售总监"]["user_id"]], "department_ids": [], "acknowledge_restricted": True,
    }), 204)
    assert_status(client.get(report, headers=director), 200)
    assert_status(client.delete(f"{report}/shares?confirm=true", headers=chair), 204)
    assert_status(client.get(report, headers=director), 403)
    record["corrected_question"] = documents(client, seed, chair, finance, sales, commerce)
    mark("DE")
    evidence = browser(seed, token, folder)
    record["browser"] = evidence
    proposal = evidence["proposal"]
    assert evidence["workspace"] == workspace and evidence["approved"]
    audit = read(client, fde, "/system/audit-logs?action=harness.decision.approve")
    assert len([event for event in audit if str(event["resource_id"]) == str(proposal)
                and event["user_id"] == accounts["老板"]["user_id"]]) == 1
    mark("G")
    # 多页面冷态另计，绝不计入同案旅程的业务耗时。
    if record["mode"] == "sample":
        assert record["G"] <= 240
    if record["index"] == 1:
        record["cold"] = cold_pages(folder, workspace, token, admin, 1 if record["mode"] == "smoke" else 20)


def test_production_journeys() -> None:
    url = os.environ["MAKB_07_URL"]
    endpoint = urlsplit(url)
    assert endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1" and endpoint.port
    assert not (endpoint.username or endpoint.password or endpoint.query or endpoint.fragment)
    assert endpoint.path in ("", "/")
    path = Path(os.environ["MAKB_07_ARTIFACTS"])
    path.mkdir(parents=True, exist_ok=False)
    mode = os.environ["MAKB_07_MODE"]
    assert mode in {"smoke", "sample"}
    times: list[float] = []
    with Client(base_url=url, timeout=65, trust_env=False) as client:
        assert_status(client.get(f"{API}/health"), 200)
        admin = sign_in_admin(client)
        for index in range(1 if mode == "smoke" else 20):
            folder = path / str(index + 1)
            folder.mkdir()
            record: Case = {"mode": mode, "index": index + 1, "passed": False}
            try:
                journey(client, admin, folder, record)
                times.append(record["G"])
                record["passed"] = True
            finally:
                (folder / "journey.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    if mode == "sample":
        assert len(times) == 20
        p95, p99 = (sorted(times)[ceil(q * len(times)) - 1] for q in (0.95, 0.99))
        print(f"华兴七故事 n=20 p95={p95} p99={p99} max={max(times)}")
        assert p95 <= 180 and p99 <= 210
