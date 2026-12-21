"""AC-03 的回环模型服务，仅返回确定性的向量和回答。"""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from secrets import token_urlsafe
from threading import Event, Thread
from typing import Any

import pytest

UNRELATED = "火星卫星光谱频段是多少？"
ANSWER = "合成交接资料给出了设备交接编号。[1]"
LESS_SIMILAR = "A34LOWR"


@dataclass
class Model04b:
    prompts: list[str] = field(default_factory=list)
    answer: str = ANSWER
    pause: bool = False
    received: Event = field(default_factory=Event)
    resume: Event = field(default_factory=Event)


@pytest.fixture
def model_04b(isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[Model04b]:
    model = Model04b()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def reply(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def json_reply(self, body: dict[str, Any]) -> None:
            self.reply(200, "application/json", json.dumps(body, ensure_ascii=False).encode())

        @staticmethod
        def direction(value: str) -> tuple[float, float]:
            if UNRELATED in value:
                return (0.0, 1.0)
            if LESS_SIMILAR in value:
                return (0.98, 0.199)
            return (1.0, 0.0)

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                self.json_reply({"data": [{"id": "default-fixture-model"}]})
            else:
                self.reply(404, "text/plain", b"")

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/embeddings":
                inputs = payload["input"]
                if isinstance(inputs, str):
                    inputs = [inputs]
                dimensions = payload.get("dimensions") or 512
                entries = [
                    {
                        "object": "embedding",
                        "index": index,
                        "embedding": [
                            *self.direction(value),
                            *([0.0] * (dimensions - 2)),
                        ],
                    }
                    for index, value in enumerate(inputs)
                ]
                self.json_reply({"object": "list", "data": entries, "model": payload["model"]})
                return
            if self.path != "/v1/chat/completions":
                self.reply(404, "text/plain", b"")
                return
            model.prompts.append(json.dumps(payload["messages"], ensure_ascii=False))
            if model.pause:
                model.received.set()
                if not model.resume.wait(10):
                    self.reply(504, "text/plain", b"")
                    return
            answer = model.answer
            if payload.get("response_format", {}).get("type") in {"json_object", "json_schema"}:
                answer = json.dumps({"answer": answer}, ensure_ascii=False)
            envelope = {"id": "chatcmpl-ac03", "created": 1, "model": payload["model"]}
            if payload.get("stream"):
                chunks = []
                for delta, finish in (
                    ({"role": "assistant", "content": answer}, None),
                    ({}, "stop"),
                ):
                    chunk = {
                        **envelope,
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    chunks.append("data: " + json.dumps(chunk, ensure_ascii=False))
                self.reply(
                    200,
                    "text/event-stream",
                    "\n\n".join([*chunks, "data: [DONE]", ""]).encode() + b"\n",
                )
                return
            self.json_reply(
                {
                    **envelope,
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": answer},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        base_url = f"http://127.0.0.1:{server.server_port}/v1"
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", base_url)
        monkeypatch.setenv("DEFAULT_LLM_API_KEY", token_urlsafe(32))
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield model
        finally:
            model.resume.set()
            server.shutdown()
            thread.join(10)
            assert not thread.is_alive()
