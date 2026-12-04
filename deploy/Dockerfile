FROM node:24-bookworm-slim AS frontend
WORKDIR /build
# 与 frontend/package.json 的 packageManager 一致。
RUN npm install --global pnpm@10.30.2
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never \
    PATH="/srv/backend/.venv/bin:$PATH" FRONTEND_DIST_DIR=/srv/frontend/dist
WORKDIR /srv/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
# PDFium 的 Linux 中文替代字体，供预览和电子文字原框共用。
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-wqy-microhei=0.2.0-beta-3.1 \
    && rm -rf /var/lib/apt/lists/*
COPY backend/app/ ./app/
COPY backend/alembic.ini ./
COPY backend/alembic/ ./alembic/
COPY --from=frontend /build/dist /srv/frontend/dist
RUN useradd --uid 10001 --create-home app \
    && install -d -o app -g app /data /data/duckdb /data/objects
USER app
RUN --network=none --mount=type=bind,source=deploy/tests,target=/checks,readonly \
    PYTHONPATH=/srv/backend python -B /checks/check_pdf_cjk.py
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
