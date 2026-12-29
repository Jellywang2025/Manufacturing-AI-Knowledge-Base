"""由进程配置选择的可选消息传输。生产缺省使用 PostgreSQL 队列。"""

from hashlib import sha256
from json import dumps
from os import getenv
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import JsonValue

from app.modules.harness.events import ExternalTransport


class MockTransport:
    """独立文件邮箱模拟消息代理，重复交付同一标识不增加消息。"""

    def __init__(self, directory: Path):
        self.directory = directory

    def publish(
        self, *, workspace_id: int, event_id: str, event_type: str, payload: dict[str, JsonValue],
    ) -> None:
        destination = self.directory / str(workspace_id)
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        filename = destination / (sha256(event_id.encode()).hexdigest() + ".json")
        if filename.exists():
            return
        temporary = filename.with_suffix(f".{uuid4().hex}.tmp")
        body = {"workspace_id": workspace_id, "event_id": event_id, "event_type": event_type, "payload": payload}
        try:
            temporary.write_text(dumps(body, ensure_ascii=False), encoding="utf-8")
            temporary.replace(filename)
        finally:
            temporary.unlink(missing_ok=True)


class HttpTransport:
    def __init__(self, endpoint: str):
        target = urlsplit(endpoint)
        if target.scheme != "https" or not target.hostname or target.username or target.password or target.fragment:
            raise ValueError("Harness 消息网关需要受运维控制的 HTTPS 地址")
        self.endpoint = endpoint

    def publish(
        self, *, workspace_id: int, event_id: str, event_type: str, payload: dict[str, JsonValue],
    ) -> None:
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = client.post(
                self.endpoint, headers={"Idempotency-Key": f"{workspace_id}:{event_id}"},
                json={"workspace_id": workspace_id, "event_id": event_id, "event_type": event_type, "payload": payload},
            )
            response.raise_for_status()


def configured_transport() -> ExternalTransport | None:
    match getenv("HARNESS_EVENT_TRANSPORT", "pg"):
        case "pg":
            return None
        case "mock":
            directory = Path(getenv("HARNESS_MOCK_MQ_DIR", ""))
            if not directory.is_absolute():
                raise ValueError("模拟消息邮箱需要明确的绝对目录")
            return MockTransport(directory)
        case "external":
            return HttpTransport(getenv("HARNESS_MQ_ENDPOINT", ""))
        case _:
            raise ValueError("Harness 传输必须是 pg、mock 或 external")
