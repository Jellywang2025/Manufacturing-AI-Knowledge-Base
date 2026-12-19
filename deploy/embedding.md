# 离线中文向量部署

在联网准备机安装 `backend/uv.lock` 锁定的环境，然后预置并校验固定版本的公开权重。

```sh
cd backend
uv run --locked python -m app.infra.embed_service --prepare /path/to/bge-small-zh-v1.5
uv run --locked python -m app.infra.embed_service --verify /path/to/bge-small-zh-v1.5
```

复制完整模型目录到离线宿主机，确保容器 UID 10001 可读。将目录绝对路径填入 `EMBEDDING_MODEL_HOST_DIR`，通过部署环境设置不少于 32 字节的随机 `WORKER_EMBEDDING_TOKEN`。

```sh
docker compose --env-file deploy/.env -f deploy/docker-compose.yml -f deploy/docker-compose.embedding.yml up -d
```

需要离线 OCR 时，在向量配置前叠加 `deploy/docker-compose.ocr.yml`，并准备含本版本后端代码的离线 Worker 镜像。FastEmbed 在 Worker 主进程从只读目录加载。应用和索引子进程通过容器网络的 `http://worker:8001/internal/embed` 调用，端口不发布到宿主机。

`LLM_MOCK_MODE=true` 可离线演示授权检索和带原文锚点的回复。使用实际生成模型时沿用工作空间的模型配置。8 GiB 轻量档叠加 `docker-compose.light.yml`，使用外置 Embedding 模型。

用 Nginx 等代理时，将直接连到 app 的代理网段填入 `TRUSTED_PROXY_CIDRS`，格式为 JSON 字符串数组。应用按 TCP 对端和完整转发链分桶。手动启动 Uvicorn 时请传入 `--no-proxy-headers`，避免框架再次解析转发头。
