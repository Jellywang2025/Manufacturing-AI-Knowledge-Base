"""知识问答契约的隔离数据库和外部模型边界。"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from json import loads
from os import environ
from time import monotonic, sleep
from typing import cast
from uuid import uuid4

import httpx
import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy.engine import make_url
from test_knowledge_library_contract import DOCUMENTS, SPACES, Library
from test_system_contract import (
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    create_workspace,
    serialized,
)
from test_system_contract import assert_status as assert_httpx_status

MODEL_URL = "http://127.0.0.1:17891/v1"


def assert_status(response: httpx.Response | httpx2.Response, *expected: int) -> None:
    assert_httpx_status(cast(httpx.Response, response), *expected)


@contextmanager
def qa_database() -> Iterator[str]:
    # 每个用例单独建库，扩展、迁移和数据互不共享。运行者提供隔离实例。
    if not (value := environ.get("MAKB_QA_TEST_POSTGRES_URL")):
        pytest.skip("需要通过 MAKB_QA_TEST_POSTGRES_URL 提供独占测试 PostgreSQL 实例")
    url = make_url(value)
    assert url.drivername == "postgresql+psycopg"
    control_url = url.set(drivername="postgresql").render_as_string(hide_password=False)
    name = "makb_qa_" + uuid4().hex
    with psycopg.connect(control_url, autocommit=True) as control:
        control.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            # 安装应用扩展由产品迁移负责。基线可先查验服务器确有 pgvector。
            with psycopg.connect(
                url.set(database=name, drivername="postgresql").render_as_string(
                    hide_password=False
                )
            ) as db:
                assert db.execute(
                    "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
                ).fetchone()
            yield url.set(database=name).render_as_string(hide_password=False)
        finally:
            control.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture
def qa_library(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Library]:
    with qa_database() as url:
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", MODEL_URL)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "qa-factory", "合同与资料验收厂")
            yield client, token, workspace["id"]


@dataclass
class ModelTraffic:
    prompts: list[str] = field(default_factory=list)
    embedded: list[str] = field(default_factory=list)
    angles: dict[str, tuple[float, float]] = field(default_factory=dict)
    answer: str = "已根据本次可用依据答复。[1][2][3]"

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(f"{MODEL_URL}/"), "合成资料只能发送给本地模型替身"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "default-fixture-model"}]})
        payload = loads(request.content)
        if request.url.path == "/v1/embeddings":
            inputs = payload["input"]
            if isinstance(inputs, str):
                inputs = [inputs]
            dimensions = int(payload.get("dimensions", 1536))
            data = []
            for index, value in enumerate(inputs):
                assert isinstance(value, str)
                self.embedded.append(value)
                x, y = next((pair for token, pair in self.angles.items() if token in value), (1, 0))
                data.append({"index": index, "embedding": [x, y, *([0.0] * (dimensions - 2))]})
            return httpx.Response(200, json={"object": "list", "data": data})
        assert request.url.path == "/v1/chat/completions", request.url.path
        self.prompts.append(serialized(payload["messages"]))
        answer = self.answer
        if payload.get("response_format"):
            answer = serialized({"answer": answer})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}]},
        )


@pytest.fixture
def model_traffic(monkeypatch: pytest.MonkeyPatch) -> ModelTraffic:
    traffic = ModelTraffic()

    def sync(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        request.read()
        return traffic.respond(request)

    async def async_(
        _transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        await request.aread()
        return traffic.respond(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_)
    return traffic


def upload_original(
    client: TestClient,
    actor: dict[str, str],
    space_id: ObjectId,
    filename: str,
    original: bytes,
    **metadata: object,
) -> ObjectId:
    form = {"version": "签署版", "status": "ACTIVE", **metadata}
    response = client.post(
        f"{SPACES}/{space_id}/documents",
        headers=actor,
        data={"metadata": serialized(form)},
        files={"file": (filename, original, "application/pdf")},
    )
    assert_status(response, 201)
    return response.json()["id"]


def recognized(client: TestClient, actor: dict[str, str], document_id: ObjectId) -> JsonObject:
    deadline = monotonic() + 25
    while monotonic() < deadline:
        response = client.get(f"{DOCUMENTS}/{document_id}/recognition", headers=actor)
        assert_status(response, 200)
        state = response.json()
        if state["status"] == "READY":
            return state
        assert state["status"] in {"QUEUED", "PROCESSING"}, state
        sleep(0.1)
    pytest.fail("已上传的合成原件未在时限内经公开入口进入识别就绪状态")


def ask(client: TestClient, auth: dict[str, str], space_id: ObjectId, question: str) -> JsonObject:
    # 拟定：空间下创建一次问答，返回能逐次鉴权回看的记录及引用。
    response = client.post(
        f"{SPACES}/{space_id}/questions", headers=auth, json={"question": question}
    )
    assert response.status_code in (200, 201), (
        f"空间问答应返回业务结果，HTTP {response.status_code}: {response.text}"
    )
    return response.json()


def question_url(space: ObjectId, record: JsonObject) -> str:
    return f"{SPACES}/{space}/questions/{record['id']}"


def citation_url(space: ObjectId, record: JsonObject, citation: JsonObject) -> str:
    return f"{question_url(space, record)}/citations/{citation['id']}"
