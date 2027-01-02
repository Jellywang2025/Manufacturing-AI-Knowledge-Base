from asyncio import Event, Lock, create_task, gather, get_running_loop, wait_for
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from logging import getLogger

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp

from app.core.audit_actions import AuditActionRegistry
from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.security import LoginGuard, SecurityHeaders, SessionTokens
from app.infra.db import make_engine, make_session_factory, migrate
from app.infra.frontend_assets import FrontendAssets
from app.infra.minio_client import create_storage_provider
from app.infra.model_gateway import ModelGateway
from app.infra.worker_queue import Queue
from app.modules.analytics.quick_search import router as quick_search_router
from app.modules.analytics.router_overview import router as overview_router
from app.modules.analytics.router_playbook import PERMISSIONS as PLAYBOOK_PERMISSIONS
from app.modules.analytics.router_playbook import router as playbook_router
from app.modules.analytics.schemas import PERMISSIONS as ANALYTICS_PERMISSIONS
from app.modules.exploration import assembly as exploration
from app.modules.exploration.monitor import revoke_session
from app.modules.external_actions import assembly as external_actions
from app.modules.fde_checklist.router import router as checklist_router
from app.modules.fde_checklist.service import clone_otc_template
from app.modules.harness import assembly as harness
from app.modules.history.router import router as history_router
from app.modules.im import assembly as im
from app.modules.ingestion.router_load import PERMISSIONS as INGESTION_PERMISSIONS
from app.modules.ingestion.router_load import router as ingestion_router
from app.modules.ingestion.router_quality import PERMISSIONS as QUALITY_PERMISSIONS
from app.modules.ingestion.router_quality import router as quality_router
from app.modules.knowledge.contract_router import router as contract_router
from app.modules.knowledge.permissions import PERMISSIONS as KNOWLEDGE_PERMISSIONS
from app.modules.knowledge.qa_index import InlineIndexChanges
from app.modules.knowledge.qa_router import router as knowledge_qa_router
from app.modules.knowledge.recognition import OfflineOcr
from app.modules.knowledge.recognition_queue import (
    execute_index,
    execute_recognition,
    schedule_recognized_index,
)
from app.modules.knowledge.review_router import router as review_router
from app.modules.knowledge.router import router as knowledge_router
from app.modules.margin import assembly as margin
from app.modules.mcp_server.fde_tools import CATALOG as GOVERNANCE_MCP_TOOLS
from app.modules.mcp_server.router import router as mcp_router
from app.modules.mcp_server.router_fde import fde_protocol_router
from app.modules.mcp_server.router_fde import router as fde_mcp_router
from app.modules.mcp_server.schemas import PERMISSIONS as MCP_PERMISSIONS
from app.modules.mcp_server.schemas import TOOL_AUDIT_ACTIONS
from app.modules.mcp_server.transport import enterprise_router
from app.modules.ontology.assembly import ONTOLOGY_PERMISSIONS, ONTOLOGY_ROUTERS
from app.modules.otc.assembly import OTC_PERMISSIONS, OTC_ROUTERS
from app.modules.rule_assets import assembly as rule_assets
from app.modules.sandbox.router import router as sandbox_router
from app.modules.system.router import router as system_router
from app.modules.system.service import WorkspaceCreatedHook, initialize_system
from app.modules.transfer_pack import assembly as transfer_pack
from app.spec07_events import install_source_events


class SecureApplication(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        settings: Settings = self.state.settings
        # 放在框架错误处理外侧，覆盖预检、鉴权失败、404、422 和未捕获异常。
        cors = CORSMiddleware(
            super().build_middleware_stack(),
            allow_origins=settings.cors_allowed_origins,
            allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-Workspace-Id"],
            expose_headers=["X-Request-ID", "Retry-After", "Content-Disposition", "X-Total-Count"],
        )
        return SecurityHeaders(cors, settings)


def create_app(
    settings: Settings | None = None,
    *,
    module_routers: Sequence[APIRouter] = (),
    workspace_created_hooks: Sequence[WorkspaceCreatedHook] = (),
    module_permissions: Mapping[str, str] | None = None,
) -> FastAPI:
    settings = settings or Settings()  # pyright: ignore[reportCallIssue]
    cipher = CredentialCipher(settings.app_secret_encryption_key.get_secret_value())
    tokens = SessionTokens(settings)
    storage = create_storage_provider(settings)
    engine = make_engine(settings)
    factory = make_session_factory(engine)
    gateway = ModelGateway(settings, factory)
    permission_catalog = (
        dict(module_permissions or {})
        | INGESTION_PERMISSIONS
        | QUALITY_PERMISSIONS
        | KNOWLEDGE_PERMISSIONS
        | ONTOLOGY_PERMISSIONS
        | OTC_PERMISSIONS
        | rule_assets.PERMISSIONS
        | harness.PERMISSIONS
        | im.PERMISSIONS
        | external_actions.PERMISSIONS
        | margin.PERMISSIONS
        | transfer_pack.PERMISSIONS
        | exploration.PERMISSIONS
        | ANALYTICS_PERMISSIONS
        | PLAYBOOK_PERMISSIONS
        | MCP_PERMISSIONS
    )

    def prepare_database() -> None:
        migrate(engine)
        with factory() as db:
            initialize_system(db, settings, permission_catalog)

    @asynccontextmanager
    async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
        shutdown = Event()
        recognition_pending = Event()
        index_pending = Event()

        def local_job(kind: str) -> bool:
            queue = Queue(factory, lease_seconds=25_000)
            claim = queue.claim(kinds=(kind,))
            if claim is None:
                return False
            if claim.kind == "recognize":
                execute_recognition(_application, queue, claim)
                if schedule_recognized_index(_application, queue, claim):
                    _application.state.notify_inline_index()
            else:
                try:
                    execute_index(_application, queue, claim)
                finally:
                    _application.state.inline_index_changes.publish()
            return True

        async def process_local_sqlite(kind: str, wake: Event) -> None:
            while not shutdown.is_set():
                wake.clear()
                try:
                    if await run_in_threadpool(local_job, kind):
                        continue
                except Exception as error:  # noqa: BLE001 - 后台任务失败不应结束资料库服务
                    getLogger(__name__).warning("识别队列暂时不可用 kind=%s", type(error).__name__)
                try:
                    await wait_for(wake.wait(), timeout=0.4)
                except TimeoutError:
                    continue

        try:
            await run_in_threadpool(prepare_database)
            workers = ()
            if engine.dialect.name == "sqlite" and settings.sqlite_inline_worker:
                loop = get_running_loop()
                _application.state.inline_index_changes = InlineIndexChanges()
                _application.state.notify_inline_index = lambda: loop.call_soon_threadsafe(
                    index_pending.set
                )
                workers = (
                    create_task(process_local_sqlite("recognize", recognition_pending)),
                    create_task(process_local_sqlite("index_recognition", index_pending)),
                )
            try:
                yield
            finally:
                if workers:
                    shutdown.set()
                    recognition_pending.set()
                    index_pending.set()
                    await gather(*workers)
        finally:
            await run_in_threadpool(gateway.close_observations)
            await run_in_threadpool(engine.dispose)

    app = SecureApplication(title="制造业 AI 知识中心", lifespan=lifespan, debug=False)
    app.state.settings = settings
    app.state.session_factory = factory
    app.state.database_engine = engine
    app.state.worker_uses_postgres = engine.dialect.name == "postgresql"
    app.state.sqlite_session_lock = Lock() if engine.dialect.name == "sqlite" else None
    app.state.notify_inline_index = None
    app.state.inline_index_changes = None
    app.state.credential_cipher = cipher
    app.state.session_tokens = tokens
    app.state.login_guard = LoginGuard(settings)
    app.state.model_gateway = gateway
    app.state.vision_observation_enabled = True
    app.state.storage_provider = storage
    app.state.ocr_provider = OfflineOcr(settings.ocr_python, settings.ocr_models_dir)
    app.state.workspace_created_hooks = (clone_otc_template, *workspace_created_hooks)
    app.state.revoke_session_delegations = revoke_session
    app.state.audit_actions = AuditActionRegistry(
        module_actions=(
            rule_assets.AUDIT_ACTIONS | harness.AUDIT_ACTIONS | im.AUDIT_ACTIONS
            | external_actions.AUDIT_ACTIONS | margin.AUDIT_ACTIONS | transfer_pack.AUDIT_ACTIONS
            | exploration.AUDIT_ACTIONS
        ),
        enterprise_mcp_calls=TOOL_AUDIT_ACTIONS,
        governance_tools={
            name: description for name, (_, description) in GOVERNANCE_MCP_TOOLS.items()
        },
    )
    rule_assets.install(app)
    harness.install(app)
    im.install(app)
    external_actions.install(app)
    margin.install(app)
    transfer_pack.install(app)
    exploration.install(app)
    install_source_events(factory)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
        # Pydantic 的原始错误含输入值，统一返回无正文回显的错误。
        return JSONResponse({"detail": "提交的信息格式不正确，请检查后重试"}, status_code=422)

    @app.exception_handler(IntegrityError)
    async def conflicting_record(_request: Request, _error: IntegrityError) -> JSONResponse:
        return JSONResponse({"detail": "编码或账号已存在，或记录已发生变化"}, status_code=409)

    @app.get("/api/v1/health", tags=["健康检查"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(system_router, prefix="/api/v1")
    app.include_router(history_router, prefix="/api/v1")
    app.include_router(sandbox_router, prefix="/api/v1")
    app.include_router(quick_search_router, prefix="/api/v1")
    app.include_router(checklist_router, prefix="/api/v1")
    app.include_router(ingestion_router, prefix="/api/v1")
    app.include_router(quality_router, prefix="/api/v1")
    app.include_router(knowledge_router, prefix="/api/v1")
    app.include_router(knowledge_qa_router, prefix="/api/v1")
    app.include_router(contract_router, prefix="/api/v1")
    app.include_router(review_router, prefix="/api/v1")
    for router in (
        *ONTOLOGY_ROUTERS, *OTC_ROUTERS, *rule_assets.ROUTERS,
        *harness.ROUTERS, *im.ROUTERS,
        *external_actions.ROUTERS, *margin.ROUTERS, *transfer_pack.ROUTERS, *exploration.ROUTERS,
    ):
        app.include_router(router, prefix="/api/v1")
    app.include_router(overview_router, prefix="/api/v1")
    app.include_router(playbook_router, prefix="/api/v1")
    for router in module_routers:
        app.include_router(router, prefix="/api/v1")
    app.include_router(mcp_router, prefix="/api/v1")
    app.include_router(fde_mcp_router, prefix="/api/v1")
    app.include_router(enterprise_router())
    app.include_router(fde_protocol_router())

    dist = settings.frontend_dist_dir.resolve()
    if (dist / "index.html").is_file():
        assets = dist / "assets"
        if assets.is_dir():
            app.mount("/assets", FrontendAssets(directory=assets), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def frontend(path: str) -> FileResponse:
            if path == "api" or path.startswith("api/"):
                raise HTTPException(404, "接口不存在")
            return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})

    return app
