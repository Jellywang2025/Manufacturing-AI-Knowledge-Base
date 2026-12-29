"""AC-02 正式 Chrome 旅程及指定负载。运行态由工作空间连接和生产前端路径确定。"""

import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from shutil import which
from subprocess import run
from threading import Thread
from time import monotonic, sleep
from typing import Protocol

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Client as HttpClient
from sqlalchemy.orm import Session, sessionmaker

from app.infra.raw_warehouse import RawWorkspace
from app.modules.ingestion.models import IngestionBatch
from app.modules.system.models import Workspace, utc_now
from tests.knowledge_qa_support import qa_database
from tests.test_system_contract import (
    API,
    CHANGED_PASSWORD,
    OpenClient,
    admin_token,
    assert_status,
    headers,
    login,
)

OBJECTS = f"{API}/ontology/objects"
METRICS = f"{API}/ontology/metrics"
BROWSER = Path(__file__).resolve().parents[2] / "frontend" / "tests" / "ontology-ac02-chrome.mjs"
type BrowserClient = TestClient | HttpClient


class HttpResult(Protocol):
    @property
    def status_code(self) -> int: ...


def require_status(response: HttpResult, expected: int) -> None:
    assert response.status_code == expected, f"HTTP {response.status_code}，预期 {expected}"


@contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.05)
            assert server.started, "工作台 HTTP 实例未在时限内启动"
            yield origin
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "工作台 HTTP 实例未在时限内退出"


def load_graph(client: BrowserClient, auth: dict[str, str]) -> None:
    baseline = client.get(f"{OBJECTS}/graph", headers=auth)
    require_status(baseline, 200)
    remaining = 100 - len(baseline.json()["objects"])
    assert remaining >= 4, "负载准备需要尚未装载本轮对象的华兴验收空间"
    rows = []
    for index in range(remaining):
        form = {"code": f"load_object_{index}", "name": f"质检工序 {index + 1}", "fields": []}
        created = client.post(OBJECTS, headers=auth, json=form)
        require_status(created, 201)
        rows.append(created.json())
    edges = 200 - sum(len(row["relations"]) for row in baseline.json()["objects"])
    for index, obj in enumerate(rows):
        slots, extra = divmod(edges, remaining)
        relations = [
            {"code": f"next_{offset}", "name": f"工序关联 {offset}", "target": rows[(index + offset) % remaining]["code"]}
            for offset in range(1, slots + (1 if index < extra else 0) + 1)
        ]
        edited = client.put(f"{OBJECTS}/{obj['id']}", headers=auth, json={
            "name": obj["name"], "fields": [], "version": obj["version"], "relations": relations,
        })
        require_status(edited, 200)
    graph = client.get(f"{OBJECTS}/graph", headers=auth).json()["objects"]
    assert len(graph) == 100 and sum(len(row["relations"]) for row in graph) == 200


def metric_facts(kind: str, count: int, today: date) -> Iterator[tuple[tuple[str, ...], str]]:
    for index in range(count):
        day = (today - timedelta(days=index % 28)).isoformat()
        number = f"HX-AC02-{kind}-{index:06}"
        if kind == "shipments":
            yield (number, "HX-AC02-SO-BENCH", day, "2", day, "1"), number
        else:
            yield (number, "HX-HT001" if kind == "payments" else "HX-C01", day,
                   "300.01" if kind == "contracts" else "200.01"), number


def load_facts(factory: sessionmaker[Session], workspace_id: int, today: date) -> dict[str, int]:
    columns = {
        "shipments": ("shipment_no", "sales_order_no", "shipped_date", "shipped_quantity", "customer_signed_at", "signed_quantity"),
        "contracts": ("contract_no", "customer_no", "signed_date", "contract_amount"),
        "payments": ("payment_no", "contract_no", "payment_date", "payment_amount"),
    }
    batches = {}
    with factory.begin() as db:
        warehouse = RawWorkspace(db.connection(), workspace_id)
        for kind, names in columns.items():
            count = 100_000 if kind == "shipments" else 50_000
            at = utc_now()
            batch = IngestionBatch(
                workspace_id=workspace_id, source_system="华兴指标验收批次", target_table=f"raw_{kind}",
                row_count=count, status="completed", created_at=at,
            )
            db.add(batch)
            db.flush()

            warehouse.land(batch.target_table, names, batch.id, batch.source_system, at, metric_facts(kind, count, today))
            batches[kind] = batch.id
    return batches


def prepare_ac02_performance(
    client: BrowserClient, *, admin_headers: dict[str, str], signer_headers: dict[str, str],
    factory: sessionmaker[Session], workspace_id: int, workspace_code: str, business_date: date,
    signer_id: int,
) -> dict[str, int]:
    """在现存华兴验收空间准备图和落仓负载，返回三张真实签字卡编号。"""
    profile = client.get(f"{API}/auth/me", headers=signer_headers)
    require_status(profile, 200)
    assert (profile.json()["workspace_id"], profile.json()["user_id"]) == (workspace_id, signer_id)
    assert profile.json()["data_scope"] == "ALL"
    with factory() as db:
        workspace = db.get(Workspace, workspace_id)
        assert workspace and workspace.code == workspace_code
    assert admin_headers.get("X-Workspace-Id") == str(workspace_id)
    choices = client.get(f"{METRICS}/options", headers=admin_headers)
    require_status(choices, 200)
    depts = {department["name"]: department["id"] for department in choices.json()["departments"]}
    assert signer_id in {owner["id"] for owner in choices.json()["owners"]}
    load_graph(client, admin_headers)
    batches = load_facts(factory, workspace_id, business_date)
    cards = {}
    for code, name, source, candidates in (
        ("delivered_quantity", "负载交付数量", "shipments", ("shipped_quantity", "signed_quantity")),
        ("contract_value", "负载签约额", "contracts", ("signed_amount", "positive_signed_amount")),
        ("net_receipts", "负载净回款额", "payments", ("net_amount", "positive_receipts")),
    ):
        created = client.post(METRICS, headers=admin_headers, json={
            "metric_code": code, "name": name, "batch_id": batches[source], "owner_user_id": signer_id,
            "positions": [{"candidate": candidate, "department_id": depts[department]}
                          for candidate, department in zip(candidates, ("销售部", "财务部"), strict=True)],
        })
        require_status(created, 201)
        card_id = created.json()["id"]
        signed = client.post(f"{METRICS}/{card_id}/versions", headers=signer_headers, json={
            "candidate": candidates[0], "effective_on": (business_date - timedelta(days=90)).isoformat(),
            "expected_version": 0,
        })
        require_status(signed, 201)
        cards[code] = card_id
    return cards


def prepare_ocr_edges(
    client: TestClient, admin: dict[str, str], chair_auth: dict[str, str], finance_auth: dict[str, str],
    owner_id: int, today: date,
) -> dict[str, str]:
    load_graph(client, admin)
    options = client.get(f"{METRICS}/options", headers=admin)
    assert_status(options, 200)
    departments = {row["name"]: row["id"] for row in options.json()["departments"]}
    for index in range(20):
        card = client.post(METRICS, headers=admin, json={
            "metric_code": "contract_value", "name": f"独立对照候选 {index + 1:02}", "owner_user_id": owner_id,
            "positions": [{"candidate": candidate, "department_id": departments[department]}
                          for candidate, department in (("signed_amount", "销售部"), ("positive_signed_amount", "财务部"))],
        })
        assert_status(card, 201)
        assert_status(client.post(f"{METRICS}/{card.json()['id']}/versions", headers=chair_auth, json={
            "candidate": "signed_amount", "effective_on": (today - timedelta(days=80)).isoformat(), "expected_version": 0,
        }), 201)
    objects = client.get(f"{API}/ontology/forms", headers=finance_auth)
    assert_status(objects, 200)
    invoice = next(row for row in objects.json() if row["code"] == "invoice_check")
    entry = client.post(f"{API}/ontology/forms/{invoice['id']}/entries", headers=finance_auth, json={
        "object_version": invoice["version"], "values": {
            "invoice_number": "HX-FOCUS-VERIFY", "verified_amount": "10.01", "checked_on": today.isoformat(), "result": "一致",
        },
    })
    assert_status(entry, 201)
    return {"MAKB_AC02_FORM_ID": str(invoice["id"]), "MAKB_AC02_TARGET_DEPT": str(departments["销售部"])}


@pytest.mark.slow
def test_ac02_chrome(open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    mode = os.environ.get("MAKB_AC02_MODE")
    if mode is None:
        pytest.skip("普通模式未请求 AC-02 正式 Chrome")
    assert mode in {"chrome", "metric-resume", "performance", "load-check", "ocr-edges"}
    assert os.environ.get("MAKB_QA_TEST_POSTGRES_URL"), "正式 Chrome 需要 PostgreSQL"
    node = None
    if mode != "load-check":
        for key in ("MAKB_E2E_CHROME", "MAKB_E2E_PLAYWRIGHT", "MAKB_E2E_ARTIFACTS", "FRONTEND_DIST_DIR"):
            assert os.environ.get(key), f"正式 Chrome 缺少 {key}"
        assert Path(os.environ["FRONTEND_DIST_DIR"], "index.html").is_file(), "需要本轮生产构建"
        node = which("node")
        assert node is not None
    with qa_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        with open_client() as client:
            app = client.app
            assert isinstance(app, FastAPI)
            token = admin_token(client, isolated_env)
            created = client.post(f"{API}/workspaces/sandbox/otc", headers=headers(token), json={"code": "hx-ac02"})
            assert_status(created, 201)
            sandbox = created.json()
            workspace_id = sandbox["workspace"]["id"]
            auth = headers(token, workspace_id)
            users = {account["role"]: account for account in sandbox["accounts"]}
            chair = users["老板"]
            finance = users["财务专员"]
            director = users["财务总监"]
            today = date.fromisoformat(sandbox["business_date"])
            if mode in {"performance", "load-check"}:
                chair_token = login(client, chair["username"], chair["initial_password"])["access_token"]
                cards = prepare_ac02_performance(
                    client, admin_headers=auth, signer_headers=headers(chair_token, workspace_id),
                    factory=app.state.session_factory, workspace_id=workspace_id,
                    workspace_code=sandbox["workspace"]["code"], business_date=today, signer_id=chair["user_id"],
                )
                if mode == "load-check":
                    assert len(cards) == 3
                    for codes, totals in ((["delivered_quantity"], [200_000]),
                                          (["contract_value", "net_receipts"], [15_000_500, 10_000_500])):
                        reply = client.post(f"{METRICS}/series", headers=auth, json={
                            "card_ids": [cards[code] for code in codes],
                            "start_on": (today - timedelta(days=28)).isoformat(), "end_on": today.isoformat(),
                        })
                        assert_status(reply, 200)
                        assert [sum(Decimal(point["value"]) for point in series["points"])
                                for series in reply.json()] == totals
                    return
            credentials = {
                "MAKB_AC02_ADMIN": isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"], "MAKB_AC02_ADMIN_PASSWORD": CHANGED_PASSWORD,
                "MAKB_AC02_CHAIR": chair["username"], "MAKB_AC02_CHAIR_PASSWORD": chair["initial_password"],
                "MAKB_AC02_FINANCE": finance["username"], "MAKB_AC02_FINANCE_PASSWORD": finance["initial_password"],
                "MAKB_AC02_DIRECTOR": director["username"], "MAKB_AC02_DIRECTOR_PASSWORD": director["initial_password"],
                "MAKB_AC02_WORKSPACE": sandbox["workspace"]["name"],
                "MAKB_AC02_WORKSPACE_ID": str(workspace_id),
            }
            if mode == "ocr-edges":
                chair_auth = headers(login(client, chair["username"], chair["initial_password"])["access_token"], workspace_id)
                finance_auth = headers(login(client, finance["username"], finance["initial_password"])["access_token"], workspace_id)
                credentials.update(prepare_ocr_edges(client, auth, chair_auth, finance_auth, chair["user_id"], today))
            assert node is not None
            with serve(app) as origin:
                result = run([node, str(BROWSER)], env={**os.environ, **credentials, "MAKB_AC02_ORIGIN": origin},
                             timeout=1200, check=False)
                assert result.returncode == 0, f"正式 Chrome 退出 {result.returncode}"
