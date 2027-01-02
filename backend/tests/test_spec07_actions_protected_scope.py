"""AC-01 通知网关凭据换版后的租户和幂等域隔离。"""

import json
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from threading import Thread
from typing import cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.infra.worker_queue import Queue
from app.worker import execute
from tests.test_spec07_actions_protected_http import LoopbackTransport, accepted, step
from tests.test_system_contract import (
    API,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
    assert_status,
    headers,
    login,
)

pytestmark = [pytest.mark.slow, pytest.mark.sqlite_slow]
ROOT = f"{API}/external-actions"
ORIGIN = "https://red60-scope.invalid"
CAPABILITIES = "/makb/capabilities"
NOTIFY = "/makb/notifications/sales"
IDENTITY = {"kind": "webhook", "operation": "gateway_notify", "target_id": "sales"}
FIELDS = {"order_no": "order", "amount": "amount"}
ACTION = "webhook_notify"
ORDER = "HX-SO-CASH-A"
ORIGINAL = "synthetic-scope-original"
ROTATED = "synthetic-scope-rotated"
OTHER_ACCOUNT = "synthetic-scope-other-account"
OTHER_DOMAIN = "synthetic-scope-other-domain"


@dataclass(frozen=True)
class Scope:
    account_id: str
    idempotency_domain: str


FIRST = Scope("tenant-a", "sales-receipts")
SECOND = Scope("tenant-b", "sales-receipts")
OTHER = Scope("tenant-a", "secondary-receipts")


@dataclass
class Gateway:
    bindings: dict[str, Scope] = field(default_factory=lambda: {
        ORIGINAL: FIRST, ROTATED: FIRST, OTHER_ACCOUNT: SECOND, OTHER_DOMAIN: OTHER,
    })
    effects: dict[Scope, dict[str, JsonObject]] = field(
        default_factory=lambda: {scope: {} for scope in (FIRST, SECOND, OTHER)},
    )
    writes: list[tuple[Scope, str]] = field(default_factory=list)
    reads: list[tuple[Scope, str, str]] = field(default_factory=list)
    proofs: list[Scope] = field(default_factory=list)
    rejected_origins: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    proof: str = "bound"
    lose_first_reply: bool = False

    def serve(self, request: BaseHTTPRequestHandler) -> tuple[int, JsonObject] | None:
        value = request.headers.get("Authorization", "")
        scheme, _, token = value.partition(" ")
        if scheme != "Bearer" or (scope := self.bindings.get(token)) is None:
            return 401, {"detail": "测试凭据已撤销或无效"}
        url = urlsplit(request.path)
        if request.command == "GET":
            assert parse_qs(url.query) == {key: [value] for key, value in IDENTITY.items()}
            assert int(request.headers.get("Content-Length", "0")) == 0
            if url.path == CAPABILITIES:
                self.proofs.append(scope)
                if self.proof == "redirect":
                    return 307, {}
                body = {
                    "identity": IDENTITY, "field_map": FIELDS,
                    "can_read_receipt": True, "can_write": True,
                    "unique_external_key": True, "collaboration_only": True,
                }
                if self.proof != "missing":
                    body["credential_scope"] = {
                        "account_id": "" if self.proof == "empty-account" else scope.account_id,
                        "idempotency_domain": (
                            "" if self.proof == "empty-domain" else scope.idempotency_domain
                        ),
                    }
                return 200, body
            base, _, key = url.path.rpartition("/")
            assert base == NOTIFY and key
            effect = self.effects[scope].get(key)
            status = "absent" if effect is None else "accepted"
            self.reads.append((scope, key, status))
            if effect is None:
                return 200, {
                    "identity": IDENTITY, "external_no": key,
                    "status": "absent", "receipt_no": None, "absence_final": True,
                }
            return 200, effect
        assert request.command == "POST" and url.path == NOTIFY and not url.query
        data = json.loads(request.rfile.read(int(request.headers["Content-Length"])))
        key = data["external_no"]
        assert isinstance(key, str) and key == request.headers["Idempotency-Key"]
        assert data["action"] == "gateway_notify"
        assert data["fields"]["order"] == ORDER
        assert Decimal(str(data["fields"]["amount"])) == Decimal(300000)
        self.writes.append((scope, key))
        effect = self.effects[scope].setdefault(key, {
            "identity": IDENTITY, "external_no": key, "status": "accepted",
            "receipt_no": f"{scope.account_id}-{scope.idempotency_domain}-{key}",
            "fields": data["fields"],
        })
        if self.lose_first_reply and len(self.writes) == 1:
            return None
        return 200, effect


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Iterator[Gateway]:
    monkeypatch.setenv("MAKB_EXTERNAL_EVIDENCE_ORIGINS", ORIGIN)
    external = Gateway()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def dispatch(self) -> None:
            try:
                result = external.serve(self)
                if result is None:
                    # 目标已登记业务结果，真实 TCP 在回任何响应头前断开。
                    self.close_connection = True
                    return
                code, body = result
            except (AssertionError, KeyError, TypeError, ValueError) as error:
                external.errors.append(f"{self.command} {self.path.split('?')[0]} {type(error).__name__}")
                code, body = 400, {"detail": "非预期夹具请求"}
            payload = json.dumps(body).encode()
            self.send_response(code)
            if code == 307:
                self.send_header("Location", "https://other-scope.invalid/makb/capabilities")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            with suppress(OSError):
                self.wfile.write(payload)

        do_GET = dispatch
        do_POST = dispatch

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        def route(request: httpx.Request) -> None:
            origin = httpx.URL(ORIGIN)
            if (request.url.scheme, request.url.host, request.url.port) != (
                origin.scheme, origin.host, origin.port,
            ):
                external.rejected_origins.append(request.url.host)
                raise AssertionError("请求越过通知网关原点")
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=server.server_port)

        sync = httpx.HTTPTransport.handle_request
        async_send = httpx.AsyncHTTPTransport.handle_async_request

        def send(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
            route(request)
            return sync(transport, request)

        async def send_async(
            transport: httpx.AsyncHTTPTransport, request: httpx.Request,
        ) -> httpx.Response:
            route(request)
            return await async_send(transport, request)

        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send_async)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield external
        finally:
            server.shutdown()
            worker.join(5)
            assert not worker.is_alive()
            assert not external.errors
            assert not external.rejected_origins


@dataclass(repr=False)
class ScopeCase:
    client: TestClient
    app: FastAPI
    fde: dict[str, str]
    chair: dict[str, str]
    finance: dict[str, str]

    def create(self, token: str = ORIGINAL) -> JsonObject:
        return accepted(self.client.post(
            f"{ROOT}/connectors", headers=self.fde,
            json={
                "code": "red60-notify", "kind": "webhook", "name": "合成通知目标",
                "settings": {"base_url": ORIGIN, "target_id": "sales", "field_map": FIELDS},
                "credentials": {"token": token},
            },
        ), 201)

    def verify(self, item: JsonObject) -> PublicResponse:
        return self.client.post(
            f"{ROOT}/connectors/{item['id']}/verify",
            headers=self.fde, json={"version": item["version"]},
        )

    def detail(self, connector_id: int) -> JsonObject:
        return accepted(self.client.get(f"{ROOT}/connectors/{connector_id}", headers=self.fde), 200)

    def rotate(self, item: JsonObject, token: str) -> JsonObject:
        current = self.detail(item["id"])
        edited = accepted(self.client.put(
            f"{ROOT}/connectors/{item['id']}", headers=self.fde,
            json={
                "version": item["version"], "name": current["name"],
                "settings": current["settings"], "credentials": {"token": token},
            },
        ), 200)
        assert edited["version"] > item["version"]
        assert edited["enabled"] is edited["verified"] is False
        active = accepted(self.verify(edited), 200)
        assert active["enabled"] is active["verified"] is True
        return active

    def submit(self, active: JsonObject) -> JsonObject:
        current = accepted(self.client.get(f"{ROOT}/control", headers=self.chair), 200)
        control = accepted(self.client.put(
            f"{ROOT}/control", headers=self.chair,
            json={"version": current["version"], "mode": "controlled", "halted": False},
        ), 200)
        selected = step(active, ACTION)
        assert_status(self.client.post(
            f"{ROOT}/grants", headers=self.chair,
            json=selected | {
                "object_type": "sales_order", "max_amount": "300000",
                "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
            },
        ), 201)
        run = accepted(self.client.post(
            f"{ROOT}/runs", headers=self.chair,
            json={
                "order_no": ORDER, "idempotency_key": "red60-scope-origin",
                "steps": [selected], "control_version": control["version"],
            },
        ), 202)
        assert run["status"] == "queued"
        return run

    def claim(self) -> None:
        queue = Queue(self.app.state.session_factory, lease_seconds=30)
        claim = queue.claim(kinds=("external_action",))
        assert claim is not None
        execute(self.app, queue, claim)

    def run(self, run_id: int) -> JsonObject:
        return accepted(self.client.get(f"{ROOT}/runs/{run_id}", headers=self.finance), 200)

    def reconcile(self, run: JsonObject, action: str = "check") -> PublicResponse:
        return self.client.post(
            f"{ROOT}/runs/{run['id']}/steps/{run['steps'][0]['id']}/reconcile",
            headers=self.finance, json={"version": run["version"], "action": action},
        )

    def approve(self, proposal: int) -> PublicResponse:
        endpoint = f"{API}/harness/proposals/{proposal}"
        card = accepted(self.client.get(endpoint, headers=self.chair), 200)
        return self.client.post(
            f"{endpoint}/decisions", headers=self.chair,
            json={"action": "approve", "version": card["version"], "fact_version": card["fact_version"]},
        )


@pytest.fixture
def scope_case(
    gateway: Gateway, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ScopeCase]:
    # 同一工作空间的任务共用一个执行槽位。通知轮换无需识别沙箱附件，
    # 关闭内置识别和索引，让用例在指定时点通过真实队列领取外部动作。
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        app = cast(FastAPI, client.app)
        app.state.external_transport = LoopbackTransport()
        admin = admin_token(client, isolated_env)
        password = token_urlsafe(24)
        demo = accepted(client.post(
            f"{API}/workspaces/sandbox/otc", headers=headers(admin),
            json={
                "code": "red60-scope",
                "initial_passwords": {"chair": password, "finance-clerk": password},
            },
        ), 201)
        site = demo["workspace"]["id"]
        accounts = {row["role"]: row for row in demo["accounts"]}
        chair = login(client, accounts["老板"]["username"], password)
        finance = login(client, accounts["财务专员"]["username"], password)
        assert gateway.writes == []
        yield ScopeCase(
            client, app, headers(admin, site),
            headers(chair["access_token"], site), headers(finance["access_token"], site),
        )


def await_receipt(case: ScopeCase, gateway: Gateway) -> tuple[JsonObject, JsonObject, str]:
    active = accepted(case.verify(case.create()), 200)
    assert active["enabled"] is active["verified"] is True
    gateway.lose_first_reply = True
    queued = case.submit(active)
    case.claim()
    run = case.run(queued["id"])
    (current,) = run["steps"]
    assert run["status"] == "compensation" and current["status"] == "unknown"
    assert current["receipt_no"] is None and not current["can_retry"]
    key = current["external_no"]
    assert gateway.writes == [(FIRST, key)]
    assert set(gateway.effects[FIRST]) == {key}
    return active, run, key


@pytest.mark.parametrize("proof", ["missing", "empty-account", "empty-domain", "redirect"])
def test_ac01_notification_without_bound_scope_cannot_enable(
    scope_case: ScopeCase, gateway: Gateway, proof: str,
) -> None:
    item = scope_case.create()
    gateway.proof = proof
    denied = scope_case.verify(item)
    assert gateway.proofs == [FIRST]
    assert gateway.writes == []
    assert_status(denied, 409)
    detail = scope_case.detail(item["id"])
    assert detail["verified"] is detail["enabled"] is False


@pytest.mark.parametrize("change", ["missing-scope", "different-scope"])
def test_ac01_notification_first_dispatch_rechecks_verified_scope(
    scope_case: ScopeCase, gateway: Gateway, change: str,
) -> None:
    active = accepted(scope_case.verify(scope_case.create()), 200)
    queued = scope_case.submit(active)
    proof_count = len(gateway.proofs)
    if change == "missing-scope":
        gateway.proof = "missing"
    else:
        gateway.bindings[ORIGINAL] = SECOND
    scope_case.claim()
    assert len(gateway.proofs) > proof_count
    assert gateway.writes == []
    run = scope_case.run(queued["id"])
    assert run["status"] == "stop"
    assert run["steps"][0]["status"] == "pending" and run["steps"][0]["receipt_no"] is None


@pytest.mark.parametrize(
    ("token", "alternate"),
    [(OTHER_ACCOUNT, SECOND), (OTHER_DOMAIN, OTHER)],
    ids=["other-account", "other-idempotency-domain"],
)
def test_ac01_other_scope_absence_cannot_resend_original_notification(
    scope_case: ScopeCase, gateway: Gateway, token: str, alternate: Scope,
) -> None:
    active, run, key = await_receipt(scope_case, gateway)
    original = gateway.effects[FIRST][key].copy()
    replacement = scope_case.rotate(active, token)
    del gateway.bindings[ORIGINAL]
    with httpx.Client(trust_env=False) as client:
        absent = client.get(
            f"{ORIGIN}{NOTIFY}/{key}", params=IDENTITY, headers={"Authorization": f"Bearer {token}"},
        )
    assert absent.status_code == 200
    assert absent.json() == {
        "identity": IDENTITY, "external_no": key, "status": "absent",
        "receipt_no": None, "absence_final": True,
    }
    assert gateway.reads[-1] == (alternate, key, "absent")

    assert_status(scope_case.reconcile(run), 200, 409)
    checked = scope_case.run(run["id"])
    recovery = scope_case.client.post(
        f"{ROOT}/runs/{run['id']}/recover", headers=scope_case.chair,
        json={"version": checked["version"], "steps": [step(replacement, ACTION)]},
    )
    if recovery.status_code == 202:
        # 探到越界重拍板时继续走真实批准和补办，观测远端是否产生第二份效果。
        pending = recovery.json()
        approval = scope_case.approve(pending["proposal_id"])
        assert_status(approval, 200, 409)
        if approval.status_code == 200:
            reopened = scope_case.run(run["id"])
            assert_status(scope_case.reconcile(reopened), 200, 409)
    current = scope_case.run(run["id"])
    assert_status(scope_case.reconcile(current, "retry"), 200, 409)

    assert gateway.effects[FIRST] == {key: original}
    assert gateway.effects[alternate] == {}, (
        f"旧外部号被补发到 {alternate.account_id}/{alternate.idempotency_domain}"
    )
    assert gateway.writes == [(FIRST, key)]
    assert_status(recovery, 409)
    assert not checked["can_recover"] and not checked["steps"][0]["can_retry"]
    final = scope_case.run(run["id"])
    assert final["status"] == "compensation" and final["steps"][0]["status"] == "unknown"
    assert final["steps"][0]["external_no"] == key and final["steps"][0]["receipt_no"] is None


def test_ac01_same_scope_rotation_can_confirm_original_notification(
    scope_case: ScopeCase, gateway: Gateway,
) -> None:
    active, run, key = await_receipt(scope_case, gateway)
    original = gateway.effects[FIRST][key].copy()
    scope_case.rotate(active, ROTATED)
    del gateway.bindings[ORIGINAL]
    assert_status(scope_case.reconcile(run), 200)
    settled = scope_case.run(run["id"])
    assert settled["status"] == "completed"
    (done,) = settled["steps"]
    assert (done["status"], done["external_no"], done["receipt_no"]) == (
        "succeeded", key, original["receipt_no"],
    )
    assert gateway.reads[-1] == (FIRST, key, "accepted")
    assert_status(scope_case.reconcile(settled, "retry"), 409)
    assert gateway.writes == [(FIRST, key)]
    assert gateway.effects == {FIRST: {key: original}, SECOND: {}, OTHER: {}}


def test_ac01_same_scope_rotation_without_fresh_proof_cannot_settle_old_run(
    scope_case: ScopeCase, gateway: Gateway,
) -> None:
    active, run, key = await_receipt(scope_case, gateway)
    original = gateway.effects[FIRST][key].copy()
    scope_case.rotate(active, ROTATED)
    del gateway.bindings[ORIGINAL]
    gateway.proof = "missing"
    assert_status(scope_case.reconcile(run), 200, 409)
    checked = scope_case.run(run["id"])
    assert checked["status"] == "compensation"
    assert checked["steps"][0]["status"] == "unknown"
    assert not checked["steps"][0]["can_retry"] and not checked["can_recover"]
    assert_status(scope_case.reconcile(checked, "retry"), 200, 409)
    assert gateway.writes == [(FIRST, key)]
    assert gateway.effects == {FIRST: {key: original}, SECOND: {}, OTHER: {}}
