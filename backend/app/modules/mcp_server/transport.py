import argparse
import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from importlib import import_module
from json import dumps
from threading import Event
from typing import Any, Literal, Protocol, cast
from uuid import UUID

import anyio
from anyio.abc import ObjectSendStream, TaskGroup
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from mcp import types
from mcp.server import Server
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.session import ServerSession
from mcp.server.sse import SseServerTransport
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.exceptions import McpError
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from mcp.shared.session import RequestResponder
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.policy import PermissionContext, bearer, get_permission_context
from app.core.security import TOKEN_PREFIX, hash_mcp_token
from app.infra.db import db_session
from app.infra.model_gateway import ModelConfig, ModelUnavailable
from app.modules.analytics.overview_service import effective_ruling
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.qa_material import lock_readers
from app.modules.mcp_server import enterprise_tools as tools
from app.modules.mcp_server.readiness_service import (
    UNPUBLISHED,
    Gate,
    evaluated_source,
    gate_warnings,
    lock_publication_workspace,
    require_published,
    visible_warnings,
)
from app.modules.mcp_server.schemas import REFUSED_TOOLS, AnalysisInput, SearchInput, Warning
from app.modules.system.models import AuditLog, McpToken, as_utc, utc_now
from app.modules.system.service import effective_model

SSE_PREFIX = "/mcp/enterprise"
MESSAGE_PATH = "/messages"
UNAUTHORIZED = "企业受限令牌无效、已过期或已吊销"
FORBIDDEN = "当前权限或发布状态不允许此操作"
logger = logging.getLogger(__name__)
type ToolInterruption = Literal["cancelled", "aborted"]
type ToolResult = Callable[[Session], dict[str, Any]]


def tool_operation(name: object) -> str:
    known = isinstance(name, str) and (name in tools.TOOL_ACCESS or name in REFUSED_TOOLS)
    return f"call.{name if known else 'unknown'}"


def message_operation(message: object) -> str:
    if isinstance(message, types.JSONRPCRequest):
        if message.method == "tools/call":
            return tool_operation((message.params or {}).get("name"))
        return {"initialize": "initialize", "ping": "ping", "tools/list": "list_tools"}.get(
            message.method, "message"
        )
    return "message"


async def rejected_operation(
    scope: Scope,
    receive: Receive,
    identify: Callable[[object], str] = message_operation,
) -> str:
    operation = "message"

    async def inspect_body(scope: Scope, receive: Receive, _send: Send) -> None:
        nonlocal operation
        try:
            envelope = types.JSONRPCMessage.model_validate_json(
                await Request(scope, receive).body()
            ).root
        except (ClientDisconnect, ValidationError):
            return
        operation = identify(envelope)

    async def ignore_size_rejection(_message: Message) -> None:
        pass

    # 仅尝试识别已到达的有界消息。凭据拒绝和断流不能等候请求体传输。
    with anyio.move_on_after(0.25):
        await RequestBodyLimitMiddleware(inspect_body, DEFAULT_MAX_REQUEST_BODY_SIZE)(
            scope, receive, ignore_size_rejection
        )
    return operation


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


@dataclass
class ToolCallAudit:
    operation: str
    entry_id: int | None = None
    denied: bool = False
    handed_off: bool = False
    cancelled: Event = field(default_factory=Event)
    prepare_result: ToolResult | None = field(default=None, repr=False)

    def require_running(self) -> None:
        if self.cancelled.is_set():
            raise HTTPException(409, "企业工具调用已取消")


@dataclass(frozen=True)
class EnterpriseRequest:
    request: Request
    credentials: HTTPAuthorizationCredentials | None = field(repr=False)

    def context(self, db: Session, permission: str | None = None) -> PermissionContext:
        if credential_hash(self.credentials) is None:
            raise HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
        try:
            context = get_permission_context(self.request, db, self.credentials)
        except HTTPException as error:
            if error.status_code == 403:
                # 工作空间选择错误时，仍优先拒绝已经失效的凭据。
                neutral = Request(
                    {"type": "http", "app": self.request.app, "headers": [], "query_string": b""}
                )
                get_permission_context(neutral, db, self.credentials)
            raise
        if context.credential_type != "mcp" or context.is_fde_admin:
            raise HTTPException(403, FORBIDDEN)
        if permission is not None and not context.allows(permission):
            raise HTTPException(403, FORBIDDEN)
        return context

    def token(self, db: Session, *, lock: bool = False) -> McpToken | None:
        digest = credential_hash(self.credentials)
        if digest is None:
            return None
        query = (
            select(McpToken)
            .where(McpToken.token_hash == digest)
            .execution_options(populate_existing=True)
        )
        return db.scalar(query.with_for_update(read=True) if lock else query)

    def require_active_token(self, db: Session) -> McpToken:
        token = self.token(db, lock=True)
        if not token or token.revoked_at is not None or as_utc(token.expires_at) <= utc_now():
            raise HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
        return token

    def require_active_tool(self, db: Session, call: ToolCallAudit) -> None:
        call.require_running()
        self.require_active_token(db)

    @staticmethod
    def audit_entry(token: McpToken | None, operation: str, result: str) -> AuditLog:
        return AuditLog(
            workspace_id=token.workspace_id if token else None,
            user_id=token.bound_user_id if token else None,
            mcp_token_id=token.id if token else None,
            action=f"mcp.{operation}.{result}",
        )

    def audit(self, db: Session, operation: str | ToolCallAudit, allowed: bool) -> bool:
        token = self.token(db, lock=allowed)
        allowed = bool(
            allowed and token and token.revoked_at is None and as_utc(token.expires_at) > utc_now()
        )
        name = operation.operation if isinstance(operation, ToolCallAudit) else operation
        entry = self.audit_entry(token, name, "allowed" if allowed else "denied")
        db.add(entry)
        db.commit()
        if isinstance(operation, ToolCallAudit):
            operation.entry_id = entry.id
            operation.denied = not allowed
        return allowed

    async def record(self, operation: str | ToolCallAudit, allowed: bool) -> bool:
        async with db_session(self.request) as db:
            return await run_in_threadpool(self.audit, db, operation, allowed)

    def update_tool_audit(
        self, db: Session, call: ToolCallAudit, outcome: ToolInterruption
    ) -> None:
        entry = db.get(AuditLog, call.entry_id) if call.entry_id is not None else None
        if entry is None:
            db.add(self.audit_entry(self.token(db), call.operation, outcome))
        else:
            # 在线程提交结果期间到达的中断沿用原调用的审计行和身份。
            entry.action = f"mcp.{call.operation}.{outcome}"
        db.commit()

    async def record_interruption(self, call: ToolCallAudit, outcome: ToolInterruption) -> None:
        call.cancelled.set()
        try:
            with anyio.CancelScope(shield=True):
                async with db_session(self.request) as db:
                    await run_in_threadpool(self.update_tool_audit, db, call, outcome)
        except Exception as error:  # noqa: BLE001 - 保留协议取消，日志不记录凭据或正文。
            logger.warning("企业 MCP 中断审计写入失败 kind=%s", type(error).__name__)

    def prepare_delivery(
        self, db: Session, call: ToolCallAudit
    ) -> tuple[dict[str, Any], datetime, AuditLog]:
        call.require_running()
        assert call.prepare_result is not None
        payload = call.prepare_result(db)
        token = self.require_active_token(db)
        entry = self.audit_entry(token, call.operation, "allowed")
        db.add(entry)
        return payload, as_utc(token.expires_at), entry

    def authorize_protocol(
        self, db: Session, operation: str, *, check_origin: bool = False
    ) -> PermissionContext:
        context = self.context(db)
        if check_origin:
            enforce_origin(self.request)
        context = self.locked_context(db, context)
        with evaluated_source(self.request, db, context, write=True) as (gate, _, _):
            require_published(gate)
            if not self.audit(db, operation, True):
                raise HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
        return context

    def operate(
        self, db: Session, *, name: str, permission: str, expected: PermissionContext
    ) -> dict[str, Any]:
        context = self.locked_context(db, expected, permission)
        with evaluated_source(self.request, db, context, write=True) as (gate, facts, today):
            require_published(gate)
            assert facts is not None
            result, orders = tools.operating_data(db, context, facts, today, name)
            return tools.response_with_warnings(
                name, result, visible_warnings(gate, context, orders)
            )

    def snapshot(self, db: Session, permission: str) -> ApprovedScope:
        context = self.context(db, permission)
        with evaluated_source(self.request, db, context) as (gate, facts, today):
            require_published(gate)
            return ApprovedScope(context, gate, gate_warnings(db, context, gate, facts, today))

    def locked_context(
        self,
        db: Session,
        expected: PermissionContext,
        permission: str | None = None,
    ) -> PermissionContext:
        # 先锁令牌和组织授权，再取得工作空间锁。审计和最终结论共用外层事务。
        self.require_active_token(db)
        workspace = expected.selected_workspace()
        lock_readers(db, workspace, {expected.user_id} if expected.user_id is not None else set())
        lock_publication_workspace(db, workspace)
        # 同源鉴权在保存点提交自己的审计，外层的权限行锁和工作空间行锁继续持有。
        with Session(bind=db.connection(), join_transaction_mode="create_savepoint") as auth:
            current = self.context(auth, permission)
        if current != expected:
            raise HTTPException(409, "服务授权或就绪状态已变化，请重新调用")
        return current

    @contextmanager
    def confirmed_source(
        self,
        db: Session,
        permission: str,
        expected: ApprovedScope,
    ) -> Iterator[AnalyticsWarehouse]:
        current = self.locked_context(db, expected.context, permission)
        with evaluated_source(self.request, db, current, write=True) as (gate, facts, today):
            require_published(gate)
            if (
                gate != expected.gate
                or gate_warnings(db, current, gate, facts, today) != expected.warnings
            ):
                raise HTTPException(409, "服务授权或就绪状态已变化，请重新调用")
            assert facts is not None
            yield facts

    def analyze(
        self, scope: ApprovedScope, permission: str, form: AnalysisInput, call: ToolCallAudit
    ) -> tuple[dict[str, Any], dict[int, str | None], ModelConfig | None]:
        # 场景实现由分析模块提供，企业消费只序列化同一个分析结果。
        service = import_module("app.modules.analytics.playbook_service")
        runtime = self.request.app.state
        with runtime.session_factory() as db:
            result = service.analyze_otc(
                scope.context,
                form.scene,
                form.business_date,
                db=db,
                storage=runtime.storage_provider,
                gateway=runtime.model_gateway,
                cipher=runtime.credential_cipher,
                authorize_model_body=partial(
                    self.authorize_analysis_body, scope, permission, form.business_date, call
                ),
                authorize_model_headers=partial(self.authorize_analysis_headers, scope, permission, call),
            )
        serialized = result.model_dump(mode="json")
        return serialized, tools.analysis_records(tools.analysis_documents(result)), result.guidance_config

    @contextmanager
    def authorize_analysis_headers(
        self, scope: ApprovedScope, permission: str, call: ToolCallAudit, config: ModelConfig,
    ) -> Iterator[None]:
        runtime = self.request.app.state
        call.require_running()
        with runtime.session_factory() as db, self.confirmed_source(db, permission, scope) as facts:
            self.require_active_tool(db, call)
            if effective_model(
                db, facts.context.selected_workspace(), runtime.credential_cipher, runtime.model_gateway
            )[0] != config:
                raise HTTPException(409, "模型配置已变化，请重新运行分析")
        yield

    @contextmanager
    def authorize_analysis_body(
        self,
        scope: ApprovedScope,
        permission: str,
        business_day: date,
        call: ToolCallAudit,
        result: Any,
        basis: tuple[object, ...],
        config: ModelConfig,
    ) -> Iterator[None]:
        runtime = self.request.app.state
        evidence = import_module("app.modules.analytics.playbook_evidence")
        documents = tools.analysis_documents(result)
        with (
            runtime.session_factory() as db,
            self.confirmed_source(db, permission, scope) as facts,
        ):
            self.recheck_analysis(
                db,
                facts,
                business_day,
                result.model_dump(mode="json"),
                tools.analysis_records(documents),
            )
            current_config, _ = effective_model(
                db,
                scope.context.selected_workspace(),
                runtime.credential_cipher,
                runtime.model_gateway,
            )
            if (
                current_config != config
                or evidence.guidance_material(db, facts.context, documents) != basis
            ):
                raise HTTPException(409, "归因依据或模型配置已变化，请重新分析")
            self.require_active_tool(db, call)
        yield

    def recheck_analysis(
        self,
        db: Session,
        facts: AnalyticsWarehouse,
        business_day: date,
        result: dict[str, Any],
        records: dict[int, str | None],
    ) -> None:
        ruling = effective_ruling(
            db, facts.context.selected_workspace(), facts.mapping.id, business_day
        )
        if (
            result["mapping_version_id"] != facts.mapping.id
            or ruling is None
            or result["ruling_version_id"] != ruling.id
        ):
            raise HTTPException(409, "分析业务日的生效口径已变化，请重新分析")
        tools.recheck_analysis_evidence(db, facts, business_day, result, records)

    def release_analysis(
        self,
        db: Session,
        *,
        permission: str,
        scope: ApprovedScope,
        business_day: date,
        analysis: tuple[dict[str, Any], dict[int, str | None], ModelConfig | None],
    ) -> dict[str, Any]:
        result, records, config = analysis
        with self.confirmed_source(db, permission, scope) as facts:
            self.recheck_analysis(db, facts, business_day, result, records)
            runtime = self.request.app.state
            if config is not None and effective_model(
                db, facts.context.selected_workspace(), runtime.credential_cipher, runtime.model_gateway
            )[0] != config:
                raise HTTPException(409, "模型配置已变化，请重新运行分析")
            return tools.response_with_warnings("analyze_otc", result, scope.warnings)

    def release_documents(
        self,
        db: Session,
        *,
        permission: str,
        scope: ApprovedScope,
        service: tools.DocumentSearch,
        ranked: tools.RankedDocuments,
    ) -> dict[str, Any]:
        with self.confirmed_source(db, permission, scope):
            result = service.confirm(db, scope.context, ranked)
            return tools.response_with_warnings("search_documents", result, scope.warnings)

    async def call(
        self, tool: str, arguments: dict[str, Any], operation: ToolCallAudit
    ) -> ToolResult:
        async with db_session(self.request) as db:
            if tool not in tools.TOOL_ACCESS:
                await run_in_threadpool(self.context, db)
                raise HTTPException(403, FORBIDDEN)
            permission, schema = tools.TOOL_ACCESS[tool]
            form = schema.model_validate(arguments)
            if type(form) is tools.ToolInput:
                expected = await run_in_threadpool(self.context, db, permission)
                return partial(self.operate, name=tool, permission=permission, expected=expected)
            scope = await run_in_threadpool(self.snapshot, db, permission)

        if isinstance(form, SearchInput):
            service = tools.DocumentSearch(
                self.request,
                form,
                lambda db: self.context(db, permission),
                lambda db: self.confirmed_source(db, permission, scope),
                partial(self.require_active_tool, call=operation),
            )
            ranked = await service.run()
            return partial(
                self.release_documents,
                permission=permission,
                scope=scope,
                service=service,
                ranked=ranked,
            )

        assert isinstance(form, AnalysisInput)
        if form.scene == "receivables" and not scope.context.allows(tools.RECEIVABLE_METRICS):
            raise HTTPException(403, FORBIDDEN)
        # 分析线程自持只读会话，取消后不等候模型回包，也不会进入业务结果放行。
        analysis = await asyncio.to_thread(self.analyze, scope, permission, form, operation)
        return partial(
            self.release_analysis,
            permission=permission,
            scope=scope,
            business_day=form.business_date,
            analysis=analysis,
        )


def failure(message: str) -> types.ServerResult:
    return types.ServerResult(
        types.CallToolResult(
            content=[types.TextContent(type="text", text=message)],
            isError=True,
        )
    )


TOOL_FAILURE = "暂时无法完成调用，请稍后重试"


def tool_denial(error: HTTPException) -> types.ServerResult:
    if error.status_code in {401, 403, 404}:
        return failure(protocol_error(error).message)
    return failure("业务依据或配置已变化，请稍后重试")


def tool_success(payload: dict[str, Any]) -> types.ServerResult:
    return types.ServerResult(
        types.CallToolResult(
            content=[types.TextContent(type="text", text=dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
        )
    )


def tool_response(original: types.JSONRPCResponse, result: types.ServerResult) -> SessionMessage:
    response = types.JSONRPCResponse(
        jsonrpc="2.0",
        id=original.id,
        result=result.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
    return SessionMessage(types.JSONRPCMessage(response))


def protocol_error(error: HTTPException) -> types.ErrorData:
    if error.status_code == 401:
        return types.ErrorData(code=-32001, message=UNAUTHORIZED)
    if error.detail == UNPUBLISHED:
        return types.ErrorData(code=-32003, message=UNPUBLISHED)
    return types.ErrorData(code=-32002, message=FORBIDDEN)


async def protocol_access(action: EnterpriseRequest, operation: str) -> PermissionContext:
    try:
        async with db_session(action.request) as db:
            return await run_in_threadpool(action.authorize_protocol, db, operation)
    except HTTPException as error:
        await action.record(operation, False)
        raise McpError(protocol_error(error)) from error


type ToolResponder = RequestResponder[types.ClientRequest, types.ServerResult]


class EnterpriseServer(Server[dict[str, Any], Request]):
    def __init__(self, local_request: EnterpriseRequest | None) -> None:
        super().__init__("制造业 AI 知识中心 · 企业消费")
        self.local_request = local_request
        self.active_call: ContextVar[tuple[EnterpriseRequest, ToolCallAudit]] = ContextVar(
            "enterprise_mcp_tool_call"
        )
        self.tool_calls: dict[types.RequestId, tuple[ToolResponder, ToolCallAudit]] = {}

    async def action_for(self, request: object) -> EnterpriseRequest:
        if self.local_request is not None:
            return self.local_request
        assert isinstance(request, Request)
        return EnterpriseRequest(request, await bearer(request))

    async def cancel_tool(self, message: types.JSONRPCNotification) -> bool:
        try:
            notice = types.CancelledNotification.model_validate(message.model_dump())
        except ValidationError:
            return False
        request_id = notice.params.requestId
        active = self.tool_calls.get(request_id) if request_id is not None else None
        if active is None:
            return False
        responder, call = active
        if not (call.handed_off or call.denied or call.cancelled.is_set()):
            call.cancelled.set()
            await responder.cancel()
        return True

    async def _handle_request(
        self,
        message: ToolResponder,
        req: types.ClientRequestType,
        session: ServerSession,
        lifespan_context: dict[str, Any],
        raise_exceptions: bool,
    ) -> None:
        if not isinstance(req, types.CallToolRequest):
            await super()._handle_request(message, req, session, lifespan_context, raise_exceptions)
            return

        metadata = message.message_metadata
        request = metadata.request_context if isinstance(metadata, ServerMessageMetadata) else None
        action = await self.action_for(request)
        call = ToolCallAudit(tool_operation(req.params.name))
        self.tool_calls[message.request_id] = (message, call)
        binding = self.active_call.set((action, call))
        try:
            await super()._handle_request(message, req, session, lifespan_context, raise_exceptions)
        except anyio.get_cancelled_exc_class():
            # SDK 在工具执行阶段会收束主动取消。响应阶段也只结束对应请求。
            if not message.cancelled:
                raise
        finally:
            self.active_call.reset(binding)
            try:
                if message.cancelled:
                    await action.record_interruption(call, "cancelled")
                elif not (call.handed_off or call.denied):
                    await action.record_interruption(call, "aborted")
            finally:
                self.tool_calls.pop(message.request_id, None)


@dataclass
class AcceptedResponse:
    message: SessionMessage
    audited: anyio.Event = field(default_factory=anyio.Event)


class ProtocolOutbox(ObjectSendStream[SessionMessage]):
    def __init__(self, server: EnterpriseServer, tasks: TaskGroup) -> None:
        self.server = server
        self.tasks = tasks
        self.slot = anyio.Semaphore(1)
        self.send_stream, self.receive_stream = anyio.create_memory_object_stream[
            SessionMessage | AcceptedResponse
        ](1)

    async def send(self, item: SessionMessage) -> None:
        message = item.message.root
        active = (
            self.server.tool_calls.get(message.id)
            if isinstance(message, (types.JSONRPCResponse, types.JSONRPCError))
            and message.id is not None
            else None
        )
        if isinstance(message, types.JSONRPCError) and active is not None and active[0].cancelled:
            # SDK 在处理通知的任务内发送取消错误，容量不足时也要继续读取后续通知。
            self.tasks.start_soon(self.send_cancellation, item)
            return
        await self.enqueue(item, active)

    async def send_cancellation(self, item: SessionMessage) -> None:
        try:
            await self.enqueue(item, None)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            # 客户端已断开时不能交付协议错误，明确取消的审计仍由请求任务写入。
            pass

    async def enqueue(
        self, item: SessionMessage, active: tuple[ToolResponder, ToolCallAudit] | None
    ) -> None:
        message = item.message.root
        if (
            isinstance(message, types.JSONRPCResponse)
            and active is not None
            and active[1].prepare_result is not None
        ):
            await self.enqueue_result(message, *active)
            return

        await self.slot.acquire()
        if (
            isinstance(message, types.JSONRPCResponse)
            and active is not None
            and active[0].cancelled
        ):
            # 容量释放可能先于取消异常唤醒发送任务。终态已经选为取消，撤下正常响应。
            self.slot.release()
            return
        try:
            # 取得仍可用的出口前可取消。入队和标记交接之间不让出事件循环。
            self.send_stream.send_nowait(item)
        except BaseException:
            self.slot.release()
            raise
        if active is not None and not active[0].cancelled:
            active[1].handed_off = True

    async def enqueue_result(
        self, response: types.JSONRPCResponse, responder: ToolResponder, call: ToolCallAudit
    ) -> None:
        action, _ = self.server.active_call.get()
        # 只有拿到容量才开启最终权限事务，排队期间不持有令牌、权限或工作空间锁。
        await self.slot.acquire()
        accepted = False
        try:
            if responder.cancelled:
                return
            async with db_session(action.request) as db:
                try:
                    payload, expires_at, entry = await run_in_threadpool(
                        action.prepare_delivery, db, call
                    )
                    outbound = tool_response(response, tool_success(payload))
                    pending = AcceptedResponse(tool_response(response, failure(TOOL_FAILURE)))
                    if expires_at <= utc_now():
                        raise HTTPException(401, UNAUTHORIZED)
                except HTTPException as error:
                    refusal = tool_denial(error)
                except Exception as error:  # noqa: BLE001 - 出口不回显业务资料或内部异常。
                    logger.warning("企业 MCP 出口复核失败 kind=%s", type(error).__name__)
                    refusal = failure(TOOL_FAILURE)
                else:
                    if responder.cancelled:
                        return
                    # 仍持有当前授权的事务锁。标记交接后也须等成功审计提交才转发正文。
                    self.send_stream.send_nowait(pending)
                    call.handed_off = accepted = True
                    with anyio.CancelScope(shield=True):
                        await self.commit_result(db, action, call, entry, pending, outbound)
                    return

                await run_in_threadpool(db.rollback)
                if responder.cancelled:
                    return
                try:
                    await run_in_threadpool(action.audit, db, call, False)
                except Exception as audit_error:  # noqa: BLE001 - 数据库故障不回显内部异常。
                    logger.warning("企业 MCP 拒绝审计写入失败 kind=%s", type(audit_error).__name__)
                if not responder.cancelled:
                    self.send_stream.send_nowait(tool_response(response, refusal))
                    call.handed_off = accepted = True
        finally:
            if not accepted:
                self.slot.release()

    async def commit_result(
        self,
        db: Session,
        action: EnterpriseRequest,
        call: ToolCallAudit,
        entry: AuditLog,
        pending: AcceptedResponse,
        outbound: SessionMessage,
    ) -> None:
        try:
            await run_in_threadpool(db.commit)
        except Exception as error:  # noqa: BLE001 - 审计未确认时撤下业务正文。
            logger.warning("企业 MCP 出口审计提交失败 kind=%s", type(error).__name__)
            try:
                await run_in_threadpool(db.rollback)
                # 提交结果未知时保留数据库原状。未提交行的编号可能已被其他调用重用。
                if not (isinstance(error, DBAPIError) and error.connection_invalidated):
                    await run_in_threadpool(action.audit, db, call, False)
            except Exception as audit_error:  # noqa: BLE001 - 数据库故障仍只交付受控错误。
                logger.warning("企业 MCP 拒绝审计写入失败 kind=%s", type(audit_error).__name__)
        else:
            call.entry_id = entry.id
            pending.message = outbound
        finally:
            pending.audited.set()

    async def aclose(self) -> None:
        await self.send_stream.aclose()

    async def forward(self, writer: MemoryObjectSendStream[SessionMessage]) -> None:
        async with self.receive_stream:
            async for item in self.receive_stream:
                if isinstance(item, AcceptedResponse):
                    await item.audited.wait()
                    item = item.message
                await writer.send(item)
                self.slot.release()


def make_server(local_request: EnterpriseRequest | None = None) -> EnterpriseServer:
    server = EnterpriseServer(local_request)

    async def incoming() -> EnterpriseRequest:
        return await server.action_for(server.request_context.request)

    async def list_tools(_request: types.ListToolsRequest) -> types.ServerResult:
        context = await protocol_access(await incoming(), "list_tools")
        return types.ServerResult(types.ListToolsResult(tools=tools.list_tools(context)))

    async def ping(_request: types.PingRequest) -> types.ServerResult:
        await protocol_access(await incoming(), "ping")
        return types.ServerResult(types.EmptyResult())

    async def tool_result(
        action: EnterpriseRequest, request: types.CallToolRequest, operation: ToolCallAudit
    ) -> types.ServerResult:
        try:
            operation.prepare_result = await action.call(
                request.params.name, request.params.arguments or {}, operation
            )
        except HTTPException as error:
            await action.record(operation, False)
            return tool_denial(error)
        except ValidationError:
            await action.record(operation, False)
            return failure("调用参数格式不正确")
        except ModelUnavailable:
            await action.record(operation, False)
            return failure("模型暂不可用，请稍后重试")
        except Exception as error:  # noqa: BLE001 - 协议返回和日志均不得暴露业务载荷
            logger.warning("企业 MCP 调用失败 kind=%s", type(error).__name__)
            await action.record(operation, False)
        # 成功载荷只由已经取得出口容量的最终权限事务填充。
        return failure(TOOL_FAILURE)

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        action, call = server.active_call.get()
        result = await tool_result(action, request, call)
        await anyio.lowlevel.checkpoint_if_cancelled()
        return result

    # 直接注册 SDK 请求处理器，避免工具名缓存跨身份，并在参数校验前保留拒绝审计。
    server.request_handlers[types.ListToolsRequest] = list_tools
    server.request_handlers[types.CallToolRequest] = call_tool
    server.request_handlers[types.PingRequest] = ping
    return server


async def run_protocol(
    server: EnterpriseServer,
    reader: MemoryObjectReceiveStream[SessionMessage | Exception],
    writer: MemoryObjectSendStream[SessionMessage],
    local_request: EnterpriseRequest | None = None,
) -> None:
    send, receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    input_eof = False

    async def verify_messages() -> None:
        nonlocal input_eof
        # SDK 自行处理初始化和通知，凭据校验必须先于会话状态机。
        async with reader, send:
            async for envelope in reader:
                if not isinstance(envelope, SessionMessage):
                    if local_request is not None:
                        await local_request.record("message", False)
                    continue
                message = envelope.message.root
                action = local_request
                if action is None:
                    assert isinstance(envelope.metadata, ServerMessageMetadata)
                    request = envelope.metadata.request_context
                    assert isinstance(request, Request)
                    action = EnterpriseRequest(request, await bearer(request))
                try:
                    if isinstance(message, types.JSONRPCRequest) and message.method == "initialize":
                        await protocol_access(action, "initialize")
                    else:
                        async with db_session(action.request) as db:
                            await run_in_threadpool(action.context, db)
                except (HTTPException, McpError) as error:
                    if isinstance(error, HTTPException):
                        await action.record(message_operation(message), False)
                        details = protocol_error(error)
                    else:
                        details = error.error
                    if isinstance(message, types.JSONRPCRequest):
                        denied = types.JSONRPCError(
                            jsonrpc="2.0",
                            id=message.id,
                            error=details,
                        )
                        await outbox.send(SessionMessage(types.JSONRPCMessage(denied)))
                    continue
                if isinstance(message, types.JSONRPCNotification) and (
                    message.method == "notifications/cancelled"
                    and await server.cancel_tool(message)
                ):
                    continue
                await send.send(envelope)
            input_eof = True

    # SDK 只关闭内部队列，协议会话还要关闭实际写端，让传输层收到 EOF。
    async with writer, anyio.create_task_group() as tasks:
        outbox = ProtocolOutbox(server, tasks)

        async def deliver() -> None:
            try:
                await outbox.forward(writer)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                tasks.cancel_scope.cancel()

        tasks.start_soon(verify_messages)
        tasks.start_soon(deliver)
        # SDK 1.30 的会话出口仅使用异步资源和 send，具体注解为内存流。
        sdk_writer = cast(MemoryObjectSendStream[SessionMessage], outbox)
        await server.run(receive, sdk_writer, server.create_initialization_options())
        # 正常半关闭输入后，SDK 已关闭队列入口。先让已接管的响应写完再关闭输出。
        if not input_eof:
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


class ProtocolAction(Protocol):
    def context(self, db: Session) -> PermissionContext: ...

    def authorize_protocol(
        self, db: Session, operation: str, *, check_origin: bool = False
    ) -> PermissionContext: ...

    async def record(self, operation: str, allowed: bool) -> bool: ...


def enterprise_router() -> APIRouter:
    async def run(
        reader: MemoryObjectReceiveStream[SessionMessage | Exception],
        writer: MemoryObjectSendStream[SessionMessage],
    ) -> None:
        await run_protocol(make_server(), reader, writer)

    return sse_router(SSE_PREFIX, EnterpriseRequest, credential_hash, run)


def sse_router(
    prefix: str,
    action_for: Callable[[Request, HTTPAuthorizationCredentials | None], ProtocolAction],
    digest_for: Callable[[HTTPAuthorizationCredentials | None], str | None],
    run: Callable[
        [
            MemoryObjectReceiveStream[SessionMessage | Exception],
            MemoryObjectSendStream[SessionMessage],
        ],
        Awaitable[None],
    ],
    *,
    identify: Callable[[object], str] = message_operation,
    unauthorized: str = UNAUTHORIZED,
    forbidden: str = FORBIDDEN,
    message_limit: int = DEFAULT_MAX_REQUEST_BODY_SIZE,
) -> APIRouter:
    sdk_private_logging()
    router = APIRouter(prefix=prefix, include_in_schema=False)
    transport = SseServerTransport(prefix + MESSAGE_PATH, max_request_body_size=message_limit)
    connections: dict[str, set[anyio.CancelScope]] = defaultdict(set)

    def close_credential_streams(digest: str | None) -> None:
        if digest is not None:
            for connection in tuple(connections.get(digest, ())):
                connection.cancel()

    async def connect(scope: Scope, receive: Receive, send: Send) -> None:
        identity = scope["user"]
        assert isinstance(identity, AuthenticatedUser)
        digest = identity.access_token.client_id
        started, completed = False, False

        async def stream_send(message: Message) -> None:
            nonlocal started, completed
            await send(message)
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                completed = True

        with anyio.CancelScope() as connection:
            registered = connections[digest]
            registered.add(connection)
            try:
                async with transport.connect_sse(scope, receive, stream_send) as (reader, writer):
                    await run(reader, writer)
            finally:
                registered.discard(connection)
                if not registered:
                    connections.pop(digest, None)
        if connection.cancel_called:
            if started and not completed:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            elif not started:
                await JSONResponse(
                    {"detail": unauthorized},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )(scope, receive, send)

    @router.get("/sse")
    async def get_sse(request: Request) -> Response:
        credentials = await bearer(request)
        action = action_for(request, credentials)
        digest = digest_for(credentials)
        try:
            async with db_session(request) as db:
                await run_in_threadpool(action.authorize_protocol, db, "connect", check_origin=True)
        except HTTPException as error:
            await action.record("connect", False)
            if error.status_code == 401:
                close_credential_streams(digest)
            raise
        assert digest is not None
        return ProtocolResponse(connect, digest)

    @router.post(MESSAGE_PATH)
    async def post_message(request: Request) -> Response:
        credentials = await bearer(request)
        action = action_for(request, credentials)
        digest = digest_for(credentials)
        if digest is None:
            await action.record("message", False)
            raise HTTPException(401, unauthorized, headers={"WWW-Authenticate": "Bearer"})

        async def authenticate_message(
            scope: Scope, receive: Receive, send: Send, *, inspect_body: bool = True
        ) -> bool:
            try:
                async with db_session(request) as db:
                    await run_in_threadpool(action.context, db)
            except HTTPException as error:
                operation = (
                    await rejected_operation(scope, receive, identify)
                    if inspect_body
                    else "message"
                )
                await action.record(operation, False)
                try:
                    await JSONResponse(
                        {"detail": unauthorized if error.status_code == 401 else forbidden},
                        status_code=error.status_code,
                        headers=error.headers,
                    )(scope, receive, send)
                finally:
                    if error.status_code == 401:
                        close_credential_streams(digest)
                return False
            return True

        async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
            if not await authenticate_message(scope, receive, send):
                return

            try:
                enforce_origin(request)
                UUID(hex=request.query_params.get("session_id", ""))
            except (ValueError, HTTPException) as error:
                await action.record("message", False)
                detail = forbidden if isinstance(error, HTTPException) else "会话标识无效"
                await JSONResponse(
                    {"detail": detail}, status_code=403 if isinstance(error, HTTPException) else 400
                )(scope, receive, send)
                return

            async def audit_rejection(message: Message) -> None:
                if message["type"] == "http.response.start" and message["status"] >= 400:
                    await action.record("message", False)
                await send(message)

            replaced_size_response = False

            async def reject_oversize(message: Message) -> None:
                nonlocal replaced_size_response
                if message["type"] == "http.response.start" and message["status"] == 413:
                    replaced_size_response = not await authenticate_message(
                        scope, receive, send, inspect_body=False
                    )
                if not replaced_size_response:
                    await audit_rejection(message)

            async def forward(scope: Scope, receive: Receive, _send: Send) -> None:
                # 凭据可能在等待有界请求体时吊销。验证通过后才进入官方 SDK。
                if await authenticate_message(scope, receive, send):
                    await transport.handle_post_message(scope, receive, audit_rejection)

            await RequestBodyLimitMiddleware(forward, message_limit)(
                scope, receive, reject_oversize
            )

        return ProtocolResponse(dispatch, digest)

    return router


def enforce_origin(request: Request) -> None:
    origins = request.headers.getlist("Origin")
    if origins and origins != [f"{request.url.scheme}://{request.url.netloc}"]:
        raise HTTPException(403, FORBIDDEN)


async def run_stdio(app: FastAPI) -> None:
    sdk_private_logging()
    token = os.environ.get("MAKB_MCP_TOKEN")
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})
    credentials = (
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token) if token else None
    )
    action = EnterpriseRequest(request, credentials)
    try:
        async with db_session(request) as db:
            await run_in_threadpool(action.authorize_protocol, db, "connect")
    except HTTPException:
        await action.record("connect", False)
        return
    server = make_server(action)
    async with stdio_server() as (reader, writer):
        await run_protocol(server, reader, writer, action)


if __name__ == "__main__":
    # 兼容原 stdio 命令；应用装配只由命令入口触发。
    from app.main import create_app
    from app.modules.mcp_server.router_fde import run_fde_stdio

    parser = argparse.ArgumentParser()
    parser.add_argument("--surface", choices=("enterprise", "fde"), default="enterprise")
    if parser.parse_args().surface == "fde":
        asyncio.run(run_fde_stdio(create_app()))
    else:
        asyncio.run(run_stdio(create_app()))
