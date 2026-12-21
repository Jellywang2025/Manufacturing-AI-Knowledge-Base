"""通过全新解释器及实际回环 HTTP 验证离线与外置网关的启动边界。"""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from logging import WARNING, StreamHandler, getLogger
from pathlib import Path
from secrets import token_urlsafe
from threading import Event, Thread
from time import perf_counter
from typing import Any

import pytest


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_offline_gateway_owns_no_provider_sdk_and_remote_is_constructed_ready(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    script = Path(__file__).resolve()
    result = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')",
            str(script), str(tmp_path),
        ],
        cwd=script.parents[1],
        env={**os.environ, "OPENAI_LOG": "debug"},
        capture_output=True,
        text=True,
        encoding="utf-8",
            errors="replace",
        timeout=80,
        check=False,
    )
    with capsys.disabled():
        print(result.stdout, end="")
    assert result.returncode == 0, result.stderr


def verify_gateway(directory: Path) -> None:
    import gc

    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient
    from pydantic import SecretStr
    from sqlalchemy import select

    started = perf_counter()
    from app.core.config import Settings
    from app.infra.model_gateway import ModelConfig, ModelGateway, ModelInvocation, ModelUnavailable
    from app.main import create_app

    def loaded() -> int:
        return sum(name.partition(".")[0] == "openai" for name in sys.modules)

    def snapshot(label: str) -> None:
        print(json.dumps({
            "snapshot": label, "ms": round((perf_counter() - started) * 1000, 3),
            "sdk_modules": loaded(), "tracked": len(gc.get_objects()), "modules": len(sys.modules),
        }), flush=True)

    offline_loaded = [loaded()]
    snapshot("after-import")
    cancelling = Event()
    release = Event()
    paths: list[str] = []
    rejected_inner = False
    prompt_marker = "synthetic-chat-log-marker"

    class Receiver(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            paths.append(self.path)
            self.reply(200, {"data": [{"id": "synthetic"}]})

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            paths.append(self.path)
            if self.path == "/internal/embed":
                self.reply(503 if rejected_inner else 200, {
                    "model": "BAAI/bge-small-zh-v1.5", "dimensions": 512,
                    "vectors": [[1.0, *([0.0] * 511)] for _ in payload["texts"]],
                })
            elif self.path == "/vision/chat/completions":
                self.reply(200, {"choices": [{"message": {"content": "合成视觉提示"}}]})
            elif self.path == "/reject/chat/completions":
                self.reply(401, {"error": {"message": "合成拒绝", "type": "invalid_request_error"}})
            elif self.path == "/v1/embeddings":
                cancelling.set()
                if not release.wait(5):
                    self.reply(504, {})
            else:
                assert self.path == "/v1/chat/completions"
                assert any(prompt_marker in message["content"] for message in payload["messages"])
                self.reply(200, {
                    "id": "chatcmpl-synthetic", "created": 1, "model": "synthetic",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "合成答复"}}],
                })

        def reply(self, status: int, value: dict[str, Any]) -> None:
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        loopback = Thread(target=server.serve_forever, daemon=True)
        loopback.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            settings = Settings(
                database_url=SecretStr(f"sqlite+pysqlite:///{(directory / 'gateway.db').as_posix()}"),
                app_secret_encryption_key=SecretStr(Fernet.generate_key().decode()),
                storage_backend="local",
                storage_local_root=directory / "storage",
                bootstrap_fde_admin_username="test_admin",
                bootstrap_fde_admin_password=SecretStr(token_urlsafe(24) + "Aa9!"),
                sqlite_inline_worker=False,
                llm_mock_mode=True,
                worker_embedding_url=origin + "/internal/embed",
                worker_embedding_token=SecretStr("synthetic-local-token"),
                ocr_local_vision_url=SecretStr(origin + "/vision"),
                ocr_local_vision_model="synthetic",
            )
            app = create_app(settings)
            with TestClient(app):
                snapshot("offline-lifespan-ready")
                offline = app.state.model_gateway
                factory = app.state.session_factory
                config = ModelConfig(base_url=origin + "/v1", model_name="synthetic")
                offline_loaded.append(loaded())
                assert offline.embeddings(config, ["合成资料"])[0] == [1.0, *([0.0] * 511)]
                rejected_inner = True
                with pytest.raises(ModelUnavailable):
                    offline.embeddings(config, ["合成错误"])
                checks = []

                @contextmanager
                def authorize():
                    checks.append("fresh")
                    yield

                assert offline.local_visual_hints(b"synthetic", authorize=authorize) == [
                    {"text": "合成视觉提示"}
                ]
                assert checks == ["fresh", "fresh"]
                assert offline.test_connection(config)
                with pytest.raises(ModelUnavailable):
                    offline.answer(config, "合成问题", "")
                # 无内网向量时，离线直调继续给出原不可用语义。
                without_local = ModelGateway(settings.model_copy(update={"worker_embedding_url": ""}))
                try:
                    with pytest.raises(ModelUnavailable):
                        without_local.embeddings(config, ["合成直调"])
                finally:
                    without_local.close_observations()
                assert paths == ["/internal/embed", "/internal/embed", "/vision/chat/completions"]
                with factory() as db:
                    errors = db.scalars(select(ModelInvocation.error_code).order_by(ModelInvocation.id)).all()
                    assert errors == [None, "EMBEDDING_UNAVAILABLE", "MODEL_UNAVAILABLE"]
                offline_loaded.append(loaded())
                snapshot("offline-business-complete")

                provider_logs = StringIO()
                provider_logger = getLogger("openai")
                log_handler = StreamHandler(provider_logs)
                provider_logger.addHandler(log_handler)
                remote = ModelGateway(settings.model_copy(update={
                    "llm_mock_mode": False,
                    "worker_embedding_url": "",
                }), factory)
                try:
                    # 默认地址为空，使用构造之后提供的工作空间配置。
                    assert not remote.default.base_url and loaded() > 0
                    snapshot("remote-constructed")
                    assert remote.test_connection(config)
                    assert remote.answer(config, prompt_marker, "") == "合成答复"
                    assert prompt_marker not in provider_logs.getvalue(), "SDK 日志包含请求正文"
                    assert provider_logger.level == WARNING
                    with pytest.raises(ModelUnavailable):
                        remote.answer(config.model_copy(update={"base_url": origin + "/reject"}), "拒绝", "")
                    stop = Event()
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        result = executor.submit(remote.embeddings, config, ["合成取消"], shutdown=stop)
                        try:
                            assert cancelling.wait(5)
                            stop.set()
                            with pytest.raises(ModelUnavailable):
                                result.result(timeout=5)
                        finally:
                            release.set()
                    with factory() as db:
                        row = db.scalars(select(ModelInvocation.error_code).order_by(ModelInvocation.id)).all()
                        assert row[-4:] == [None, "MODEL_HTTP_401", "MODEL_HTTP_401", "MODEL_CANCELLED"]
                    sent = paths.copy()
                    with pytest.raises(ModelUnavailable):
                        offline.answer(config, "混合实例下仍走离线", "")
                    assert paths == sent
                finally:
                    remote.close_observations()
                    provider_logger.removeHandler(log_handler)
            snapshot("after-exit")
        finally:
            server.shutdown()
            loopback.join(timeout=5)
    assert offline_loaded == [0, 0, 0], f"离线流程加载了未使用的 SDK：{offline_loaded}"


if __name__ == "__main__":
    verify_gateway(Path(sys.argv[2]))
