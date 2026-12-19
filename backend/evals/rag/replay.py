"""只实现模型 HTTP 边界。评分参考答案保留在回放驱动侧。"""

import json
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from gzip import compress
from hashlib import blake2s
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import perf_counter, sleep
from typing import Any

CODE = re.compile(r"\b[A-Z]{2}-[0-9]{4}\b")
EXCERPT = re.compile(
    r"^资料 ([0-9]+)，[^\n]+\n(.+?)(?=\n\n资料 [0-9]+，|\Z)", re.MULTILINE | re.DOTALL
)
REFUSAL = "当前资料没有可核实的依据。"
VERSION = "rag-wire-extractive-v1"


def vector(text: str) -> list[float]:
    compact = re.sub(r"\s+", "", text.casefold())
    terms = Counter(compact[index : index + 2] for index in range(max(0, len(compact) - 1)))
    for code in CODE.findall(text):
        terms[code.casefold()] += 8
    result = [0.0] * 512
    for term, weight in terms.items():
        number = int.from_bytes(blake2s(term.encode(), digest_size=2).digest())
        result[number % len(result)] += weight
    if not any(result):
        result[0] = 1.0
    return result


@dataclass
class Replay:
    origin: str = ""
    prompts: list[dict[str, str]] = field(default_factory=list)
    formats: list[str] = field(default_factory=list)
    rejected_formats: set[str] = field(default_factory=set)
    rate_limited_chats: int = 0
    rate_limited_embeddings: int = 0
    oversized_chat: bool = False
    gzip_chat: bool = False
    drip_chat: bool = False
    drip_stream: bool = False
    embeddings: list[tuple[str, list[str]]] = field(default_factory=list)
    pause_embedding: bool = False
    embedding_wait_seconds: float = 10.0
    embedding_header_received: Event = field(default_factory=Event)
    embedding_received: Event = field(default_factory=Event)
    resume_embedding: Event = field(default_factory=Event)
    pause_stream: bool = False
    interrupt_stream: bool = False
    first_stream_frame: Event = field(default_factory=Event)
    provider_first_frame_ms: float | None = None
    resume_stream: Event = field(default_factory=Event)


@contextmanager
def replay_model() -> Iterator[Replay]:
    replay = Replay()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if self.path == "/v1/embeddings":
                replay.embedding_header_received.set()
            return True

        def reply(self, payload: bytes, media: str, *, zipped: bool = False) -> None:
            if zipped:
                payload = compress(payload)
            self.send_response(200)
            self.send_header("Content-Type", media)
            if zipped:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def json_reply(self, value: dict, *, zipped: bool = False) -> None:
            self.reply(
                json.dumps(value, ensure_ascii=False).encode(), "application/json", zipped=zipped
            )

        def do_POST(self) -> None:
            started = perf_counter()
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if not body:
                return
            form = json.loads(body)
            if self.path == "/v1/embeddings":
                replay.embeddings.append((form["model"], form["input"]))
                if replay.pause_embedding:
                    replay.embedding_received.set()
                    if not replay.resume_embedding.wait(replay.embedding_wait_seconds):
                        self.send_error(504)
                        return
                if replay.rate_limited_embeddings:
                    replay.rate_limited_embeddings -= 1
                    self.send_error(429)
                    return
                self.json_reply(
                    {
                        "object": "list",
                        "model": form["model"],
                        "data": [
                            {"object": "embedding", "index": index, "embedding": vector(text)}
                            for index, text in enumerate(form["input"])
                        ],
                        "usage": {"prompt_tokens": 0, "total_tokens": 0},
                    }
                )
                return
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            requested_format = form.get("response_format", {}).get("type", "")
            replay.formats.append(requested_format)
            if replay.rate_limited_chats:
                replay.rate_limited_chats -= 1
                self.send_error(429)
                return
            if requested_format in replay.rejected_formats:
                self.send_error(400)
                return
            prompt = json.loads(
                next(
                    message["content"] for message in form["messages"] if message["role"] == "user"
                )
            )
            replay.prompts.append(prompt)
            if replay.oversized_chat:
                self.reply(b" " * 110_000, "application/json", zipped=replay.gzip_chat)
                return
            if replay.drip_chat:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                try:
                    for _ in range(120):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        sleep(0.25)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            requested = set(CODE.findall(prompt["问题"] + " " + prompt.get("上轮问题", "")))
            answer = REFUSAL
            for index, excerpt in EXCERPT.findall(prompt["资料"]):
                if requested.intersection(CODE.findall(excerpt)):
                    answer = f"{excerpt.strip()}[{index}]"
                    break
            common = {"id": "rag-replay", "created": 1, "model": form["model"]}
            usage = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}
            if form.get("stream"):
                frames = [
                    {
                        **common,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": delta, "finish_reason": finish},
                        ],
                    }
                    for delta, finish in (
                        ({"content": answer[: len(answer) // 2]}, None),
                        ({"content": answer[len(answer) // 2 :]}, None),
                        ({}, "stop"),
                    )
                ]
                wire = [f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames]
                wire.append("data: [DONE]\n\n")
                if replay.interrupt_stream:
                    first = wire[0].encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(first) + 64))
                    self.end_headers()
                    self.wfile.write(first)
                    self.wfile.flush()
                elif replay.drip_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(wire[0].encode())
                    self.wfile.flush()
                    try:
                        while not replay.resume_stream.wait(0.25):
                            self.wfile.write(b": upstream alive\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                elif replay.pause_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(wire[0].encode())
                    self.wfile.flush()
                    replay.provider_first_frame_ms = (perf_counter() - started) * 1000
                    replay.first_stream_frame.set()
                    if replay.resume_stream.wait(10):
                        self.wfile.write("".join(wire[1:]).encode())
                else:
                    self.reply("".join(wire).encode(), "text/event-stream")
                return
            if form.get("response_format"):
                answer = json.dumps({"answer": answer}, ensure_ascii=False)
            self.json_reply(
                {
                    **common,
                    "object": "chat.completion",
                    "usage": usage,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": answer},
                            "finish_reason": "stop",
                        }
                    ],
                },
                zipped=replay.gzip_chat,
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        replay.origin = f"http://127.0.0.1:{server.server_port}/v1"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield replay
        finally:
            replay.resume_embedding.set()
            replay.resume_stream.set()
            server.shutdown()
            thread.join(5)
