"""R27 检索总预算及禁止重放的定向回归。"""

from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from logging import INFO, Handler, LogRecord
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, create_engine, event, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import QueuePool
from starlette.types import Message, Receive, Scope, Send

from app.infra.db import (
    UnacquiredPoolTimeout,
    checkout_with_pool_evidence,
    make_session_factory,
    track_pool_acquisitions,
)
from app.infra.model_gateway import ModelConfig, ModelInvocation, ModelUnavailable
from app.modules.knowledge import qa_router
from app.modules.knowledge.models import Document
from app.modules.knowledge.qa_router import (
    CHANGED_ERROR,
    INDEX_ERROR,
    RETRIEVAL_ERROR,
    AskRequest,
    Prepared,
)
from evals.rag.replay import replay_model
from tests.knowledge_qa_support import qa_database
from tests.test_04b_qa_security_contract import assert_status, questions
from tests.test_knowledge_library_contract import library_users, provision_library
from tests.test_qa_inline_identifiers import upload_line
from tests.test_system_contract import OpenClient


@pytest.mark.parametrize("protocol", ["sync", "sse"])
@pytest.mark.parametrize("late_handoff", [False, True])
def test_retrieval_log_waits_for_handoff_outcome(
    protocol: str, late_handoff: bool, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = 0.0
    answering = Event()
    saving = Event()
    stream_started = Event()
    logging = Event()
    release_log = Event()
    monkeypatch.setattr(qa_router, "perf_counter", lambda: clock)
    prepare = AskRequest.prepare
    handoff = AskRequest.handoff_retrieval
    run_in_threadpool = qa_router.run_in_threadpool

    def retrieve(action: AskRequest, question: str, parent_id: int | None) -> Prepared:
        nonlocal clock
        action.phase = "ranking"
        clock = 0.25
        return Prepared(ModelConfig(base_url="", model_name=""), question, parent_id, None)

    def delayed_sync_prepare(action: AskRequest, question: str) -> Prepared:
        nonlocal clock
        prepared = prepare(action, question)
        clock = 2.0
        return prepared

    async def delayed_sse_return(function, *args, **kwargs):
        nonlocal clock
        prepared = await run_in_threadpool(function, *args, **kwargs)
        if isinstance(prepared, Prepared):
            clock = 2.0
        return prepared

    def delayed_failure_receipt(action: AskRequest) -> None:
        nonlocal clock
        try:
            handoff(action)
        except HTTPException:
            clock = 2.25
            raise

    def answer(_action: AskRequest, prepared: Prepared) -> tuple[Prepared, str]:
        answering.set()
        return prepared, "合成答复"

    def save(_action: AskRequest, _prepared: Prepared, answer: str) -> dict[str, str]:
        nonlocal clock
        saving.set()
        clock = 3.0
        return {"answer": answer}

    class BlockingLog(Handler):
        def emit(self, record: LogRecord) -> None:
            if record.getMessage().startswith("qa_retrieval "):
                logging.set()
                assert release_log.wait(5), "检索日志测试门闩未释放"

    app = FastAPI()
    app.state.session_factory = object()
    app.state.model_gateway = object()
    app.include_router(qa_router.router)

    async def observe_wire(scope: Scope, receive: Receive, send: Send) -> None:
        async def observed(message: Message) -> None:
            if message["type"] == "http.response.start" and b"text/event-stream" in dict(
                message["headers"],
            ).get(b"content-type", b""):
                stream_started.set()
            await send(message)

        await app(scope, receive, observed)

    monkeypatch.setattr(AskRequest, "retrieve", retrieve)
    monkeypatch.setattr(AskRequest, "local_answer", answer)
    monkeypatch.setattr(AskRequest, "save", save)
    if late_handoff and protocol == "sync":
        monkeypatch.setattr(AskRequest, "prepare", delayed_sync_prepare)
    if late_handoff and protocol == "sse":
        monkeypatch.setattr(qa_router, "run_in_threadpool", delayed_sse_return)
    if late_handoff:
        monkeypatch.setattr(AskRequest, "handoff_retrieval", delayed_failure_receipt)
    handler = BlockingLog()
    qa_router.logger.addHandler(handler)
    try:
        with (
            caplog.at_level(INFO, qa_router.logger.name),
            TestClient(observe_wire) as client,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            endpoint = "/knowledge/spaces/1/questions" + ("/stream" if protocol == "sse" else "")
            requested = executor.submit(client.post, endpoint, json={"question": "合成"})
            try:
                assert logging.wait(5), "测试未到达检索日志"
                assert answering.is_set() == saving.is_set() == (not late_handoff)
                assert stream_started.is_set() == (protocol == "sse" and not late_handoff)
                clock = 4.0
            finally:
                release_log.set()
            response = requested.result(timeout=5)
    finally:
        qa_router.logger.removeHandler(handler)
    assert response.status_code == (409 if late_handoff else 200 if protocol == "sse" else 201)
    retrieval, = [line for line in caplog.messages if line.startswith("qa_retrieval ")]
    assert ("local_ms=2000.000" if late_handoff else "local_ms=250.000") in retrieval
    final, = [line for line in caplog.messages if line.startswith("qa_attempt_final ")]
    assert f"timely={str(not late_handoff).lower()}" in final
    if late_handoff:
        assert "first_failure_ms=2000.000" in final


def test_disconnect_before_stream_iteration_still_logs_one_retrieval(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def retrieve(_action: AskRequest, question: str, parent_id: int | None) -> Prepared:
        return Prepared(ModelConfig(base_url="", model_name=""), question, parent_id, None)

    def should_not_answer(*_args):
        pytest.fail("SSE 发头尚未成功，不能执行答复")

    app = FastAPI()
    app.state.session_factory = object()
    app.state.model_gateway = object()
    app.include_router(qa_router.router)
    monkeypatch.setattr(AskRequest, "retrieve", retrieve)
    monkeypatch.setattr(AskRequest, "local_answer", should_not_answer)

    async def disconnected(scope: Scope, receive: Receive, send: Send) -> None:
        scope.setdefault("asgi", {})["spec_version"] = "2.4"

        async def disconnect_on_start(message: Message) -> None:
            if message["type"] == "http.response.start":
                raise OSError("合成断开")
            await send(message)

        await app(scope, receive, disconnect_on_start)

    with caplog.at_level(INFO, qa_router.logger.name), TestClient(
        disconnected, raise_server_exceptions=False,
    ) as client:
        client.post("/knowledge/spaces/1/questions/stream", json={"question": "合成"})
    retrieval, = [line for line in caplog.messages if line.startswith("qa_retrieval ")]
    final, = [line for line in caplog.messages if line.startswith("qa_attempt_final ")]
    assert "status=complete" in retrieval
    assert "status=interrupted" in final


@pytest.mark.parametrize("protocol", ["sync", "sse"])
@pytest.mark.parametrize("case", ["deadline", "on_time", "denied", "answer_failure"])
def test_http_budget_includes_late_observations(
    protocol: str, case: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = 0.0
    calls: list[str] = []
    monkeypatch.setattr(qa_router, "perf_counter", lambda: clock)

    def first_observation() -> None:
        nonlocal clock
        calls.append("first_observation")
        clock += 0.25
        if case == "denied":
            raise RuntimeError("合成观测故障")

    def last_observation() -> None:
        calls.append("last_observation")

    def retrieve(action: AskRequest, question: str, parent_id: int | None) -> Prepared:
        nonlocal clock
        action.phase = "ranking"
        clock = 1.75 if case in {"deadline", "denied"} else 0.25
        action.deferred_observations.extend([first_observation, last_observation])
        if case == "denied":
            raise HTTPException(404, "合成撤权")
        return Prepared(ModelConfig(base_url="", model_name=""), question, parent_id, None)

    def answer(_action: AskRequest, prepared: Prepared) -> tuple[Prepared, str]:
        calls.append("answer")
        if case == "answer_failure":
            raise ModelUnavailable
        return prepared, "合成答复"

    def save(_action: AskRequest, _prepared: Prepared, answer: str) -> dict[str, str]:
        calls.append("save")
        return {"answer": answer}

    monkeypatch.setattr(AskRequest, "retrieve", retrieve)
    monkeypatch.setattr(AskRequest, "local_answer", answer)
    monkeypatch.setattr(AskRequest, "save", save)
    app = FastAPI()
    app.state.session_factory = object()
    app.state.model_gateway = object()
    app.include_router(qa_router.router)
    suffix = "/stream" if protocol == "sse" else ""
    with caplog.at_level(INFO, qa_router.logger.name), TestClient(
        app, raise_server_exceptions=False,
    ) as client:
        response = client.post(f"/knowledge/spaces/1/questions{suffix}", json={"question": "合成"})

    assert calls[:2] == ["first_observation", "last_observation"]
    expected_calls = {
        "deadline": [],
        "denied": [],
        "on_time": ["answer", "save"],
        "answer_failure": ["answer"],
    }
    assert calls[2:] == expected_calls[case]
    expected_status = {"deadline": 409, "denied": 404, "on_time": 201, "answer_failure": 503}
    assert response.status_code == (
        200 if protocol == "sse" and case in {"on_time", "answer_failure"} else expected_status[case]
    )
    if case == "deadline":
        assert response.json() == {"detail": RETRIEVAL_ERROR}
        assert "text/event-stream" not in response.headers["content-type"]
    if case == "denied":
        assert response.json() == {"detail": "合成撤权"}
        assert "qa_observation_submit_failed" in caplog.text
    if protocol == "sse" and case in {"on_time", "answer_failure"}:
        assert ("event: done" if case == "on_time" else "event: error") in response.text
    retrieval, = [line for line in caplog.messages if line.startswith("qa_retrieval ")]
    final, = [line for line in caplog.messages if line.startswith("qa_attempt_final ")]
    assert ("local_ms=2000.000" if case in {"deadline", "denied"} else "local_ms=500.000") in retrieval
    assert f"timely={str(case in {'on_time', 'answer_failure'}).lower()}" in final
    if case == "deadline":
        assert "status=ranking_timeout phase=observation" in retrieval
        assert "reason=retrieval_timeout phase=observation" in final
    if case == "denied":
        assert "status=http_404 phase=ranking" in retrieval
        assert "reason=access_denied phase=ranking first_failure_ms=1750.000" in final
    if case == "answer_failure":
        assert "status=failed reason=model_unavailable" in final


@pytest.mark.slow
@pytest.mark.parametrize("case", ["early", "changed", "exhausted"])
def test_postgres_index_probe_cancel_checks_remaining_budget_and_snapshot(
    case: str, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with qa_database() as database, replay_model() as upstream:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token, workspace = provision_library(client, isolated_env)
            users = library_users((client, token, workspace), frozenset({"parent"}))
            document, _ = upload_line(users, "合成探测.md", "复核 RT-2741 的封签编号为 MK-4917。")
            form = {"question": "RT-2741 的封签编号是什么？"}
            initial = client.post(questions(users.space_id), headers=users.parent.auth, json=form)
            assert_status(initial, 201)
            assert initial.json()["citations"][0]["document_id"] == document
            app = client.app
            assert isinstance(app, FastAPI)
            schedule = qa_router.qa_index.schedule_readable
            verify = AskRequest.verify_snapshot
            probes: list[str] = []
            checks = 0

            def pending_index(db, context, space, revision, documents, **kwargs):
                batch = schedule(db, context, space, revision, documents, **kwargs)
                stamps = qa_router.qa_index.source_stamps(
                    db, context.selected_workspace(), {int(document)}, context, space,
                )
                assert stamps and batch.has_eligible and not batch.sources
                return replace(batch, sources=stamps)

            def cancel_probe(db, _revision, _batch):
                if case == "changed":
                    with app.state.session_factory.begin() as writer:
                        writer.execute(update(Document).where(
                            Document.id == int(document),
                        ).values(version="r27-cancel-changed"))
                if case != "exhausted":
                    db.execute(text("SET LOCAL statement_timeout = '25ms'"))
                try:
                    db.execute(text("SELECT pg_sleep(3)"))
                except DBAPIError as error:
                    state = getattr(error.orig, "sqlstate", None)
                    assert state == "57014"
                    probes.append(state)
                    raise
                pytest.fail("真实 PostgreSQL 索引探测未收到取消")

            def verify_snapshot(action, db, prepared, sources, deadline):
                nonlocal checks
                checks += 1
                return verify(action, db, prepared, sources, deadline)

            before = len(upstream.embeddings), len(upstream.formats)
            with monkeypatch.context() as injection:
                injection.setattr(qa_router.qa_index, "schedule_readable", pending_index)
                injection.setattr(qa_router.qa_index, "index_batch_status", cancel_probe)
                injection.setattr(AskRequest, "verify_snapshot", verify_snapshot)
                response = client.post(questions(users.space_id, True), headers=users.parent.auth, json=form)
            assert_status(response, 409)
            expected = {"early": INDEX_ERROR, "changed": CHANGED_ERROR, "exhausted": RETRIEVAL_ERROR}
            assert response.json() == {"detail": expected[case]}
            assert probes == ["57014"]
            assert checks == int(case != "exhausted")
            assert (len(upstream.embeddings), len(upstream.formats)) == before


@pytest.mark.slow
def test_postgres_late_observation_runs_after_retrieval_releases_connection(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with qa_database() as database, replay_model() as upstream:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", upstream.origin)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token, workspace = provision_library(client, isolated_env)
            users = library_users((client, token, workspace), frozenset({"parent"}))
            document, _ = upload_line(users, "合成封签.md", "复核 RT-2741 的封签编号为 MK-4917。")
            endpoint = questions(users.space_id)
            form = {"question": "RT-2741 的封签编号是什么？"}
            app = client.app
            assert isinstance(app, FastAPI)
            pool = app.state.database_engine.pool
            assert isinstance(pool, QueuePool)
            gateway = app.state.model_gateway
            rank = qa_router.qa_index.rank
            submit = gateway._submit_observations
            real_clock = qa_router.perf_counter
            ranking_delay = 0.0
            submissions: list[tuple[list[ModelInvocation], Future[None]]] = []

            def record_submission(rows: list[ModelInvocation]) -> Future[None]:
                if ranking_delay:
                    assert pool.checkedout() == 0, "提交观测时召回事务仍持有连接"
                future = submit(rows)
                assert future is not None
                submissions.append((rows, future))
                return future

            def exhaust_budget_during_rank(*args: Any, **kwargs: Any) -> list[qa_router.qa_index.Match]:
                nonlocal ranking_delay
                matches = rank(*args, **kwargs)
                assert matches
                assert len(upstream.embeddings) == before[0] + 1
                assert not submissions, "排序期间不应移交嵌入观测"
                ranking_delay = 2.0
                return matches

            with monkeypatch.context() as inject:
                inject.setattr(gateway, "_submit_observations", record_submission)
                initial = client.post(endpoint, headers=users.parent.auth, json=form)
                assert_status(initial, 201)
                assert initial.json()["citations"][0]["document_id"] == document
                for _, future in submissions:
                    future.result(timeout=5)
                submissions.clear()

                before = len(upstream.embeddings), len(upstream.formats)
                inject.setattr(qa_router.qa_index, "rank", exhaust_budget_during_rank)
                inject.setattr(qa_router, "perf_counter", lambda: real_clock() + ranking_delay)
                response = client.post(endpoint + "/stream", headers=users.parent.auth, json=form)
            assert_status(response, 409)
            assert response.json() == {"detail": RETRIEVAL_ERROR}
            assert "text/event-stream" not in response.headers["content-type"]
            (rows, written), = submissions
            observation, = rows
            # 网关的写入 Future 在事务退出并归还观测容量后完成。
            written.result(timeout=5)
            with app.state.session_factory() as db:
                saved = db.get(ModelInvocation, observation.id)
                assert saved is not None and saved.kind == "embedding" and saved.error_code is None
            assert (len(upstream.embeddings), len(upstream.formats)) == (before[0] + 1, before[1])
            history = client.get(endpoint, headers=users.parent.auth)
            assert_status(history, 200)
            assert [item["id"] for item in history.json()] == [initial.json()["id"]]


@pytest.mark.parametrize(
    ("local", "timely", "accepted"),
    [(0.5, True, True), (0.501, False, True), (1.999, False, True), (2.0, False, False)],
)
def test_preflight_keeps_one_budget_and_exact_boundaries(
    local: float, timely: bool, accepted: bool,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = 0.0
    monkeypatch.setattr(qa_router, "perf_counter", lambda: clock)
    action = AskRequest(Request({"type": "http", "app": SimpleNamespace(state=SimpleNamespace(
        model_gateway=object(), session_factory=object(),
    ))}), None, 1)

    def retrieve(question: str, parent_id: int | None) -> Prepared:
        nonlocal clock
        action.index_wait = 4.0
        action.measure_external(3.0)
        clock = 7.0 + local
        return Prepared(ModelConfig(base_url="", model_name=""), question, parent_id, None)

    monkeypatch.setattr(action, "retrieve", retrieve)
    with caplog.at_level(INFO, qa_router.logger.name):
        if accepted:
            action.prepare("合成预算")
            action.handoff_retrieval()
            action.record_complete("sync", "complete")
        else:
            with pytest.raises(HTTPException) as failure:
                action.prepare("合成预算")
            assert failure.value.status_code == 409 and failure.value.detail == RETRIEVAL_ERROR
            action.record_complete("sync", "failed", failure.value)
    assert len([line for line in caplog.messages if line.startswith("qa_retrieval ")]) == 1
    assert f"timely={str(timely).lower()}" in caplog.text


@pytest.mark.parametrize(
    "boundary", ["after_sql", "pool_checkout", "first_connect", "pre_ping", "spent_in_pool", "spent_on_retry"],
)
def test_only_pre_checkout_pool_contention_can_retry(
    boundary: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    clock = 0.0
    monkeypatch.setattr(qa_router, "perf_counter", lambda: clock)
    monkeypatch.setattr(qa_router.qa_index, "perf_counter", lambda: clock)
    with _engine() as engine:
        assert isinstance(engine.pool, QueuePool)
        state = SimpleNamespace(model_gateway=object(), session_factory=make_session_factory(engine))
        action = AskRequest(Request({"type": "http", "app": SimpleNamespace(state=state)}), None, 1)
        connect = engine.pool.connect
        acquisitions = 0
        completed_sql = 0

        def checkout():
            nonlocal acquisitions, clock
            acquisitions += 1
            if boundary == "spent_in_pool":
                clock = 2.0
                raise PoolTimeout("合成连接争用")
            if boundary == "spent_on_retry":
                if acquisitions == 1:
                    clock = 0.875
                    raise PoolTimeout("合成首次连接争用")
                clock = 2.0
            return connect()

        def fail_after_sql(connection: Connection) -> None:
            nonlocal completed_sql
            connection.exec_driver_sql("SELECT 1").scalar_one()
            completed_sql += 1
            raise PoolTimeout("合成 SQL 后错误")

        def fail_on_driver(dbapi, *_args) -> None:
            nonlocal completed_sql
            cursor = dbapi.cursor()
            try:
                cursor.execute("SELECT 1")
                assert cursor.fetchone() == (1,)
                completed_sql += 1
            finally:
                cursor.close()
            raise PoolTimeout("合成池回调 SQL 后错误")

        if boundary == "pre_ping":
            with engine.connect():
                pass
            monkeypatch.setattr(engine.dialect, "do_ping", fail_on_driver)
        elif boundary == "pool_checkout":
            event.listen(engine, "checkout", fail_on_driver)
        elif boundary == "first_connect":
            event.listen(engine, "first_connect", fail_on_driver)
        elif boundary == "after_sql":
            event.listen(engine, "engine_connect", fail_after_sql)
        monkeypatch.setattr(engine.pool, "connect", checkout)
        with pytest.raises(HTTPException) as failure:
            action.prepare("合成禁止重放")
        action.record_complete("sync", "failed", failure.value)
        assert failure.value.status_code == 409 and failure.value.detail == RETRIEVAL_ERROR
        assert acquisitions == (2 if boundary == "spent_on_retry" else 1)
        assert completed_sql == int(boundary in {"after_sql", "pool_checkout", "first_connect", "pre_ping"})
        assert engine.pool.checkedout() == 0
        assert "pool_contention" in caplog.text


@contextmanager
def _engine() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0, pool_timeout=0.05,
        pool_pre_ping=True,
    )
    track_pool_acquisitions(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_real_waiting_checkout_does_not_inherit_other_threads_activity() -> None:
    entered = Event()
    release = Event()

    def fail_after_checkout(dbapi, _record, _proxy) -> None:
        cursor = dbapi.cursor()
        try:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)
        finally:
            cursor.close()
        entered.set()
        assert release.wait(5), "未释放合成连接获取门闩"
        raise PoolTimeout("合成池回调 SQL 后错误")

    with _engine() as engine, ThreadPoolExecutor(max_workers=1) as executor:
        assert isinstance(engine.pool, QueuePool)
        event.listen(engine, "checkout", fail_after_checkout)
        active = executor.submit(checkout_with_pool_evidence, engine)
        try:
            assert entered.wait(5), "未到达合成 checkout 回调"
            with pytest.raises(UnacquiredPoolTimeout):
                checkout_with_pool_evidence(engine)
        finally:
            release.set()
        with pytest.raises(PoolTimeout) as returned:
            active.result(timeout=5)
        assert not isinstance(returned.value, UnacquiredPoolTimeout)
        assert engine.pool.checkedout() == 0
