"""仅在显式提供已预置权重时运行真实离线向量服务。"""

from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import dumps
from math import hypot, isclose
from os import environ
from pathlib import Path
from secrets import token_urlsafe
from threading import Event, Lock, Thread

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from app.core.config import Settings
from app.infra.db import make_session_factory
from app.infra.embed_client import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL, EmbedClient
from app.infra.embed_service import create_embedding_service
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable


@pytest.mark.slow
def test_offline_fastembed_loads_verified_cpu_weights(monkeypatch: pytest.MonkeyPatch) -> None:
    directory = environ.get("MAKB_OFFLINE_EMBEDDING_MODEL_DIR")
    if not directory:
        pytest.skip("需要预置并显式指定经过校验的离线向量模型目录")
    token = token_urlsafe(32)
    monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("APP_SECRET_ENCRYPTION_KEY", token_urlsafe(32))
    monkeypatch.setenv("WORKER_EMBEDDING_TOKEN", token)
    monkeypatch.setenv("WORKER_EMBEDDING_MODEL_DIR", str(Path(directory).resolve()))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    app = create_embedding_service(Settings())  # pyright: ignore[reportCallIssue]
    with TestClient(app) as client:
        endpoint = "/internal/embed"
        form = {"texts": ["工装交接编号 ZX-3102", "物料台账库存盘点"]}
        assert client.post(endpoint, json=form).status_code == 401
        assert (
            client.post(endpoint, headers={"X-Internal-Token": "x"}, json=form).status_code == 401
        )
        header = {"X-Internal-Token": token}
        assert client.post(endpoint, headers=header, json={"texts": []}).status_code == 400
        response = client.post(endpoint, headers=header, json=form)
        assert response.status_code == 200
        result = response.json()
        assert result["model"] == "BAAI/bge-small-zh-v1.5"
        assert result["dimensions"] == 512
        first, second = result["vectors"]
        assert len(first) == len(second) == 512 and first != second
        assert all(isclose(hypot(*vector), 1.0, abs_tol=1e-5) for vector in (first, second))
        assert client.post(endpoint, headers=header, json=form).json() == result


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_internal_embedding_rechecks_before_sending_private_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers_written, received = Event(), Event()
    bodies = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            received.set()

    handle = httpx.AsyncHTTPTransport.handle_async_request

    async def intercept(
        transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        async def trace(event, _info):
            if event == "http11.send_request_headers.complete":
                headers_written.set()

        request.extensions["trace"] = trace
        return await handle(transport, request)

    def check() -> None:
        assert headers_written.is_set()
        raise HTTPException(409, "合成资料已变更")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            client = EmbedClient(
                f"http://127.0.0.1:{server.server_port}/internal/embed", token_urlsafe(32)
            )
            with pytest.raises(HTTPException, match="合成资料已变更"):
                client.embed(["已失效的合成资料"], authorize=check)
            assert received.wait(5)
            assert bodies == [b""]
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_internal_embedding_limits_abandoned_authorizations_until_connections_return(
    tmp_path: Path,
) -> None:
    release, all_returned, empty_bodies = Event(), Event(), Event()
    lock = Lock()
    bodies: list[bytes] = []
    entered = returned = 0
    capacity = 16
    database = f"sqlite:///{(tmp_path / 'authorization.db').as_posix()}"
    engine = create_engine(database, pool_size=capacity, max_overflow=0)
    assert isinstance(engine.pool, QueuePool)
    factory = make_session_factory(engine)

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            with lock:
                bodies.append(body)
                if len(bodies) == capacity + 1:
                    empty_bodies.set()
            if not body:
                return
            data = dumps({
                "model": EMBEDDING_MODEL,
                "dimensions": EMBEDDING_DIMENSIONS,
                "vectors": [[1.0, *([0.0] * (EMBEDDING_DIMENSIONS - 1))]],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    @contextmanager
    def authorize() -> Iterator[None]:
        nonlocal entered, returned
        with factory() as db:
            db.execute(text("SELECT 1"))
            with lock:
                entered += 1
            assert release.wait(30)
            yield
        with lock:
            returned += 1
            if returned == capacity:
                all_returned.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        gateway = ModelGateway(Settings(
            database_url=SecretStr(database),
            app_secret_encryption_key=SecretStr(token_urlsafe(32)),
            worker_embedding_url=f"http://127.0.0.1:{server.server_port}/internal/embed",
            worker_embedding_token=SecretStr(token_urlsafe(32)),
        ))
        config = ModelConfig(base_url="", model_name=EMBEDDING_MODEL)
        try:
            assert gateway.uses_local_embeddings
            for _ in range(capacity + 1):
                with pytest.raises(ModelUnavailable):
                    gateway.embeddings(config, ["合成授权验证"], authorize=authorize, local_timeout=0.45)
            assert entered == capacity == engine.pool.checkedout()
            assert empty_bodies.wait(4) and bodies == [b""] * (capacity + 1), len(bodies)
            release.set()
            assert all_returned.wait(4) and engine.pool.checkedout() == 0
            vectors = gateway.embeddings(config, ["恢复后的合成检查"], authorize=authorize)
            assert len(vectors[0]) == EMBEDDING_DIMENSIONS and vectors[0][0] == 1.0
            assert bodies[-1] and entered == returned == capacity + 1
            assert engine.pool.checkedout() == 0
        finally:
            release.set()
            server.shutdown()
            worker.join(5)
            engine.dispose()
