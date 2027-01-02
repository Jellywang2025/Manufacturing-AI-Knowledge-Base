FROM node:24-bookworm-slim AS frontend
WORKDIR /build
# 与 frontend/package.json 的 packageManager 一致。
RUN npm install --global pnpm@10.30.2
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

# PostgreSQL 客户端与 Python 运行镜像统一使用 Debian Bookworm。
FROM postgres:16-bookworm AS pg-client
RUN set -eu; \
    mkdir -p /pg-client/bin /pg-client/lib; \
    cp /usr/lib/postgresql/16/bin/pg_dump /usr/lib/postgresql/16/bin/pg_restore /pg-client/bin/; \
    ldd /pg-client/bin/pg_dump /pg-client/bin/pg_restore \
      | awk '$2 == "=>" && $3 ~ /^\// && $1 !~ /^(libc|libm|libpthread|libdl|librt)\.so/ {print $1, $3}' \
      | sort -u | while read -r name path; do cp -L "$path" "/pg-client/lib/$name"; done

FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /usr/local/bin/uv
ENV PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never \
    PATH="/srv/backend/.venv/bin:$PATH" FRONTEND_DIST_DIR=/srv/frontend/dist
WORKDIR /srv/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
# PDFium 中文预览及 WeasyPrint 导出使用同一中文字体。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        fonts-wqy-microhei=0.2.0-beta-3.1 libpangoft2-1.0-0 libharfbuzz-subset0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=pg-client /pg-client /opt/pg-client
RUN LD_LIBRARY_PATH=/opt/pg-client/lib /opt/pg-client/bin/pg_dump --version \
    && LD_LIBRARY_PATH=/opt/pg-client/lib /opt/pg-client/bin/pg_restore --version
# Worker 的隔离子进程和只读运行用户共享构建时生成的 Python 字节码。
RUN --network=none uv sync --locked --offline --no-dev --no-install-project --compile-bytecode
COPY backend/app/ ./app/
COPY backend/ontology_core/ ./ontology_core/
COPY backend/otc_domain_pack/ ./otc_domain_pack/
COPY backend/margin_domain_pack/ ./margin_domain_pack/
COPY backend/evals/im_hitl/facts.json backend/evals/im_hitl/expert.json ./evals/im_hitl/
COPY backend/alembic.ini ./
COPY backend/alembic/ ./alembic/
RUN --network=none python -m compileall -q -j 2 app ontology_core otc_domain_pack margin_domain_pack alembic
COPY --from=frontend /build/dist /srv/frontend/dist
RUN useradd --uid 10001 --create-home app \
    && install -d -o app -g app /data /data/duckdb /data/objects /backups \
    && install -o app -g app -m 0600 /dev/null /backups/.keep
USER app
RUN --network=none --mount=type=bind,source=deploy/tests,target=/checks,readonly \
    PYTHONPATH=/srv/backend python -B /checks/check_pdf_cjk.py
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
