"""使用本机向量响应验证 Worker 任务的三段现势授权。"""

import os
from contextlib import contextmanager
from threading import Event
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text

from app.infra.model_gateway import ModelGateway
from app.infra.worker_queue import Queue, enqueue
from app.modules.knowledge.models import Document
from app.modules.knowledge.qa_models import Embedding
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage, SourceLine
from app.worker import execute
from tests.test_knowledge_library_contract import Member, create_space
from tests.test_raw_warehouse_contract import warehouse_database  # noqa: F401
from tests.test_system_04a_model_settings import (
    account,
    loopback_headers,  # noqa: F401
    loopback_model,  # noqa: F401
)
from tests.test_system_contract import (
    API,
    MODEL_SETTINGS,
    USERS,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
)

pytestmark = [pytest.mark.slow, pytest.mark.usefixtures("warehouse_database")]


@pytest.mark.parametrize("revocation", ["none", "headers", "response"])
def test_index_task_keeps_each_wire_check_outside_database_transaction(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    loopback_model: tuple[str, list[tuple[str, str, str]]],  # noqa: F811
    loopback_headers: tuple[Event, list[str]],  # noqa: F811
    revocation: str,
) -> None:
    if not os.environ.get("MAKB_RAW_TEST_POSTGRES_URL"):
        pytest.skip("需要独占 PostgreSQL 检验真实事务和行锁")
    base, requests = loopback_model
    arrived, _ = loopback_headers
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", "")
    monkeypatch.setenv("DEFAULT_EMBEDDING_MODEL", "deployment-vector")
    with open_client() as client:
        app = client.app
        assert isinstance(app, FastAPI)
        factory = app.state.session_factory
        token = admin_token(client, isolated_env)
        workspace = int(create_workspace(client, token, "worker-index", "Worker 资料")["id"])
        auth = headers(token, workspace)
        department = create_department(client, auth, "采购")["id"]
        role = create_role(client, auth, role_payload("ALL", permissions=["knowledge:read"]))["id"]
        reader = account(client, auth, "current_reader", department, [role])
        space = create_space(client, auth, "资料", [Member(reader.id, reader.username, reader.auth)])
        assert_status(client.put(MODEL_SETTINGS, headers=auth, params={"kind": "embedding"}, json={
            "base_url": f"{base}/worker-index/v1", "model_name": "workspace-vector",
        }), 200, 204)
        creator = client.get(f"{API}/auth/me", headers=auth).json()["user_id"]
        page = RecognitionPage(page_no=1, source="ELECTRONIC", lines=[
            SourceLine(page_no=1, text="合成资料内容", bbox=(0.1, 0.1, 0.8, 0.2), confidence=1.0),
        ])
        queue = Queue(factory, lease_seconds=30)
        with factory.begin() as db:
            document = Document(
                space_id=space, filename="source.pdf", object_key=uuid4().hex,
                media_type="application/pdf", uploaded_by=creator, version="V1",
                status="ACTIVE", scope_type="COMPANY", allow_download=False,
            )
            db.add(document)
            db.flush()
            doc_id = document.id
            db.add(RecognitionJob(
                document_id=doc_id, status="READY", worker_task_id=-1,
                pages=[page.model_dump(mode="json")],
            ))
            enqueue(db, workspace, "index_recognition", {"document_id": doc_id, "recognition_id": -1})

        calls = []
        original_embeddings = ModelGateway.embeddings
        stream = httpx.Client.stream
        revoked = False

        def revoke() -> None:
            nonlocal revoked
            assert arrived.wait(4)
            assert_status(client.post(f"{USERS}/{reader.id}/disable", headers=auth), 204)
            revoked = True

        def embeddings(gateway, config, texts, *, authorize=None, authorize_body=None):
            assert authorize is not None and authorize_body is None

            @contextmanager
            def guard():
                calls.append("check")
                with authorize():
                    with factory() as observer:
                        assert not observer.scalar(text("""
                            SELECT EXISTS (
                                SELECT 1 FROM pg_stat_activity
                                WHERE datname = current_database() AND pid <> pg_backend_pid()
                                  AND backend_type = 'client backend' AND xact_start IS NOT NULL
                            )
                        """))
                    yield

            return original_embeddings(gateway, config, texts, authorize=guard)

        @contextmanager
        def intercept(transport, method, url, **kwargs):
            original_trace = kwargs["extensions"]["trace"]

            def trace(event, details):
                original_trace(event, details)
                if revocation == "headers" and event == "http11.send_request_headers.complete":
                    revoke()

            kwargs["extensions"] = {**kwargs["extensions"], "trace": trace}
            with stream(transport, method, url, **kwargs) as response:
                if revocation == "response":
                    revoke()
                yield response

        monkeypatch.setattr(ModelGateway, "embeddings", embeddings)
        monkeypatch.setattr(httpx.Client, "stream", intercept)
        claim = queue.claim()
        assert claim is not None and claim.kind == "index_recognition"
        execute(app, queue, claim)
        assert calls == ["check"] * 3
        assert revoked == (revocation != "none")
        assert len(requests) == int(revocation != "headers")
        if requests:
            assert requests[0][0].endswith("/worker-index/v1/embeddings")
            assert requests[0][1] == "workspace-vector"
        with factory() as db:
            assert db.scalar(select(func.count(Embedding.digest)).where(
                Embedding.document_id == doc_id,
            )) == int(revocation == "none")
