"""使用本机向量响应验证 Worker 任务的三段现势授权。"""

import os
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import perf_counter, sleep
from typing import cast
from uuid import uuid4

import anyio
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text
from test_04b_qa_security_contract import assert_status

from app.infra.model_gateway import ModelInvocation
from app.infra.worker_queue import Queue, Task, enqueue, finish
from app.modules.knowledge.models import Document
from app.modules.knowledge.qa_models import Embedding
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage, SourceLine
from app.modules.system.audit import audit
from app.modules.system.models import SystemConfig
from app.modules.system.service import MODEL_CONFIG_KEYS
from app.worker import execute, queue_qa_backfill, supervise
from evals.rag.replay import replay_model
from tests.test_knowledge_library_contract import Member, create_space
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_04a_model_settings import account
from tests.test_system_contract import (
    API,
    MODEL_SETTINGS,
    USERS,
    OpenClient,
    admin_token,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
)

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures("warehouse_database")]


@pytest.mark.parametrize("revocation", [
    "none", "legacy-page", "before-claim", "headers", "response",
    pytest.param("shutdown", marks=pytest.mark.skipif(os.name != "posix", reason="真实容器子进程停机时序")),
    pytest.param("shutdown-model-failure", marks=pytest.mark.skipif(os.name != "posix", reason="真实容器子进程停机时序")),
    "shutdown-in-flight",
])
def test_index_task_rechecks_reader_and_releases_transaction_during_model_wait(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    revocation: str,
) -> None:
    if not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"):
        pytest.skip("需要独占 PostgreSQL 检验真实事务和行锁")
    if revocation.startswith("shutdown"):
        # 真实子进程从临时目录启动，需要显式找到本次检出的 app.worker。
        monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", "")
    monkeypatch.setenv("DEFAULT_EMBEDDING_MODEL", "deployment-vector")
    with replay_model() as upstream, open_client() as client:
        app = client.app
        assert isinstance(app, FastAPI)
        factory = app.state.session_factory
        token = admin_token(client, isolated_env)
        workspace = int(create_workspace(client, token, "worker-index", "Worker 资料")["id"])
        auth = headers(token, workspace)
        department = create_department(client, auth, "采购")["id"]
        role = create_role(client, auth, role_payload("ALL", permissions=["knowledge:read"]))["id"]
        reader = account(client, auth, "current_reader", department, [role])
        space = create_space(
            client, auth, "资料", [Member(reader.id, reader.username, reader.auth)]
        )
        assert_status(
            client.put(
                MODEL_SETTINGS,
                headers=auth,
                params={"kind": "embedding"},
                json={
                    "base_url": upstream.origin,
                    "model_name": "workspace-vector",
                },
            ),
            200,
            204,
        )
        creator = client.get(f"{API}/auth/me", headers=auth).json()["user_id"]
        page = RecognitionPage(
            page_no=1,
            source="ELECTRONIC",
            lines=[
                SourceLine(
                    page_no=1, text="合成资料内容", bbox=(0.1, 0.1, 0.8, 0.2), confidence=1.0
                ),
            ],
        )
        queue = Queue(factory, lease_seconds=30)
        with factory.begin() as db:
            document = Document(
                space_id=space,
                filename="source.pdf",
                object_key=uuid4().hex,
                media_type="application/pdf",
                uploaded_by=creator,
                version="V1",
                status="ACTIVE",
                scope_type="COMPANY",
                allow_download=False,
            )
            db.add(document)
            db.flush()
            doc_id = document.id
            db.add(
                RecognitionJob(
                    document_id=doc_id,
                    status="READY",
                    worker_task_id=-1,
                    pages=[page.model_dump(mode="json", exclude_defaults=revocation == "legacy-page")],
                )
            )
            enqueue(
                db, workspace, "index_recognition", {"document_id": doc_id, "recognition_id": -1}
            )

        if revocation == "before-claim":
            assert_status(client.post(f"{USERS}/{reader.id}/disable", headers=auth), 204)
        claim = queue.claim()
        assert claim is not None and claim.kind == "index_recognition"
        if revocation in {"headers", "response"}:
            headers_written, resume_body = Event(), Event()
            if revocation == "headers":
                handle = httpx.AsyncHTTPTransport.handle_async_request

                async def intercept(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
                    original = cast(Callable[..., Awaitable[None]], request.extensions["trace"])

                    async def trace(name: str, details: dict) -> None:
                        if name == "http11.send_request_headers.complete":
                            headers_written.set()
                            assert await anyio.to_thread.run_sync(resume_body.wait, 6)
                        await original(name, details)

                    request.extensions["trace"] = trace
                    return await handle(transport, request)

                monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
            else:
                upstream.pause_embedding = True
            with ThreadPoolExecutor(max_workers=1) as worker:
                pending = worker.submit(execute, app, queue, claim)
                try:
                    assert upstream.embedding_header_received.wait(5)
                    if revocation == "headers":
                        assert headers_written.wait(5)
                        assert not upstream.embedding_received.is_set()
                    else:
                        assert upstream.embedding_received.wait(5)
                    with factory() as observer:
                        assert not observer.scalar(
                            text("""
                            SELECT EXISTS (
                                SELECT 1 FROM pg_stat_activity
                                WHERE datname = current_database() AND pid <> pg_backend_pid()
                                  AND backend_type = 'client backend' AND xact_start IS NOT NULL
                            )
                        """)
                        )
                    assert_status(client.post(f"{USERS}/{reader.id}/disable", headers=auth), 204)
                finally:
                    resume_body.set()
                    upstream.resume_embedding.set()
                pending.result(timeout=6)
        elif revocation == "shutdown-in-flight":
            upstream.pause_embedding = True
            upstream.embedding_wait_seconds = 18
            shutdown = Event()
            with ThreadPoolExecutor(max_workers=1) as worker:
                pending = worker.submit(supervise, queue, claim, shutdown, lambda: None)
                try:
                    assert upstream.embedding_received.wait(30)
                    shutdown.set()
                    pending.result(timeout=12)
                    assert not upstream.resume_embedding.is_set()
                finally:
                    shutdown.set()
                    upstream.resume_embedding.set()
            with factory() as db:
                invocation = db.scalars(select(ModelInvocation).where(ModelInvocation.kind == "embedding")).one()
                assert invocation.error_code == "MODEL_CANCELLED"
                assert invocation.usage is None
                assert db.scalar(select(func.count(Embedding.digest)).where(Embedding.document_id == doc_id)) == 0
            assert len(upstream.embeddings) == 1
            return
        elif revocation.startswith("shutdown"):
            failed_model = revocation == "shutdown-model-failure"
            if failed_model:
                upstream.rate_limited_embeddings = 2
            upstream.pause_embedding = True
            shutdown = Event()
            with ThreadPoolExecutor(max_workers=1) as worker:
                pending = worker.submit(supervise, queue, claim, shutdown, lambda: None)
                try:
                    # 子进程已经走到真模型边界后再制造观测写入阻塞。
                    assert upstream.embedding_received.wait(30)
                    with factory.begin() as held:
                        held.execute(text("LOCK TABLE ai_model_invocation IN ACCESS EXCLUSIVE MODE"))
                        upstream.resume_embedding.set()
                        deadline = perf_counter() + 5
                        while perf_counter() < deadline:
                            # 实际任务子进程已提交写入请求，数据库因测试显式持锁尚未接纳。
                            if held.scalar(text("""
                                SELECT EXISTS (
                                    SELECT 1 FROM pg_locks
                                    WHERE relation = 'ai_model_invocation'::regclass
                                      AND mode = 'RowExclusiveLock' AND NOT granted
                                )
                            """)):
                                break
                            sleep(0.02)
                        else:
                            pytest.fail("任务子进程未到达模型观测的真实写入时序")
                        shutdown.set()
                        sleep(0.25)
                finally:
                    upstream.resume_embedding.set()
                    shutdown.set()
                pending.result(timeout=8)
            with factory() as db:
                invocation = db.scalars(select(ModelInvocation).where(ModelInvocation.kind == "embedding")).one()
                assert invocation.model_name == "workspace-vector"
                assert invocation.error_code == ("MODEL_HTTP_429" if failed_model else None)
                assert invocation.latency_ms > 0
            assert len(upstream.embeddings) == (2 if failed_model else 1)
            with factory() as db:
                count = db.scalar(select(func.count(Embedding.digest)).where(Embedding.document_id == doc_id))
            assert count == int(not failed_model)
            return
        else:
            execute(app, queue, claim)
        assert len(upstream.embeddings) == int(revocation in {"none", "legacy-page", "response"})
        if upstream.embeddings:
            assert upstream.embeddings[0] == ("workspace-vector", ["合成资料内容"])
        with factory() as db:
            assert db.scalar(
                select(func.count(Embedding.digest)).where(
                    Embedding.document_id == doc_id,
                )
            ) == int(revocation in {"none", "legacy-page"})


def test_backfill_index_continues_to_other_workspaces_with_an_invalid_model_config(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        app = client.app
        assert isinstance(app, FastAPI)
        factory = app.state.session_factory
        token = admin_token(client, isolated_env)
        broken = int(create_workspace(client, token, "qa-config-error", "坏配置空间")["id"])
        healthy = int(create_workspace(client, token, "qa-config-healthy", "正常资料空间")["id"])
        auth = headers(token, healthy)
        department = create_department(client, auth, "综合")["id"]
        role = create_role(client, auth, role_payload("ALL", permissions=["knowledge:read"]))["id"]
        reader = account(client, auth, "backfill_reader", department, [role])
        space = create_space(
            client, auth, "待补索引资料", [Member(reader.id, reader.username, reader.auth)]
        )
        creator = client.get(f"{API}/auth/me", headers=auth).json()["user_id"]
        with factory.begin() as db:
            db.add(
                SystemConfig(
                    workspace_id=broken,
                    key=MODEL_CONFIG_KEYS["chat"],
                    encrypted_value=app.state.credential_cipher.encrypt("invalid synthetic JSON"),
                )
            )
            document = Document(
                space_id=space,
                filename="source.pdf",
                object_key=uuid4().hex,
                media_type="application/pdf",
                uploaded_by=creator,
                version="V1",
                status="ACTIVE",
                scope_type="COMPANY",
                allow_download=False,
            )
            db.add(document)
            db.flush()
            doc_id = document.id
            db.add(RecognitionJob(document_id=doc_id, status="READY", pages=[]))
            # 与正常设置入口同样只写不含凭据的审计。旧任务的模型及资料代次完全相同。
            audit(
                db,
                creator,
                healthy,
                "model.update",
                after={"kind": "embedding", "credential_changed": True},
            )
            model = app.state.model_gateway
            revision = model.embedding_revision(model.default)

            stale = enqueue(
                db,
                healthy,
                "index_recognition",
                {
                    "document_id": doc_id,
                    "recognition_id": 0,
                    "document_version": "V1",
                    "fact_revision": "0",
                    "model_revision": revision,
                    "credential_revision": "0",
                },
            )
            old_task = db.get(Task, stale)
            assert old_task is not None
            finish(old_task, "DEAD_LETTER", "合成旧模型失败")

        queue = Queue(factory)
        queue_qa_backfill(app, queue, Event())
        queue_qa_backfill(app, queue, Event())
        with factory() as db:
            scheduled = db.scalars(
                select(Task).where(
                    Task.kind == "index_recognition",
                    Task.state == "QUEUED",
                )
            ).all()
            assert [(row.workspace_id, row.payload["document_id"]) for row in scheduled] == [
                (healthy, doc_id)
            ]
            new_payload = scheduled[0].payload
            assert new_payload["model_revision"] == revision
            assert int(new_payload["credential_revision"]) > 0
            assert (new_payload["document_version"], new_payload["fact_revision"]) == ("V1", "0")
