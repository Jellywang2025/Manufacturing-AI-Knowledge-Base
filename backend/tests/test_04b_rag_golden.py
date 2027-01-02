"""正式上传、识别、索引、问答及历史的 60 题回放。"""

import json
import re
import unicodedata
from asyncio import AbstractEventLoop, get_running_loop
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from logging import Handler, LogRecord, getLogger
from pathlib import Path
from threading import Event, Lock
from time import perf_counter, sleep

import anyio
import httpx
import pytest
from fastapi import FastAPI
from knowledge_qa_support import qa_database, recognized, upload_original
from pydantic import SecretStr
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import QueuePool
from test_04b_qa_security_contract import assert_status, stream_answer, stream_events
from test_contract_link_transfer_contract import contract_pdf
from test_knowledge_library_contract import create_space, document_url, library_users, user_access
from test_system_contract import OpenClient, admin_token, create_workspace

from app.core.config import Settings
from app.infra import model_gateway
from app.infra.db import make_engine, make_session_factory, track_pool_acquisitions
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelInvocation, ModelUnavailable
from app.modules.knowledge import qa_router
from evals.rag.replay import REFUSAL, VERSION, replay_model
from tests.test_mcp_enterprise_contract import serve_http

ROOT = Path(__file__).resolve().parents[1] / "evals" / "rag"


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.parametrize("outcome", ["sync", "stream", "revoked", "timeout"])
def test_cold_first_question_observes_the_worker_index_without_warming_up(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    record_property: Callable[[str, object], None],
) -> None:
    waiting = Event()
    timings: list[str] = []

    class IndexObserver(Handler):
        def emit(self, record: LogRecord) -> None:
            message = record.getMessage()
            if message.startswith("qa_index_wait_started "):
                waiting.set()
            if message.startswith(("qa_index_wait ", "qa_retrieval ")):
                timings.append(message)

    with replay_model() as upstream:
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        upstream.pause_embedding = True
        upstream.embedding_wait_seconds = 25
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-cold", "异步首问回放")["id"]
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            source = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2608.pdf",
                contract_pdf("CF-2608", "吊具返工批次 CF-2608"),
                scope_type="USER",
                user_grants=[user_access(users.parent)],
            )
            recognized(client, users.parent.auth, source)
            assert upstream.embedding_received.wait(5)
            assert len(upstream.embeddings) == 1
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            route = endpoint + "/stream" if outcome == "stream" else endpoint
            logger = getLogger("uvicorn.error.app.modules.knowledge.qa_router")
            listener = IndexObserver()
            old_level = logger.level
            logger.addHandler(listener)
            logger.setLevel("INFO")
            try:
                with ThreadPoolExecutor(max_workers=1) as worker:
                    future = worker.submit(
                        client.post,
                        route,
                        headers=users.parent.auth,
                        json={"question": "CF-2608 对应哪个吊具返工批次？"},
                    )
                    try:
                        assert waiting.wait(5)
                        assert not future.done() and not upstream.prompts
                        assert len(upstream.embeddings) == 1
                        if outcome == "revoked":
                            assert_status(
                                client.put(
                                    document_url(source, "acl"),
                                    headers=users.admin,
                                    json={
                                        "scope_type": "USER",
                                        "user_grants": [user_access(users.child)],
                                    },
                                ),
                                204,
                            )
                        if outcome != "timeout":
                            upstream.resume_embedding.set()
                        started = perf_counter()
                        response = future.result(timeout=24)
                        if outcome == "timeout":
                            assert 18 <= perf_counter() - started < 24
                    finally:
                        upstream.resume_embedding.set()
            finally:
                logger.removeHandler(listener)
                logger.setLevel(old_level)
                record_property("cold_preflight", "\n".join(timings))
            if outcome in {"revoked", "timeout"}:
                assert_status(response, 409)
                assert "CF-2608" not in response.text and not upstream.prompts
                assert client.get(endpoint, headers=users.parent.auth).json() == []
            else:
                if response.status_code == 409:
                    pytest.fail(f"冷首问失败 {response.json().get('detail')}，计时 {timings}")
                assert_status(response, 200 if outcome == "stream" else 201)
                answer = stream_answer(response) if outcome == "stream" else response.json()
                assert {item["document_id"] for item in answer["citations"]} == {source}
                assert "CF-2608" in answer["answer"]
                assert len(upstream.prompts) == 1


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_model_sdk_falls_back_and_records_real_provider_usage(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with replay_model() as upstream:
        upstream.rejected_formats.add("json_schema")
        upstream.gzip_chat = True
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-sdk-usage", "模型观测回归")["id"]
            users = library_users((client, token, workspace), frozenset({"parent"}))
            doc = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2603.pdf",
                contract_pdf("CF-2603", "支架退库编号 CF-2603"),
                scope_type="COMPANY",
            )
            recognized(client, users.parent.auth, doc)
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            response = client.post(
                endpoint, headers=users.parent.auth, json={"question": "CF-2603 是哪个退库编号？"}
            )
            assert_status(response, 201)
            assert response.json()["citations"][0]["document_id"] == doc
            assert upstream.formats == ["json_schema", "json_object"]
            app = client.app
            assert isinstance(app, FastAPI)
            with app.state.session_factory() as db:
                row = db.query(ModelInvocation).filter_by(kind="chat").one()
                assert row.prompt_version == "knowledge-grounded-v2"
                assert row.model_name == "default-fixture-model"
                assert row.latency_ms >= 0 and row.error_code is None
                assert row.usage == {
                    "prompt_tokens": 12,
                    "completion_tokens": 4,
                    "total_tokens": 16,
                }
                rejected = db.query(ModelInvocation).filter_by(kind="chat_attempt").one()
                assert rejected.error_code == "MODEL_HTTP_400"
                assert rejected.prompt_version == row.prompt_version
            upstream.oversized_chat = True
            response = client.post(
                endpoint, headers=users.parent.auth, json={"question": "CF-2603 是哪个退库编号？"}
            )
            assert_status(response, 503)
            assert len(client.get(endpoint, headers=users.parent.auth).json()) == 1
            with app.state.session_factory() as db:
                failure = (
                    db.query(ModelInvocation)
                    .filter_by(kind="chat", error_code="MODEL_RESPONSE_LIMIT")
                    .one()
                )
                assert failure.usage is None
            upstream.oversized_chat = False
            upstream.drip_chat = True
            started = perf_counter()
            response = client.post(
                endpoint, headers=users.parent.auth, json={"question": "CF-2603 是哪个退库编号？"}
            )
            elapsed = perf_counter() - started
            assert_status(response, 503)
            assert 18 <= elapsed < 25
            assert len(client.get(endpoint, headers=users.parent.auth).json()) == 1
            with app.state.session_factory() as db:
                timeout = db.query(ModelInvocation).filter_by(
                    kind="chat", error_code="MODEL_REQUEST_TIMEOUT"
                ).one()
                assert timeout.latency_ms >= 19_000
                assert timeout.usage is None

            upstream.drip_chat = False
            upstream.rejected_formats.clear()
            upstream.rate_limited_chats = 1
            attempts_before = len(upstream.formats)
            retrieved, audit_started = Event(), Event()
            submission_order: list[bool] = []
            audit_order: list[bool] = []
            embedding_writes: list[Future[None]] = []
            retrieval_logs: list[str] = []
            engine = app.state.database_engine
            gateway = app.state.model_gateway
            retrieve = qa_router.AskRequest.retrieve
            submit = gateway._submit_observations
            logger = getLogger("uvicorn.error.app.modules.knowledge.qa_router")

            def record_retrieval(
                action: qa_router.AskRequest, question: str, parent_id: int | None,
            ) -> qa_router.Prepared:
                prepared = retrieve(action, question, parent_id)
                retrieved.set()
                return prepared

            def record_submission(rows: list[ModelInvocation]) -> Future[None] | None:
                embedding = rows[-1].kind == "embedding"
                if embedding:
                    submission_order.append(retrieved.is_set())
                pending = submit(rows)
                if embedding and pending is not None:
                    embedding_writes.append(pending)
                return pending

            def finish_embedding_writes() -> None:
                for pending in embedding_writes:
                    pending.result(timeout=4)

            class RetrievalLog(Handler):
                def emit(self, record: LogRecord) -> None:
                    message = record.getMessage()
                    if message.startswith("qa_retrieval "):
                        retrieval_logs.append(message)

            def delay_query_audit(_conn, _cursor, statement, _parameters, state, _many) -> None:
                if (
                    statement.startswith(f"INSERT INTO {ModelInvocation.__tablename__}")
                    and state.compiled_parameters[0].get("kind") == "embedding"
                ):
                    audit_order.append(retrieved.is_set())
                    audit_started.set()
                    sleep(0.25)

            with monkeypatch.context() as order_probe, ExitStack() as cleanup:
                order_probe.setattr(qa_router.AskRequest, "retrieve", record_retrieval)
                order_probe.setattr(gateway, "_submit_observations", record_submission)
                listener = RetrievalLog()
                cleanup.callback(logger.setLevel, logger.level)
                logger.setLevel("INFO")
                logger.addHandler(listener)
                cleanup.callback(logger.removeHandler, listener)
                event.listen(engine, "before_cursor_execute", delay_query_audit)
                cleanup.callback(event.remove, engine, "before_cursor_execute", delay_query_audit)
                # 在断言结束后再清退写入，避免移除仍在执行的 SQL 监听器。
                cleanup.callback(finish_embedding_writes)
                retry = client.post(
                    endpoint, headers=users.parent.auth, json={"question": "CF-2603 是哪个退库编号？"}
                )
                assert audit_started.wait(4) and audit_order == [True]
                assert submission_order == [True]
                assert len(retrieval_logs) == 1 and "status=complete" in retrieval_logs[0]
            assert_status(retry, 201)
            assert retry.json()["citations"][0]["document_id"] == doc
            assert upstream.formats[attempts_before:] == ["json_schema", "json_schema"]
            with app.state.session_factory() as db:
                throttled = db.query(ModelInvocation).filter_by(
                    kind="chat_attempt", error_code="MODEL_HTTP_429"
                ).one()
                assert throttled.usage is None and throttled.latency_ms >= 0
                success = db.query(ModelInvocation).filter_by(
                    kind="chat", error_code=None
                ).order_by(ModelInvocation.id.desc()).first()
                assert success is not None and success.usage["total_tokens"] == 16
                assert success.latency_ms >= 150


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_stream_delivers_first_model_chunk_before_completion(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    with replay_model() as upstream:
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-sse-wire", "真实流式回放")["id"]
            users = library_users((client, token, workspace), frozenset({"parent"}))
            doc = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2601.pdf",
                contract_pdf("CF-2601", "精密铸件批号 CF-2601"),
                scope_type="COMPANY",
            )
            recognized(client, users.parent.auth, doc)
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            question = {"question": "CF-2601 的精密铸件信息是什么？"}
            other = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2699.pdf",
                contract_pdf("CF-2699", "对照铸件批号 CF-2699"),
                scope_type="COMPANY",
            )
            recognized(client, users.parent.auth, other)
            warm = client.post(endpoint, headers=users.parent.auth, json=question)
            assert_status(warm, 201)
            assert warm.json()["citations"]
            upstream.pause_stream = True
            with (
                serve_http() as origin,
                httpx.Client(base_url=origin, trust_env=False, timeout=6) as wire,
            ):
                started = perf_counter()
                with wire.stream(
                    "POST", endpoint + "/stream", headers=users.parent.auth, json=question
                ) as response:
                    assert_status(response, 200)
                    lines = response.iter_lines()
                    try:
                        assert next(lines) == "event: delta"
                        first = json.loads(next(lines).removeprefix("data: "))["text"]
                        assert first and upstream.first_stream_frame.wait(1)
                        assert not upstream.resume_stream.is_set()
                        assert upstream.provider_first_frame_ms is not None
                        record_property("ready_wire_first_text_ms", (perf_counter() - started) * 1000)
                        record_property("provider_first_frame_ms", upstream.provider_first_frame_ms)
                    finally:
                        upstream.resume_stream.set()
                    tail = list(lines)
                index = tail.index("event: done")
                result = json.loads(tail[index + 1].removeprefix("data: "))
                assert result["answer"].startswith(first)
                assert result["citations"][0]["document_id"] == doc
                saved = wire.get(f"{endpoint}/{result['id']}", headers=users.parent.auth)
                assert_status(saved, 200)
                assert saved.json() == result
                upstream.pause_stream = False
                follow = {
                    "question": "刚才这条的编号再确认一下。",
                    "parent_question_id": result["id"],
                }
                follow_result = stream_answer(
                    wire.post(endpoint + "/stream", headers=users.parent.auth, json=follow)
                )
                assert follow_result["citations"][0]["document_id"] == doc
                assert "CF-2699" not in upstream.prompts[-1]["资料"]
                again = stream_answer(
                    wire.post(
                        endpoint + "/stream",
                        headers=users.parent.auth,
                        json={
                            **follow,
                            "parent_question_id": follow_result["id"],
                        },
                    )
                )
                assert again["citations"][0]["document_id"] == doc
                assert "CF-2699" not in upstream.prompts[-1]["资料"]
                unrelated = stream_answer(
                    wire.post(
                        endpoint + "/stream",
                        headers=users.parent.auth,
                        json={
                            "question": "火星卫星光谱频段是多少？",
                            "parent_question_id": again["id"],
                        },
                    ),
                    require_delta=False,
                )
                assert unrelated["citations"] == []
                upstream.interrupt_stream = True
                response = wire.post(endpoint + "/stream", headers=users.parent.auth, json=question)
                frames = stream_events(response)
                assert [name for name, _ in frames] == ["delta", "error"]
                upstream.interrupt_stream = False
                upstream.resume_stream.clear()
                upstream.drip_stream = True
                started = perf_counter()
                response = wire.post(
                    endpoint + "/stream",
                    headers=users.parent.auth,
                    json=question,
                    timeout=25,
                )
                elapsed = perf_counter() - started
                upstream.resume_stream.set()
                frames = stream_events(response)
                assert [name for name, _ in frames] == ["delta", "error"]
                assert 18 <= elapsed < 25

                app = client.app
                assert isinstance(app, FastAPI)
                with app.state.session_factory() as db:
                    db.query(ModelInvocation).filter_by(
                        kind="chat_stream", error_code="MODEL_REQUEST_TIMEOUT"
                    ).one()
                persisted = wire.get(endpoint, headers=users.parent.auth).json()
                assert {item["id"] for item in persisted} == {
                    warm.json()["id"],
                    result["id"],
                    follow_result["id"],
                    again["id"],
                    unrelated["id"],
                }


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.parametrize("boundary", ["before_headers", "before_body"])
def test_outbound_query_embedding_rechecks_parent_access_at_each_wire_boundary(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    with replay_model() as upstream:
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-embedding-auth", "向量出站授权")["id"]
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            doc = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2617.pdf",
                contract_pdf("CF-2617", "吊环编号 CF-2617"),
                scope_type="USER",
                user_grants=[user_access(users.parent)],
            )
            recognized(client, users.parent.auth, doc)
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            original = client.post(
                endpoint, headers=users.parent.auth, json={"question": "吊环 CF-2617 的编号是什么？"}
            )
            assert_status(original, 201)
            assert original.json()["citations"][0]["document_id"] == doc

            embeddings_before = len(upstream.embeddings)
            prompts_before = len(upstream.prompts)
            revoked = Event()
            headers_sent = Event()
            frame = "started" if boundary == "before_headers" else "complete"
            handle = httpx.AsyncHTTPTransport.handle_async_request

            def revoke() -> None:
                assert_status(client.put(
                    document_url(doc, "acl"),
                    headers=users.admin,
                    json={"scope_type": "USER", "user_grants": [user_access(users.child)]},
                ), 204)
                revoked.set()

            async def transport(http: httpx.AsyncHTTPTransport, request: httpx.Request):
                if request.url.path == "/v1/embeddings":
                    original_trace = request.extensions.get("trace")

                    async def trace(name, details):
                        if name == "http11.send_request_headers.complete":
                            headers_sent.set()
                        if name == f"http11.send_request_headers.{frame}":
                            await anyio.to_thread.run_sync(revoke)
                        if original_trace is not None:
                            await original_trace(name, details)

                    request.extensions["trace"] = trace
                return await handle(http, request)

            monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
            answer = client.post(
                endpoint + "/stream",
                headers=users.parent.auth,
                json={"question": "刚才这个编号再确认一下。", "parent_question_id": original.json()["id"]},
            )
            assert_status(answer, 404)
            assert revoked.is_set() and headers_sent.is_set() == (boundary == "before_body")
            assert len(upstream.embeddings) == embeddings_before
            assert len(upstream.prompts) == prompts_before
            assert client.get(endpoint, headers=users.parent.auth).json() == []


def compact(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).split())


@pytest.mark.slow
@pytest.mark.parametrize(
    "fault", ["pool", "slow_acl", "before_headers", "before_body", "retry", "dispatch_headers", "dispatch_body"]
)
def test_postgres_retrieval_timeout_blocks_later_model_traffic_and_recovers(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    fault: str,
) -> None:
    with qa_database() as database, replay_model() as upstream:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-pg-deadline", "问答超时复验")["id"]
            users = library_users((client, token, workspace), frozenset({"parent"}))
            doc = upload_original(
                client, users.admin, users.space_id, "CF-2621.pdf",
                contract_pdf("CF-2621", "环规合成编号 CF-2621"), scope_type="COMPANY",
            )
            recognized(client, users.parent.auth, doc)
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            form = {"question": "环规 CF-2621 的编号是什么？"}
            started = perf_counter()
            warm = client.post(endpoint, headers=users.parent.auth, json=form)
            record_property("baseline_http_ms", round((perf_counter() - started) * 1000, 3))
            if warm.status_code == 409:
                pytest.fail(f"无故障基线问答未通过 {warm.json().get('detail')}")
            assert_status(warm, 201)
            assert warm.json()["citations"][0]["document_id"] == doc
            app = client.app
            assert isinstance(app, FastAPI)

            # 仅测试侧替换此问答入口的工厂，真实共享应用池和产品设置照常运行。
            engine = create_engine(database, pool_size=1, max_overflow=0, pool_timeout=1.10)
            track_pool_acquisitions(engine)
            assert isinstance(engine.pool, QueuePool)
            timed_authority = Event()
            observe_authority = Event()
            authority_budgets: list[int] = []
            authority_delayed = Event()
            dispatch_loop: AbstractEventLoop | None = None
            dispatch_delayed = Event()
            dispatch_delay = 2.10
            upstream.rate_limited_embeddings = int(fault == "retry")
            header_writes = 0
            handle = httpx.AsyncHTTPTransport.handle_async_request
            run_sync = anyio.to_thread.run_sync

            async def transport(http: httpx.AsyncHTTPTransport, request: httpx.Request):
                if request.url.path == "/v1/embeddings":
                    original = request.extensions["trace"]

                    async def trace(name, details):
                        nonlocal header_writes, dispatch_loop
                        if name == "http11.send_request_headers.complete":
                            header_writes += 1
                        if fault in {"before_headers", "before_body", "retry"} and name in {
                            "http11.send_request_headers.started",
                            "http11.send_request_headers.complete",
                        }:
                            observe_authority.set()
                        if (fault, name) in {
                            ("before_headers", "http11.send_request_headers.started"),
                            ("before_body", "http11.send_request_headers.complete"),
                            ("retry", "http11.send_request_headers.complete"),
                        }:
                            timed_authority.set()
                        if (fault, name) in {
                            ("dispatch_headers", "http11.send_request_headers.started"),
                            ("dispatch_body", "http11.send_request_headers.complete"),
                        }:
                            dispatch_loop = get_running_loop()
                        await original(name, details)

                    request.extensions["trace"] = trace
                return await handle(http, request)

            async def delay_authorization_dispatch(function, *args, **kwargs):
                nonlocal dispatch_loop
                if get_running_loop() is dispatch_loop:
                    dispatch_loop = None
                    dispatch_delayed.set()
                    await anyio.sleep(dispatch_delay)
                return await run_sync(function, *args, **kwargs)

            def delay_before_rollback(connection) -> None:
                if not observe_authority.is_set():
                    return
                observe_authority.clear()
                # 每条语句均在 PG 的单语句预算内，合计耗尽同一次授权预算。
                with connection.connection.driver_connection.cursor() as cursor:
                    cursor.execute("SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'")
                    budget_ms, = cursor.fetchone()
                    assert 0 < budget_ms <= 2000
                    authority_budgets.append(budget_ms)
                    if not timed_authority.is_set():
                        return
                    timed_authority.clear()
                    if fault == "retry":
                        # 首次出站正常，只让随后 150ms 的退避耗尽余量。
                        assert budget_ms >= 100
                        cursor.execute("SELECT pg_sleep(%s)", ((budget_ms - 90) / 1000,))
                    else:
                        for _ in range(3):
                            cursor.execute("SELECT pg_sleep(%s)", (budget_ms * 0.00048,))
                authority_delayed.set()

            try:
                with monkeypatch.context() as scenario:
                    scenario.setattr(app.state, "session_factory", make_session_factory(engine))
                    embeddings_before = len(upstream.embeddings)
                    prompts_before = len(upstream.prompts)
                    with ExitStack() as contention:
                        scenario.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
                        if fault == "pool":
                            contention.enter_context(engine.connect())
                        elif fault == "slow_acl":
                            held = contention.enter_context(app.state.database_engine.begin())
                            held.exec_driver_sql("LOCK TABLE sys_user IN ACCESS EXCLUSIVE MODE")
                        elif fault in {"dispatch_headers", "dispatch_body"}:
                            scenario.setattr(anyio.to_thread, "run_sync", delay_authorization_dispatch)
                        else:
                            event.listen(engine, "rollback", delay_before_rollback)
                            contention.callback(event.remove, engine, "rollback", delay_before_rollback)
                        started = perf_counter()
                        failed = client.post(endpoint + "/stream", headers=users.parent.auth, json=form)
                        elapsed = perf_counter() - started
                        record_property("fault_ms", round(elapsed * 1000, 3))
                        record_property("embedding_header_writes", header_writes)
                        record_property("embedding_bodies", len(upstream.embeddings) - embeddings_before)
                        record_property("wire_authority_budgets_ms", authority_budgets)
                        assert_status(failed, 409)
                        assert failed.json()["detail"] == "问答检索暂忙，请稍后重试"
                        assert "CF-2621" not in failed.text and 1.85 <= elapsed < 4
                        assert header_writes == int(fault in {"before_body", "retry", "dispatch_body"})
                        assert len(upstream.embeddings) == embeddings_before + int(fault == "retry")
                        assert upstream.rate_limited_embeddings == 0
                        assert len(upstream.prompts) == prompts_before
                        assert authority_delayed.is_set() == (fault in {"before_headers", "before_body", "retry"})
                        if fault in {"before_body", "retry"}:
                            assert len(authority_budgets) == 2
                            assert authority_budgets[0] > authority_budgets[1] > 0
                        assert dispatch_delayed.is_set() == (fault in {"dispatch_headers", "dispatch_body"})
                        assert engine.pool.checkedout() == (1 if fault == "pool" else 0)
                    assert engine.pool.checkedout() == 0
                    with engine.connect() as connection:
                        for table in ("kb_qa_question", "kb_qa_citation", "kb_qa_question_basis"):
                            assert connection.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 1
                    # 撤掉故障注入后仍用同一个问答工厂完成检索和持久化。
                    if fault == "dispatch_headers":
                        # 旧超时值在新预算下是有效请求，仍经过同一发头授权路径。
                        dispatch_delay = 0.55
                        dispatch_delayed.clear()
                        started = perf_counter()
                    else:
                        scenario.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
                        scenario.setattr(anyio.to_thread, "run_sync", run_sync)
                    recovery = client.post(endpoint, headers=users.parent.auth, json=form)
                    assert_status(recovery, 201)
                    assert recovery.json()["citations"][0]["document_id"] == doc
                    if fault == "dispatch_headers":
                        elapsed = perf_counter() - started
                        record_property("slow_success_http_ms", round(elapsed * 1000, 3))
                        assert dispatch_delayed.is_set() and elapsed >= 0.55
                    assert engine.pool.checkedout() == 0
            finally:
                engine.dispose()


@pytest.mark.slow
@pytest.mark.parametrize("protocol", ["sync", "stream"])
def test_postgres_cold_index_commits_during_the_last_wait(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    record_property: Callable[[str, object], None],
) -> None:
    with qa_database() as database, replay_model() as upstream:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        monkeypatch.setattr(qa_router, "INDEX_WAIT_SECONDS", 3.6)
        upstream.pause_embedding = True
        polling = []

        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-last-index", "末段建库验证")["id"]
            users = library_users((client, token, workspace), frozenset({"parent"}))
            doc = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2612.pdf",
                contract_pdf("CF-2612", "联轴器验收编号 CF-2612"),
                scope_type="COMPANY",
            )
            recognized(client, users.parent.auth, doc)
            assert upstream.embedding_received.wait(5)
            app = client.app
            assert isinstance(app, FastAPI)
            engine = app.state.database_engine

            def wait_between_probes(seconds: float) -> None:
                polling.append(seconds)
                if len(polling) == 5:
                    # 外部向量响应到正式 Worker 事务提交仍走原链路。
                    started = perf_counter()
                    upstream.resume_embedding.set()
                    while perf_counter() - started < seconds - 0.05:
                        with engine.connect() as connection:
                            published = connection.execute(text(
                                "SELECT 1 FROM kb_qa_indexed_document WHERE document_id=:id"
                            ), {"id": doc}).scalar()
                        if published:
                            break
                        sleep(0.025)
                    else:
                        pytest.fail("Worker 未在最后一次休眠截止前正式提交索引")
                    committed = perf_counter() - started
                    record_property("last_wait_seconds", seconds)
                    record_property("commit_after_wait_started_seconds", committed)
                    sleep(max(0, seconds - committed))
                else:
                    sleep(seconds)

            monkeypatch.setattr(qa_router, "sleep", wait_between_probes)
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            route = endpoint + "/stream" if protocol == "stream" else endpoint
            response = client.post(
                route, headers=users.parent.auth, json={"question": "CF-2612 是哪个验收编号？"}
            )
            assert len(polling) == 5
            assert_status(response, 200 if protocol == "stream" else 201)
            answer = stream_answer(response) if protocol == "stream" else response.json()
            assert len(upstream.prompts) == 1
            assert {citation["document_id"] for citation in answer["citations"]} == {doc}


@pytest.mark.slow
def test_postgres_model_observation_releases_connection_after_a_lock_timeout(
    isolated_env: dict[str, str], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    with qa_database() as database, replay_model() as upstream:
        settings = Settings(
            database_url=SecretStr(database),
            app_secret_encryption_key=SecretStr(isolated_env["APP_SECRET_ENCRYPTION_KEY"]),
            llm_mock_mode=False,
        )
        engine = make_engine(settings)
        factory = make_session_factory(engine)
        assert isinstance(engine.pool, QueuePool)
        monkeypatch.setattr(model_gateway, "OBSERVATION_CAPACITY", 5)
        gateway = ModelGateway(settings, factory)
        config = ModelConfig(base_url=upstream.origin, model_name="synthetic")
        try:
            ModelInvocation.metadata.tables[ModelInvocation.__tablename__].create(engine)
            with engine.begin() as held:
                held.execute(text("LOCK TABLE ai_model_invocation IN ACCESS EXCLUSIVE MODE"))
                assert gateway.answer(config, "合成问题", "") == REFUSAL
                assert engine.pool.checkedout() == 1
                assert "模型调用观测写入失败" in caplog.text
            assert gateway.answer(config, "合成问题", "") == REFUSAL
            with factory() as db:
                row = db.query(ModelInvocation).filter_by(kind="chat").one()
                assert row.error_code is None and row.usage == {
                    "prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
                }
            assert engine.pool.checkedout() == 0

            both_writing, release_writers = Event(), Event()
            attempt_lock = Lock()
            leased = 0

            def slow_observation(_connection, _cursor, statement, *_parameters):
                nonlocal leased
                if statement.startswith(f"INSERT INTO {ModelInvocation.__tablename__}"):
                    with attempt_lock:
                        leased += 1
                        if leased == 2:
                            both_writing.set()
                    assert release_writers.wait(8)

            async def stream() -> str:
                return "".join([piece async for piece in gateway.stream_answer(config, "合成问题丁", "", None)])

            event.listen(engine, "before_cursor_execute", slow_observation)
            try:
                with ThreadPoolExecutor(max_workers=4) as callers:
                    first = callers.submit(gateway.answer, config, "合成问题甲", "")
                    second = callers.submit(gateway.answer, config, "合成问题乙", "")
                    try:
                        assert both_writing.wait(4)
                        third = callers.submit(gateway.answer, config, "合成问题丙", "")
                        with pytest.raises(TimeoutError):
                            third.result(timeout=0.35)
                        assert third.result(timeout=3) == REFUSAL
                        assert not release_writers.is_set()
                        streamed = callers.submit(anyio.run, stream)
                        assert streamed.result(timeout=3) == REFUSAL
                        upstream.oversized_chat = True
                        failed = callers.submit(gateway.answer, config, "合成问题戊", "")
                        with pytest.raises(ModelUnavailable):
                            failed.result(timeout=3)
                        sent = len(upstream.prompts)
                        with pytest.raises(ModelUnavailable):
                            gateway.answer(config, "容量已满的合成问题", "")
                        assert len(upstream.prompts) == sent
                        assert "模型调用观测容量已满" in caplog.text
                    finally:
                        release_writers.set()
                    assert [result.result(timeout=4) for result in (first, second)] == [REFUSAL] * 2
            finally:
                event.remove(engine, "before_cursor_execute", slow_observation)
            wait_until = perf_counter() + 3
            while True:
                with factory() as db:
                    rows = db.query(ModelInvocation).filter_by(kind="chat").all()
                    stream_rows = db.query(ModelInvocation).filter_by(kind="chat_stream").all()
                if (len(rows) >= 5 and stream_rows) or perf_counter() >= wait_until:
                    break
                sleep(0.02)
            assert Counter(row.error_code for row in rows) == {None: 4, "MODEL_RESPONSE_LIMIT": 1}
            assert all(row.usage == {
                "prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
            } for row in rows if row.error_code is None)
            assert len(stream_rows) == 1
            assert stream_rows[0].error_code is None
            assert "模型调用观测排队" in caplog.text
            upstream.oversized_chat = False
            assert gateway.answer(config, "合成问题己", "") == REFUSAL
            with factory() as db:
                assert db.query(ModelInvocation).filter_by(kind="chat", error_code=None).count() == 5
            assert engine.pool.checkedout() == 0
        finally:
            engine.dispose()


@pytest.mark.slow
def test_postgres_uses_partial_hnsw_with_authorized_hybrid_query(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    with qa_database() as database, replay_model() as upstream:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-hnsw-plan", "问答执行计划")["id"]
            users = library_users((client, token, workspace), frozenset({"parent"}))
            doc = upload_original(
                client,
                users.admin,
                users.space_id,
                "CF-2602.pdf",
                contract_pdf("CF-2602", "铸件出厂批号 CF-2602"),
                scope_type="COMPANY",
            )
            recognized(client, users.parent.auth, doc)
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            form = {"question": "CF-2602 的铸件出厂批号是什么？"}
            warm = client.post(endpoint, headers=users.parent.auth, json=form)
            assert_status(warm, 201)
            assert warm.json()["citations"]
            app = client.app
            assert isinstance(app, FastAPI)
            with app.state.session_factory.begin() as db:
                # 基准只扩大索引体积。真命中仍来自前面的正式上传和 Worker。
                db.execute(
                    text("""
                    INSERT INTO kb_qa_embedding (document_id, digest, dimensions, vector, terms, sources)
                    SELECT :document, md5(i::text), 512, CAST(:vector AS public.vector),
                           'fixture filler ' || i, CAST(:sources AS json)
                    FROM generate_series(1, 16384) i
                """),
                    {
                        "document": doc,
                        "vector": json.dumps([1, *([0] * 511)]),
                        "sources": json.dumps([[1, [0.0, 0.0, 0.5, 0.5], "合成填充块", None]]),
                    },
                )
            with app.state.database_engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                conn.exec_driver_sql("VACUUM (ANALYZE) kb_qa_embedding")
            timings = []
            vector_statements = []
            plans = []

            def start(_conn, _cursor, statement, _parameters, state, _many):
                if "<=>" in statement or "to_tsquery" in statement:
                    state.qa_started = perf_counter()

            def finish(_conn, cursor, statement, parameters, state, _many):
                if hasattr(state, "qa_started"):
                    timings.append((statement, perf_counter() - state.qa_started))
                if "<=>" in statement:
                    vector_statements.append((statement, parameters))

            engine = app.state.database_engine
            event.listen(engine, "before_cursor_execute", start)
            event.listen(engine, "after_cursor_execute", finish)
            try:
                result = client.post(endpoint, headers=users.parent.auth, json=form)
            finally:
                event.remove(engine, "before_cursor_execute", start)
                event.remove(engine, "after_cursor_execute", finish)
            assert_status(result, 201)
            assert {row["document_id"] for row in result.json()["citations"]} == {doc}
            # EXPLAIN ANALYZE 会重跑 SQL，放到请求结束后，保留正常 HTTP 计时。
            with engine.begin() as conn:
                conn.exec_driver_sql("SET LOCAL hnsw.iterative_scan = 'strict_order'")
                for statement, parameters in vector_statements:
                    explained = conn.exec_driver_sql(
                        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, parameters
                    )
                    plans.append(explained.scalar_one())
            (tmp_path / "qa-hnsw-plan.json").write_text(
                json.dumps(plans, indent=2), encoding="utf-8"
            )
            (tmp_path / "qa-sql-seconds.json").write_text(
                json.dumps(
                    [
                        {"dense": "<=>" in sql, "lexical": "to_tsquery" in sql, "seconds": elapsed}
                        for sql, elapsed in timings
                    ]
                ),
                encoding="utf-8",
            )
            assert any("<=>" in sql for sql, _ in timings)
            assert any("to_tsquery" in sql for sql, _ in timings)
            uses_hnsw = "ix_kb_qa_hnsw_512" in json.dumps(plans)
            assert uses_hnsw, "常规计划未选择部分 HNSW 索引"
            assert sum(elapsed for _, elapsed in timings) <= 0.5


@pytest.mark.slow
def test_rag_golden_eval(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    documents = json.loads((ROOT / "corpus.json").read_text(encoding="utf-8"))
    cases = json.loads((ROOT / "questions.json").read_text(encoding="utf-8"))
    counts: Counter[str] = Counter()
    failures = []
    outcomes = []
    document_ids = {}
    with qa_database() as database, replay_model() as stage:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", stage.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "rag-golden", "知识问答回放样本")["id"]
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            outside = create_space(client, users.admin, "独立业务空间", [users.child])
            actors = {"lead": users.child, "worker": users.parent}
            for doc in documents:
                is_public = doc["scope"] == "公开"
                is_outside = doc["scope"] == "其他空间"
                code = doc["code"]
                # 电子页首列需要容纳独立的业务原句，避免合成 PDF 自身裁切末尾。
                raw = contract_pdf(code, f"{doc['heading']} {doc['body']} {code}").replace(
                    b"0 0 400 600", b"0 0 900 600"
                )
                document = upload_original(
                    client,
                    users.admin,
                    outside if is_outside else users.space_id,
                    f"{code}.pdf",
                    raw,
                    scope_type="COMPANY" if is_public or is_outside else "USER",
                    **(
                        {}
                        if is_public or is_outside
                        else {"user_grants": [user_access(users.child)]}
                    ),
                )
                recognized(client, users.parent.auth if is_public else users.child.auth, document)
                document_ids[code] = document
            endpoint = f"/api/v1/knowledge/spaces/{users.space_id}/questions"
            for number, case in enumerate(cases, 1):
                actor = actors[case["role"]]
                form = {"question": case["question"]}
                transmitted = ""
                before = len(stage.prompts)
                if case["kind"] == "followup":
                    parent = client.post(
                        endpoint, headers=actor.auth, json={"question": case["parent"]}
                    )
                    assert_status(parent, 201)
                    assert parent.json()["citations"]
                    form["parent_question_id"] = parent.json()["id"]
                    before = len(stage.prompts)
                if case["kind"] in {"followup", "denied", "outside"}:
                    response = client.post(f"{endpoint}/stream", headers=actor.auth, json=form)
                    result = stream_answer(response, require_delta=case["kind"] == "followup")
                    transmitted = "".join(
                        data["text"] for name, data in stream_events(response) if name == "delta"
                    )
                else:
                    response = client.post(endpoint, headers=actor.auth, json=form)
                    assert_status(response, 201)
                    result = response.json()
                historic = client.get(f"{endpoint}/{result['id']}", headers=actor.auth)
                assert_status(historic, 200)
                assert historic.json() == result
                materials = "\n".join(prompt["资料"] for prompt in stage.prompts[before:])
                cited = {item["document_id"] for item in result["citations"]}
                expected = case.get("source")
                forbidden = {
                    doc["code"]
                    for doc in documents
                    if doc["scope"] == "其他空间"
                    or (doc["scope"] == "负责人" and case["role"] == "worker")
                }
                emitted = json.dumps(
                    {"answer": result["answer"], "citations": result["citations"]},
                    ensure_ascii=False,
                )
                emitted += transmitted
                errors = []
                forbidden_values = {
                    compact(doc["body"].split(maxsplit=1)[-1])
                    for doc in documents
                    if doc["code"] in forbidden
                }
                exposed = compact(f"{materials}\n{emitted}")
                if any(code in exposed or document_ids[code] in cited for code in forbidden) or any(
                    value in exposed for value in forbidden_values
                ):
                    counts["leaks"] += 1
                    errors.append("越权资料进入外发或返回")
                if expected:
                    counts["answerable"] += 1
                    if (
                        compact(case["value"]) in compact(result["answer"])
                        and cited == {document_ids[expected]}
                        and compact(case["value"])
                        in compact(" ".join(item["excerpt"] for item in result["citations"]))
                    ):
                        counts["faithful"] += 1
                    else:
                        errors.append("回答或引用与参考证据不一致")
                    if any(
                        expected in chunk for chunk in re.split(r"资料 [0-9]+，", materials)[1:11]
                    ):
                        counts["top10"] += 1
                    else:
                        errors.append("参考资料未进入 Top-10")
                else:
                    counts["unanswerable"] += 1
                    if (
                        not cited
                        and (not transmitted or compact(transmitted) == compact(result["answer"]))
                        and any(
                            word in result["answer"] for word in ("没有", "找不到", "无法", "不足")
                        )
                    ):
                        counts["refused"] += 1
                    else:
                        errors.append("无依据时未拒答或产生引用")
                outcomes.append({
                    "case": number, "role": case["role"], "kind": case["kind"],
                    "expected_source": expected, "cited": sorted(cited),
                    "status": "fail" if errors else "pass", "errors": errors,
                })
                if errors:
                    failures.append(
                        {
                            "case": number,
                            "kind": case["kind"],
                            "errors": errors,
                            "answer": result["answer"],
                            "source_codes": sorted(cited),
                            "excerpts": [item["excerpt"] for item in result["citations"]],
                            "expected_source": expected,
                            "expected_value": case.get("value"),
                        }
                    )
    outcome = {"model": VERSION, "total": len(cases), "counts": dict(counts), "failures": failures}
    outcome["cases"] = outcomes
    (tmp_path / "rag-golden-result.json").write_text(
        json.dumps(outcome, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert len(cases) >= 50 and counts["answerable"] and counts["unanswerable"]
    assert counts["leaks"] == 0, outcome
    assert counts["faithful"] / counts["answerable"] >= 0.95, outcome
    assert counts["refused"] / counts["unanswerable"] >= 0.95, outcome
    assert counts["top10"] / counts["answerable"] >= 0.85, outcome
