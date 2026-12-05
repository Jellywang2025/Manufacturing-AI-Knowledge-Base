import asyncio
import logging
import os
from dataclasses import dataclass, field
from importlib import import_module
from json import dumps
from typing import Any
from uuid import UUID

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from mcp import types
from mcp.server import Server
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.sse import SseServerTransport
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.policy import PermissionContext, bearer, get_permission_context
from app.core.security import TOKEN_PREFIX, hash_mcp_token
from app.infra.db import db_session
from app.infra.model_gateway import ModelUnavailable
from app.modules.mcp_server import enterprise_tools as tools
from app.modules.mcp_server.readiness_service import (
    Gate,
    evaluated_source,
    gate_warnings,
    require_published,
    visible_warnings,
)
from app.modules.mcp_server.schemas import AnalysisInput, SearchInput, Warning
from app.modules.system.models import AuditLog, McpToken, as_utc, utc_now

SSE_PREFIX = "/mcp/enterprise"
MESSAGE_PATH = "/messages"
REFUSED_TOOLS = {"fde_checklist_update", "supplement_settlement"}
UNAUTHORIZED = "企业受限令牌无效、已过期或已吊销"
FORBIDDEN = "当前权限或发布状态不允许此操作"
logger = logging.getLogger(__name__)
type Protocol = Server[dict[str, Any], Request]


def sdk_private_logging() -> None:
    # SDK 的调试消息及解析异常可能含客户请求或业务返回。应用审计只记录稳定动作码。
    for name in (
        "mcp.server.sse",
        "mcp.server.stdio",
        "mcp.server.lowlevel.server",
        "mcp.shared.session",
    ):
        logging.getLogger(name).disabled = True


def credential_hash(credentials: HTTPAuthorizationCredentials | None) -> str | None:
    if credentials is None:
        return None
    value = credentials.credentials
    if not value.startswith(TOKEN_PREFIX) or len(value) > 4096:
        return None
    return hash_mcp_token(value)


@dataclass(frozen=True)
class ApprovedScope:
    context: PermissionContext
    gate: Gate
    warnings: list[Warning]


@dataclass(frozen=True)
class EnterpriseRequest:
    request: Request
    credentials: HTTPAuthorizationCredentials | None = field(repr=False)

    def context(self, db: Session, permission: str | None = None) -> PermissionContext:
        if credential_hash(self.credentials) is None:
            raise HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
        context = get_permission_context(self.request, db, self.credentials)
        if context.credential_type != "mcp" or context.is_fde_admin:
            raise HTTPException(403, FORBIDDEN)
        if permission is not None and not context.allows(permission):
            raise HTTPException(403, FORBIDDEN)
        return context

    def audit(self, db: Session, operation: str, allowed: bool) -> bool:
        digest = credential_hash(self.credentials)
        token = None
        if digest is not None:
            query = select(McpToken).where(McpToken.token_hash == digest)
            token = db.scalar(query.with_for_update(read=True) if allowed else query)
        allowed = bool(
            allowed and token and token.revoked_at is None and as_utc(token.expires_at) > utc_now()
        )
        db.add(
            AuditLog(
                workspace_id=token.workspace_id if token else None,
                user_id=token.bound_user_id if token else None,
                mcp_token_id=token.id if token else None,
                action=f"mcp.{operation}.{'allowed' if allowed else 'denied'}",
            )
        )
        db.commit()
        return allowed

    async def record(self, operation: str, allowed: bool) -> bool:
        async with db_session(self.request) as db:
            return await run_in_threadpool(self.audit, db, operation, allowed)

    def published(self, db: Session) -> PermissionContext:
        context = self.context(db)
        with evaluated_source(self.request, db, context) as (gate, _, _):
            require_published(gate)
        return context

    def operate(self, db: Session, name: str, operation: str) -> dict[str, Any] | None:
        context = self.context(db, tools.TOOL_ACCESS[name][0])
        with evaluated_source(self.request, db, context) as (gate, facts, today):
            require_published(gate)
            assert facts is not None
            result, orders = tools.operating_data(db, context, facts, today, name)
            return self.release_result(db, operation, result, visible_warnings(gate, orders))

    def snapshot(self, db: Session, permission: str) -> ApprovedScope:
        context = self.context(db, permission)
        with evaluated_source(self.request, db, context) as (gate, facts, today):
            require_published(gate)
            return ApprovedScope(context, gate, gate_warnings(db, context, gate, facts, today))

    def confirm_scope(self, db: Session, permission: str, expected: ApprovedScope) -> None:
        if self.snapshot(db, permission) != expected:
            raise HTTPException(409, "服务授权或就绪状态已变化，请重新调用")

    def release_result(
        self,
        db: Session,
        operation: str,
        result: dict[str, Any],
        warnings: list[Warning],
    ) -> dict[str, Any] | None:
        payload = tools.response_with_warnings(result, warnings)
        if self.audit(db, operation, True):
            return payload
        return None

    def analyze(
        self, db: Session, context: PermissionContext, form: AnalysisInput
    ) -> dict[str, Any]:
        # 场景实现由分析模块提供，企业消费只序列化同一个分析结果。
        service = import_module("app.modules.analytics.playbook_service")
        runtime = self.request.app.state
        result = service.analyze_otc(
            context,
            form.scene,
            form.business_date,
            db=db,
            manager=runtime.duckdb_manager,
            storage=runtime.storage_provider,
            gateway=runtime.model_gateway,
            cipher=runtime.credential_cipher,
        )
        return result.model_dump(mode="json")

    async def call(
        self, tool: str, arguments: dict[str, Any], operation: str
    ) -> dict[str, Any] | None:
        analysis_result = None
        async with db_session(self.request) as db:
            if tool not in tools.TOOL_ACCESS:
                await run_in_threadpool(self.context, db)
                raise HTTPException(403, FORBIDDEN)
            permission, schema = tools.TOOL_ACCESS[tool]
            form = schema.model_validate(arguments)
            if type(form) is tools.ToolInput:
                return await run_in_threadpool(self.operate, db, tool, operation)
            scope = await run_in_threadpool(self.snapshot, db, permission)
            if isinstance(form, AnalysisInput):
                if form.scene == "receivables" and not scope.context.allows(
                    tools.RECEIVABLE_METRICS
                ):
                    raise HTTPException(403, FORBIDDEN)
                analysis_result = await run_in_threadpool(self.analyze, db, scope.context, form)

        if isinstance(form, SearchInput):
            service = tools.DocumentSearch(
                self.request, form, lambda db: self.context(db, permission)
            )
            ranked = await service.run()
            async with db_session(self.request) as db:
                await run_in_threadpool(self.confirm_scope, db, permission, scope)
                result = await run_in_threadpool(service.confirm, db, scope.context, ranked)
                return await run_in_threadpool(
                    self.release_result, db, operation, result, scope.warnings
                )

        assert analysis_result is not None
        async with db_session(self.request) as db:
            await run_in_threadpool(self.confirm_scope, db, permission, scope)
            await run_in_threadpool(
                tools.recheck_analysis_evidence, db, scope.context, analysis_result
            )
            return await run_in_threadpool(
                self.release_result, db, operation, analysis_result, scope.warnings
            )


def failure(message: str) -> types.ServerResult:
    return types.ServerResult(
        types.CallToolResult(
            content=[types.TextContent(type="text", text=message)],
            isError=True,
        )
    )


async def protocol_access(action: EnterpriseRequest, operation: str) -> PermissionContext:
    try:
        async with db_session(action.request) as db:
            context = await run_in_threadpool(action.published, db)
    except HTTPException as error:
        await action.record(operation, False)
        raise McpError(types.ErrorData(code=-32001, message=FORBIDDEN)) from error
    if not await action.record(operation, True):
        raise McpError(types.ErrorData(code=-32001, message=FORBIDDEN))
    return context


def make_server(local_request: EnterpriseRequest | None = None) -> Protocol:
    server = Server[dict[str, Any], Request]("制造业 AI 知识中心 · 企业消费")

    async def incoming() -> EnterpriseRequest:
        if local_request is not None:
            return local_request
        request = server.request_context.request
        assert request is not None
        return EnterpriseRequest(request, await bearer(request))

    async def list_tools(_request: types.ListToolsRequest) -> types.ServerResult:
        context = await protocol_access(await incoming(), "list_tools")
        return types.ServerResult(types.ListToolsResult(tools=tools.list_tools(context)))

    async def ping(_request: types.PingRequest) -> types.ServerResult:
        await protocol_access(await incoming(), "ping")
        return types.ServerResult(types.EmptyResult())

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        action = await incoming()
        name = request.params.name
        known = name if name in tools.TOOL_ACCESS or name in REFUSED_TOOLS else "unknown"
        operation = f"call.{known}"
        try:
            result = await action.call(name, request.params.arguments or {}, operation)
        except HTTPException as error:
            await action.record(operation, False)
            if error.status_code in {401, 403, 404}:
                return failure(FORBIDDEN)
            return failure("业务依据或配置已变化，请稍后重试")
        except ValidationError:
            await action.record(operation, False)
            return failure("调用参数格式不正确")
        except ModelUnavailable:
            await action.record(operation, False)
            return failure("模型暂不可用，请稍后重试")
        except Exception as error:  # noqa: BLE001 - 协议返回和日志均不得暴露业务载荷
            logger.warning("企业 MCP 调用失败 kind=%s", type(error).__name__)
            await action.record(operation, False)
            return failure("暂时无法完成调用，请稍后重试")
        if result is None:
            return failure(FORBIDDEN)
        return types.ServerResult(
            types.CallToolResult(
                content=[types.TextContent(type="text", text=dumps(result, ensure_ascii=False))],
                structuredContent=result,
            )
        )

    # 直接注册 SDK 请求处理器，避免工具名缓存跨身份，并在参数校验前保留拒绝审计。
    server.request_handlers[types.ListToolsRequest] = list_tools
    server.request_handlers[types.CallToolRequest] = call_tool
    server.request_handlers[types.PingRequest] = ping
    return server


async def run_protocol(
    server: Protocol,
    reader: MemoryObjectReceiveStream[SessionMessage | Exception],
    writer: MemoryObjectSendStream[SessionMessage],
    local_request: EnterpriseRequest | None = None,
) -> None:
    send, receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)

    async def verify_handshake() -> None:
        # SDK 自行处理 initialize，所以要在消息进入 SDK 的会话状态机前复核凭据。
        async with reader, send:
            async for envelope in reader:
                message = envelope.message.root if isinstance(envelope, SessionMessage) else None
                if isinstance(message, types.JSONRPCRequest) and message.method == "initialize":
                    action = local_request
                    if action is None:
                        assert isinstance(envelope, SessionMessage)
                        assert isinstance(envelope.metadata, ServerMessageMetadata)
                        request = envelope.metadata.request_context
                        assert isinstance(request, Request)
                        action = EnterpriseRequest(request, await bearer(request))
                    try:
                        await protocol_access(action, "initialize")
                    except McpError as error:
                        denied = types.JSONRPCError(jsonrpc="2.0", id=message.id, error=error.error)
                        await writer.send(SessionMessage(types.JSONRPCMessage(denied)))
                        continue
                await send.send(envelope)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(verify_handshake)
        await server.run(receive, writer, server.create_initialization_options())
        tasks.cancel_scope.cancel()


class ProtocolResponse(Response):
    def __init__(self, handler: ASGIApp, digest: str) -> None:
        super().__init__()
        self.handler = handler
        self.digest = digest

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # SDK 把 SSE 会话绑定到精确的凭据身份。用于绑定的摘要不进入协议和应用审计。
        scope["user"] = AuthenticatedUser(AccessToken(token="", client_id=self.digest, scopes=[]))
        await self.handler(scope, receive, send)


def enterprise_router() -> APIRouter:
    sdk_private_logging()
    router = APIRouter(prefix=SSE_PREFIX, include_in_schema=False)
    transport = SseServerTransport(SSE_PREFIX + MESSAGE_PATH)
    server = make_server()

    async def connect(scope: Scope, receive: Receive, send: Send) -> None:
        async with transport.connect_sse(scope, receive, send) as (reader, writer):
            await run_protocol(server, reader, writer)

    @router.get("/sse")
    async def get_sse(request: Request) -> Response:
        credentials = await bearer(request)
        action = EnterpriseRequest(request, credentials)
        try:
            enforce_origin(request)
            async with db_session(request) as db:
                await run_in_threadpool(action.published, db)
        except HTTPException:
            await action.record("connect", False)
            raise
        if not await action.record("connect", True):
            raise HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
        digest = credential_hash(credentials)
        assert digest is not None
        return ProtocolResponse(connect, digest)

    @router.post(MESSAGE_PATH)
    async def post_message(request: Request) -> Response:
        credentials = await bearer(request)
        action = EnterpriseRequest(request, credentials)
        digest = credential_hash(credentials)
        if digest is None:
            await action.record("message", False)
            raise HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
        try:
            enforce_origin(request)
            UUID(hex=request.query_params.get("session_id", ""))
        except HTTPException:
            await action.record("message", False)
            raise
        except ValueError:
            await action.record("message", False)
            raise HTTPException(400, "会话标识无效") from None

        async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
            async def audit_rejection(message: Message) -> None:
                if message["type"] == "http.response.start" and message["status"] >= 400:
                    await action.record("message", False)
                await send(message)

            await transport.handle_post_message(scope, receive, audit_rejection)

        return ProtocolResponse(dispatch, digest)

    return router


def enforce_origin(request: Request) -> None:
    origins = request.headers.getlist("Origin")
    if origins and origins != [f"{request.url.scheme}://{request.url.netloc}"]:
        raise HTTPException(403, FORBIDDEN)


async def run_stdio() -> None:
    from app.main import create_app

    sdk_private_logging()
    app = create_app()
    token = os.environ.get("MAKB_MCP_TOKEN")
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})
    credentials = (
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token) if token else None
    )
    action = EnterpriseRequest(request, credentials)
    try:
        async with db_session(request) as db:
            await run_in_threadpool(action.published, db)
    except HTTPException:
        await action.record("connect", False)
        return
    if not await action.record("connect", True):
        return
    server = make_server(action)
    async with stdio_server() as (reader, writer):
        await run_protocol(server, reader, writer, action)


if __name__ == "__main__":
    asyncio.run(run_stdio())
