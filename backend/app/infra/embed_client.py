"""应用和任务子进程共用的内网向量客户端。"""

from math import hypot, isfinite

import httpx
from pydantic import BaseModel, ConfigDict

EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
EMBEDDING_MODEL_REVISION = "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59"
EMBEDDING_DIMENSIONS = 512
MAX_BATCH = 16
MAX_TEXT = 4096


class EmbeddingUnavailable(Exception):
    pass


class EmbeddingResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    model: str
    dimensions: int
    vectors: list[list[float]]


def normalize_vectors(vectors: list[list[float]], count: int) -> list[list[float]]:
    if len(vectors) != count or len({len(vector) for vector in vectors}) != 1:
        raise ValueError
    result = []
    for vector in vectors:
        if not 1 <= len(vector) <= 16_000 or not all(isfinite(value) for value in vector):
            raise ValueError
        norm = hypot(*vector)
        if not norm or not isfinite(norm):
            raise ValueError
        result.append([value / norm for value in vector])
    return result


class EmbedClient:
    def __init__(self, url: str, token: str):
        self.url = url
        self.token = token

    def embed(self, texts: list[str], *, timeout: float = 5.0) -> list[list[float]]:
        try:
            if not self.token or not 1 <= len(texts) <= MAX_BATCH:
                raise ValueError
            with (
                httpx.Client(
                    timeout=httpx.Timeout(timeout, connect=min(timeout, 1.0)),
                    follow_redirects=False,
                    trust_env=False,
                ) as client,
                client.stream(
                    "POST",
                    self.url,
                    json={"texts": texts},
                    headers={"X-Internal-Token": self.token},
                ) as response,
            ):
                response.raise_for_status()
                payload = bytearray()
                for chunk in response.iter_bytes():
                    payload.extend(chunk)
                    if len(payload) > 240_000:
                        raise ValueError
            result = EmbeddingResponse.model_validate_json(payload)
            if (
                result.model != EMBEDDING_MODEL
                or result.dimensions != EMBEDDING_DIMENSIONS
                or any(len(vector) != EMBEDDING_DIMENSIONS for vector in result.vectors)
            ):
                raise ValueError
            return normalize_vectors(result.vectors, len(texts))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OverflowError):
            raise EmbeddingUnavailable from None
