from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import dumps, loads
from secrets import token_urlsafe
from threading import Event, Thread
from time import perf_counter
from typing import cast

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import SecretStr
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import QueuePool
from starlette.requests import Request
from test_analytics_playbook_contract import COLLECTION, RUNS, PlaybookCase
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_contract_link_transfer_contract import contract_records
from test_knowledge_library_contract import document_url
from test_knowledge_upload_atomicity import short_upload_session

from app.core.config import Settings
from app.core.policy import get_permission_context
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelInvocation, ModelUnavailable
from app.modules.analytics import playbook_service
from app.modules.analytics.playbook_evidence import ModelContractBasis
from app.modules.analytics.playbook_service import (
    AnalysisResult,
    DocumentEvidence,
    analyze_otc,
    calculate_otc_facts,
)
from app.modules.analytics.report_models import AnalysisRun
from app.modules.knowledge.models import Document
from app.modules.system.models import User, Workspace
from tests.test_04b_qa_security_contract import assert_status
from tests.test_system_contract import API, MODEL_SETTINGS, OpenClient


def test_gateway_holds_the_guard_only_across_the_real_http_body(
    isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    headers_written = Event()
    released = Event()
    expired = False
    expire_during_connection = False
    config_changed = False
    header_released = Event()
    bodies: list[bytes] = []
    received = Event()
    handle = httpx.AsyncHTTPTransport.handle_async_request

    async def transport(client: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        check = request.extensions["trace"]

        async def trace(event, info):
            nonlocal expired
            await check(event, info)
            if event == "http11.send_request_headers.complete":
                if expire_during_connection:
                    expired = True
                headers_written.set()

        request.extensions["trace"] = trace
        return await handle(client, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            bodies.append(body)
            received.set()
            if body and released.wait(5):
                data = dumps({"choices": [{"message": {"content": "已核对"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    @contextmanager
    def authorize_headers() -> Iterator[None]:
        if config_changed:
            raise HTTPException(409, "模型配置已变化")
        try:
            yield
        finally:
            header_released.set()

    @contextmanager
    def authorize() -> Iterator[None]:
        assert headers_written.is_set()
        assert header_released.is_set()
        if expired:
            raise HTTPException(401, "授权已到期")
        try:
            yield
        finally:
            released.set()

    gateway = ModelGateway(Settings(
        database_url=SecretStr(isolated_env["DATABASE_URL"]),
        app_secret_encryption_key=SecretStr(isolated_env["APP_SECRET_ENCRYPTION_KEY"]),
        llm_mock_mode=False,
    ))
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        config = ModelConfig(
            base_url=f"http://127.0.0.1:{server.server_port}/v1", model_name="synthetic",
            api_key=SecretStr("mock-service-header"),
        )
        try:
            assert gateway.answer(
                config, "合成问题", "合成正文", authorize=authorize_headers, authorize_body=authorize
            ) == "已核对"
            assert received.is_set() and bodies[0]
            expire_during_connection = True
            headers_written.clear()
            received.clear()
            with pytest.raises(HTTPException, match="授权已到期"):
                gateway.answer(
                    config, "合成问题", "不可发送", authorize=authorize_headers, authorize_body=authorize
                )
            assert received.wait(5) and bodies[1] == b""

            @contextmanager
            def unified_authority() -> Iterator[None]:
                if expired:
                    raise HTTPException(401, "授权已到期")
                with authorize_headers():
                    yield

            expired = False
            headers_written.clear()
            received.clear()
            with pytest.raises(HTTPException, match="授权已到期"):
                gateway.answer(config, "合成问题", "不可发送", authorize=unified_authority)
            assert received.wait(5) and bodies[2] == b""
            config_changed = True
            headers_written.clear()
            received.clear()
            for body_guard in (None, authorize):
                with pytest.raises(HTTPException, match="模型配置已变化"):
                    gateway.answer(
                        config, "合成问题", "不可发送", authorize=authorize_headers, authorize_body=body_guard
                    )
                assert not headers_written.is_set() and not received.is_set()
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_gateway_discards_late_body_authorization_and_releases_its_resources(
    open_client: OpenClient, isolated_env: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    entered = Event()
    authorized = Event()
    guard_exited = Event()
    socket_finished = Event()
    observations_committed = Event()
    bodies: list[bytes] = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            bodies.append(body)
            if not body:
                socket_finished.set()
                return
            data = dumps({"choices": [{"message": {"content": "已核对"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with open_client() as client, ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        app = client.app
        assert isinstance(app, FastAPI)
        factory = app.state.session_factory
        engine = factory.kw["bind"]
        assert isinstance(engine.pool, QueuePool)
        commits = 0

        @event.listens_for(factory, "after_commit")
        def record_observation_commit(_session) -> None:
            nonlocal commits
            commits += 1
            if commits == 3:
                observations_committed.set()

        @contextmanager
        def authorize_body() -> Iterator[None]:
            with factory() as db:
                db.execute(text("SELECT 1"))
                entered.set()
                assert authorized.wait(27)
                yield
            guard_exited.set()

        gateway = ModelGateway(Settings(
            database_url=SecretStr(isolated_env["DATABASE_URL"]),
            app_secret_encryption_key=SecretStr(isolated_env["APP_SECRET_ENCRYPTION_KEY"]),
            llm_mock_mode=False,
        ), factory)
        config = ModelConfig(
            base_url=f"http://127.0.0.1:{server.server_port}/v1", model_name="synthetic"
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with ThreadPoolExecutor(max_workers=1) as callers:
                started = perf_counter()
                answer = callers.submit(
                    gateway.answer, config, "合成问题", "合成正文", authorize_body=authorize_body
                )
                try:
                    assert entered.wait(5) and engine.pool.checkedout() == 1
                    with pytest.raises(ModelUnavailable):
                        answer.result(24)
                    elapsed = perf_counter() - started
                    assert 19 <= elapsed < 24
                    assert socket_finished.wait(3) and bodies == [b""]
                    assert not guard_exited.is_set()
                    for _ in range(2):
                        assert gateway.answer(config, "合成问题", "合成正文") == "已核对"
                    assert not observations_committed.is_set()
                    assert "模型调用观测等待超时" in caplog.text
                finally:
                    authorized.set()
            assert guard_exited.wait(4)
            assert observations_committed.wait(4)
            with factory() as db:
                timeout = db.query(ModelInvocation).filter_by(
                    kind="chat", error_code="MODEL_REQUEST_TIMEOUT"
                ).one()
                assert 19_000 <= timeout.latency_ms < 22_000 and timeout.usage is None
                assert db.query(ModelInvocation).filter_by(kind="chat", error_code=None).count() == 2
            assert engine.pool.checkedout() == 0
            assert "模型调用观测等待超时" in caplog.text

            observation_rejected = Event()

            def reject_observation(_connection, _cursor, statement, *_parameters):
                if statement.startswith(f"INSERT INTO {ModelInvocation.__tablename__}"):
                    observation_rejected.set()
                    raise OperationalError("hidden-database-value", None, RuntimeError())

            event.listen(engine, "before_cursor_execute", reject_observation)
            try:
                assert gateway.answer(config, "合成问题", "合成正文") == "已核对"
            finally:
                event.remove(engine, "before_cursor_execute", reject_observation)
            assert observation_rejected.is_set() and "模型调用观测写入失败" in caplog.text
            assert "hidden-database-value" not in caplog.text
            assert engine.pool.checkedout() == 0
            assert len(bodies) == 4 and all(bodies[1:])
        finally:
            gateway.close_observations()
            event.remove(factory, "after_commit", record_observation_commit)
            server.shutdown()
            thread.join(5)


@pytest.mark.case_account_logins("chair")
def test_controlled_analysis_checks_the_actual_model_body_without_holding_the_read_transaction(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = playbook_case
    state = cast(FastAPI, case.client.app).state
    auth = case.chair.auth["Authorization"].removeprefix("Bearer ")
    request = Request({
        "type": "http", "app": case.client.app,
        "headers": [(b"x-workspace-id", str(case.chair.workspace).encode())],
        "query_string": b"",
    })
    events: list[str] = []
    used: list[ModelContractBasis] = []
    failure = ModelUnavailable()
    deny = False
    fail_on_write = False
    handle = httpx.AsyncHTTPTransport.handle_async_request

    async def transport(transport: httpx.AsyncHTTPTransport, outbound: httpx.Request) -> httpx.Response:
        events.append("transport")
        assert not used
        chunks: list[bytes] = []
        assert isinstance(outbound.stream, httpx.AsyncByteStream)
        async for block in outbound.stream:
            assert events[-1] == "authorized"
            if fail_on_write:
                raise httpx.WriteError("测试传输未完成", request=outbound)
            chunks.append(block)
        assert events[-1] == "released"
        data = b"".join(chunks)
        payload = loads(loads(loads(data)["messages"][1]["content"])["资料"])
        assert payload["合同依据"] == [reference.model_fields() for reference in used]
        assert "document_id" not in data.decode() and "contract_record_id" not in data.decode()
        events.append("response")
        replay = httpx.Request(outbound.method, outbound.url, headers=outbound.headers, content=data)
        return await handle(transport, replay)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    with state.session_factory() as db:
        context = get_permission_context(
            request, db, HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth)
        )

        @contextmanager
        def approve(
            result: AnalysisResult, basis: tuple[ModelContractBasis, ...], config: ModelConfig
        ) -> Iterator[None]:
            assert events[-1] == "transport"
            assert not db.in_transaction()
            with state.session_factory() as verification:
                assert verification.scalar(text("SELECT 1")) == 1
                assert result.metrics["overdue_receivables"] == 450
                assert {item.document_id for item in basis} >= {case.documents["private"].id}
                assert all(item.contract_record_id and item.page_no and item.bbox for item in basis)
                assert config == state.model_gateway.default
                if deny:
                    raise failure
                used.extend(basis)
                events.append("authorized")
                try:
                    yield
                finally:
                    events.append("released")

        def run() -> AnalysisResult:
            return analyze_otc(
                context, COLLECTION, case.today, db=db,
                storage=state.storage_provider, gateway=state.model_gateway,
                cipher=state.credential_cipher, authorize_model_body=approve,
            )

        calculate_otc_facts(
            context, COLLECTION, case.today, db=db,
            storage=state.storage_provider,
        )
        assert events == []
        assert run().metrics["overdue_receivables"] == 450
        assert events == ["transport", "authorized", "released", "response"]
        events.clear()
        used.clear()
        deny = True
        traffic_before = len(case.traffic.prompts)
        with pytest.raises(ModelUnavailable) as denied:
            run()
        assert denied.value is failure and events == ["transport"]
        assert len(case.traffic.prompts) == traffic_before
        events.clear()
        deny = False
        fail_on_write = True
        result = run()
        assert "本次采用场景指导书的标准跟进动作。" in result.limitations
        assert events == ["transport", "authorized", "released"]
        events.clear()
        configs = iter((state.model_gateway.default, ModelConfig(
            base_url="http://new-synthetic.invalid/v1", model_name="synthetic",
        )))
        with monkeypatch.context() as stale:
            stale.setattr(playbook_service, "effective_model", lambda *_: (next(configs), "environment"))
            with pytest.raises(HTTPException, match="模型配置已变化"):
                run()
            assert events == []
        monkeypatch.setattr(state.model_gateway, "available", lambda _config: False)
        assert run().metrics["overdue_receivables"] == 450
        assert events == []


@pytest.mark.slow
@pytest.mark.system_postgres
def test_ac01_web_otc_authorizes_headers_and_body_without_holding_postgres_locks(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = playbook_case
    state = cast(FastAPI, case.client.app).state
    if state.session_factory.kw["bind"].dialect.name != "postgresql":
        pytest.skip("使用 PostgreSQL 行锁验证发送边界")
    document = case.documents["private"].id
    sent: list[bytes] = []
    stage = "headers"
    config = state.model_gateway.default

    def lock_rows() -> None:
        # 从独立事务取得排他锁。持有模型校验事务时 NOWAIT 会立即失败。
        with state.session_factory.begin() as verifier:
            for table, row in (
                (Workspace, case.chair.workspace), (Document, document), (User, case.chair.id)
            ):
                assert verifier.scalar(select(table.id).where(table.id == row).with_for_update(nowait=True)) == row

    async def transport(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{config.base_url}/chat/completions"
        lock_rows()
        if stage == "headers":
            assert_status(case.client.put(MODEL_SETTINGS, headers=case.admin, json={
                "base_url": config.base_url,
                "model_name": config.model_name,
                "api_key": token_urlsafe(24),
            }), 204)
        assert isinstance(request.stream, httpx.AsyncByteStream)
        async for block in request.stream:
            lock_rows()
            sent.append(block)
        if stage == "response":
            assert_status(case.client.post(f"{API}/auth/logout", headers=case.chair.auth), 204)
        return httpx.Response(200, json={"choices": [{"message": {"content": "合成归因"}}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    payload = {"scene": COLLECTION, "business_date": case.today.isoformat()}
    assert_status(case.client.post(RUNS, headers=case.chair.auth, json=payload), 409)
    assert not sent
    stage = "response"
    assert_status(case.client.post(RUNS, headers=case.chair.auth, json=payload), 401)
    assert sent
    with state.session_factory() as db:
        assert db.scalar(select(func.count(AnalysisRun.id))) == 0


@pytest.mark.parametrize("stage", ["body", "response"])
@pytest.mark.case_account_logins("chair")
def test_web_otc_rejects_a_session_that_expires_during_inference(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    case = playbook_case
    app = cast(FastAPI, case.client.app)
    auth, expire = short_upload_session(app, case.chair.auth, monkeypatch)
    sent_body = False

    async def transport(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        nonlocal sent_body
        assert str(request.url) == f"{app.state.model_gateway.default.base_url}/chat/completions"
        if stage == "body":
            expire()
        sent_body = bool(await request.aread())
        if stage == "response":
            expire()
        return httpx.Response(200, json={"choices": [{"message": {"content": "合成归因"}}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    response = case.client.post(RUNS, headers=auth, json={
        "scene": COLLECTION, "business_date": case.today.isoformat(),
    })
    expired = case.client.get(f"{API}/auth/me", headers=auth)
    assert expired.status_code == 401
    assert (response.status_code, sent_body) == (401, stage == "response")
    with app.state.session_factory() as db:
        assert db.scalar(select(func.count(AnalysisRun.id))) == 0


def test_web_otc_authenticates_before_validating_the_form(open_client: OpenClient) -> None:
    with open_client() as client:
        response = client.post(RUNS, json={"scene": "invalid", "business_date": "invalid"})
    assert response.status_code == 401


@pytest.mark.parametrize("stage", ["body", "response"])
@pytest.mark.case_account_logins("chair")
def test_ac01_web_model_rejects_relinked_evidence_with_same_public_anchor(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    case = playbook_case
    state = cast(FastAPI, case.client.app).state
    document = case.documents["private"]
    link = document_url(document.id, "contract-link")
    (other,) = contract_records(case.client, case.chair.auth, "HT-01")
    assert other["id"] != case.contract_record
    original = case.client.get(document.url, headers=case.chair.auth)
    assert_status(original, 200)
    sent: list[bytes] = []
    moved = Event()

    def relink() -> None:
        assert_status(case.client.put(link, headers=case.chair.auth, json={"record_id": other["id"]}), 200)
        moved.set()

    async def transport(_transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{state.model_gateway.default.base_url}/chat/completions"
        if stage == "body":
            relink()
        sent.append(await request.aread())
        if stage == "response":
            relink()
        return httpx.Response(200, json={"choices": [{"message": {"content": "合成归因"}}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    assert_status(case.client.post(RUNS, headers=case.chair.auth, json={
        "scene": COLLECTION, "business_date": case.today.isoformat(),
    }), 409)
    assert moved.is_set() and bool(sent) == (stage == "response")
    latest = case.client.get(document.url, headers=case.chair.auth)
    assert_status(latest, 200)
    assert latest.json() == original.json()
    changed_link = case.client.get(link, headers=case.chair.auth)
    assert_status(changed_link, 200)
    assert changed_link.json()["record_id"] == other["id"]
    with state.session_factory() as db:
        assert db.scalar(select(func.count(AnalysisRun.id))) == 0


@pytest.mark.slow
@pytest.mark.system_postgres
def test_web_recheck_does_not_lock_another_readers_private_document(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    state = cast(FastAPI, case.client.app).state
    if state.session_factory.kw["bind"].dialect.name != "postgresql":
        pytest.skip("使用独立 PG 行锁核验同一合同下的资料边界")
    request = Request({
        "type": "http", "app": case.client.app,
        "headers": [(b"x-workspace-id", str(case.employee.workspace).encode())],
        "query_string": b"",
    })
    token = case.employee.auth["Authorization"].removeprefix("Bearer ")
    with state.session_factory() as db:
        context = get_permission_context(request, db, HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=token,
        ))
        result = calculate_otc_facts(
            context, COLLECTION, case.today, db=db, storage=state.storage_provider,
        )
        visible = {row.document_id for row in result.evidence if isinstance(row, DocumentEvidence)}
        assert case.documents["public"].id in visible
        private = case.documents["private"].id
        assert private not in visible
        db.rollback()
        with state.session_factory() as editor:
            assert editor.get(Document, private, with_for_update=True) is not None
            db.execute(text("SET LOCAL lock_timeout = '500ms'"))
            playbook_service.verify_web_result(db, context, result, state.storage_provider)


@pytest.mark.case_account_logins("chair")
def test_ac01_contract_evidence_compares_private_record_identity(playbook_case: PlaybookCase) -> None:
    case = playbook_case
    state = cast(FastAPI, case.client.app).state
    request = Request({
        "type": "http", "app": case.client.app,
        "headers": [(b"x-workspace-id", str(case.chair.workspace).encode())], "query_string": b"",
    })
    token = case.chair.auth["Authorization"].removeprefix("Bearer ")
    with state.session_factory() as db:
        context = get_permission_context(request, db, HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=token,
        ))
        result = calculate_otc_facts(context, COLLECTION, case.today, db=db,
                                     storage=state.storage_provider)
        evidence = next(item for item in result.evidence if isinstance(item, DocumentEvidence))
        assert evidence.contract_record_id == case.contract_record
        other = evidence.model_copy(update={"contract_record_id": "different-private-record"})
        assert other.model_dump(mode="json") == evidence.model_dump(mode="json")
        result.evidence = [other]
        with pytest.raises(HTTPException, match="合同归属已变化"):
            playbook_service.verify_web_result(db, context, result, state.storage_provider)
