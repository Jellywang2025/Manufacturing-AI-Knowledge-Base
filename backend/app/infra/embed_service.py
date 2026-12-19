"""仅由 Worker 主进程启用的离线 CPU 向量服务。"""

import argparse
from asyncio import Lock
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
from secrets import compare_digest
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from typing import Annotated
from urllib.request import urlopen

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.core.config import Settings
from app.infra.embed_client import (
    EMBEDDING_DIMENSIONS,
    EMBEDDING_MODEL,
    EMBEDDING_MODEL_REVISION,
    MAX_BATCH,
    MAX_TEXT,
    EmbeddingResponse,
)

MODEL_FILES = {
    "config.json": "9088751d39abbf86ec3d19ffca92ad62ad19075f7e59712e6c71217fa125d1d3",
    "model_optimized.onnx": "1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38",
    "ort_config.json": "97e78d1d21c2eb719e865b018f17915df6a12ed987446eb7f3f3a783a5afb1e1",
    "special_tokens_map.json": "b6d346be366a7d1d48332dbc9fdf3bf8960b5d879522b7799ddba59e76237ee3",
    "tokenizer_config.json": "e6f3b96db926a37d4039995fbf5ad17de158dfb8f6343d607e4dbaad18d75f5a",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    "vocab.txt": "45bbac6b341c319adc98a532532882e91a9cefc0329aa57bac9ae761c27b291c",
}


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    texts: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT)]
    ] = Field(min_length=1, max_length=MAX_BATCH)


def verify_model(directory: Path) -> None:
    for name, expected in MODEL_FILES.items():
        with (directory / name).open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"离线向量模型文件校验失败：{name}")


def create_embedding_service(settings: Settings) -> FastAPI:
    directory = settings.worker_embedding_model_dir
    token = settings.worker_embedding_token.get_secret_value().encode("utf-8")
    if directory is None or len(token) < 32:
        raise ValueError("启用离线向量需配置模型目录和至少 32 字节的内网密钥")
    verify_model(directory)
    # 仅此入口导入 ONNX Runtime，文件不齐时在导入之前终止启动。
    from fastembed import TextEmbedding

    model = TextEmbedding(
        model_name=EMBEDDING_MODEL,
        providers=["CPUExecutionProvider"],
        threads=1,
        cache_dir=str(directory),
        specific_model_path=str(directory),
        local_files_only=True,
    )
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    slot = Lock()

    def embed(texts: list[str]) -> EmbeddingResponse:
        return EmbeddingResponse(
            model=EMBEDDING_MODEL,
            dimensions=EMBEDDING_DIMENSIONS,
            vectors=[vector.tolist() for vector in model.embed(texts, parallel=None)],
        )

    @app.post("/internal/embed")
    async def embedding(request: Request) -> EmbeddingResponse:
        provided = request.headers.getlist("X-Internal-Token")
        if len(provided) != 1 or not compare_digest(provided[0].encode("utf-8"), token):
            raise HTTPException(401, "内网向量服务凭据无效")
        body = bytearray()
        try:
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 400_000:
                    raise HTTPException(413, "向量请求过大")
            form = EmbedRequest.model_validate_json(body)
        except (ValidationError, ClientDisconnect):
            raise HTTPException(400, "向量请求格式无效") from None
        async with slot:
            return await run_in_threadpool(embed, form.texts)

    return app


@contextmanager
def serve_embeddings(settings: Settings) -> Iterator[None]:
    server = uvicorn.Server(
        uvicorn.Config(
            create_embedding_service(settings),
            host="0.0.0.0",
            port=settings.worker_embedding_port,
            proxy_headers=False,
            access_log=False,
            log_config=None,
            limit_concurrency=20,
            timeout_graceful_shutdown=6,
        )
    )
    thread = Thread(target=server.run, name="worker-embedding-http", daemon=True)
    thread.start()
    try:
        deadline = monotonic() + 10
        while not server.started:
            if not thread.is_alive() or monotonic() >= deadline:
                raise RuntimeError("内网向量服务启动失败")
            sleep(0.05)
        yield
    finally:
        server.should_exit = True
        thread.join(8)


def prepare_model(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    origin = f"https://huggingface.co/Qdrant/bge-small-zh-v1.5/resolve/{EMBEDDING_MODEL_REVISION}"
    with TemporaryDirectory(dir=directory) as staging:
        staged = Path(staging)
        for name in MODEL_FILES:
            with (
                urlopen(f"{origin}/{name}", timeout=40) as response,
                (staged / name).open("wb") as target,
            ):
                copyfileobj(response, target)
        verify_model(staged)
        for name in MODEL_FILES:
            (staged / name).replace(directory / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--prepare", type=Path)
    operation.add_argument("--verify", type=Path)
    arguments = parser.parse_args()
    if arguments.prepare:
        prepare_model(arguments.prepare)
    else:
        verify_model(arguments.verify)
