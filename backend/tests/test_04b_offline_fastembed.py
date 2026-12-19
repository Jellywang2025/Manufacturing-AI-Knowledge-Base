"""仅在显式提供已预置权重时运行真实离线向量服务。"""

from math import hypot, isclose
from os import environ
from pathlib import Path
from secrets import token_urlsafe

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.infra.embed_service import create_embedding_service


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
