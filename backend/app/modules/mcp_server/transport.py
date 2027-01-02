import argparse
import asyncio
import logging
import os
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from importlib import import_module
from json import dumps
from threading import Event
from time import perf_counter
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from mcp import types
from mcp.server import Server
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.sse import SseServerTransport
from mcp.server.stdio import stdio_server
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.exceptions import McpError
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.policy import PermissionContext, bearer, get_permission_context
from app.core.security import TOKEN_PREFIX, hash_mcp_token
from app.infra.db import db_session
from app.infra.model_gateway import ModelConfig, ModelUnavailable
from app.modules.analytics.warehouse import AnalyticsWarehouse
from app.modules.knowledge.qa_material import lock_readers
from app.modules.mcp_server import enterprise_tools as tools
from app.modules.mcp_server.models import EnterpriseCallReceipt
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
from app.modules.ontology.facade import ontology_queries
from app.modules.system.models import AuditLog, McpToken, as_utc, utc_now
from app.modules.system.service import effective_model
from app.spec07_ports import DraftInput, ExplorationPort, ExploreInput, MarginQuery

SSE_PREFIX = "/mcp/enterprise"
MESSAGE_PATH = "/messages"
UNAUTHORIZED = "企业受限令牌无效、已过期或已吊销"
FORBIDDEN = "当前权限或发布状态不允许此操作"
logger = logging.getLogger(__name__)
type ToolAuditOutcome = Literal["denied", "cancelled", "aborted"]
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
    call_id: str = field(default_factory=lambda: uuid4().hex, repr=False)
    entry_id: int | None = None
    denied: bool = False
    cancelled: Event = field(default_factory=Event)
    prepare_result: ToolResult | None = field(default=None, repr=False)
    received_at: float = field(default_factory=perf_counter)

    @property
    def deadline(self) -> float | None:
        if self.operation == "call.draft_stop":
            return self.received_at + 1
        if self.operation in {"call.explore_business", "call.query_margin"}:
            return self.received_at + 3
        return None

    def limit_transaction(self, db: Session) -> None:
        deadline = self.deadline
        if deadline is None:
            return
        remaining = min(2900, int((deadline - perf_counter()) * 1000))
        if remaining <= 0:
            raise HTTPException(504, "已超过本次工具调用时限")
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(remaining)})

    def require_running(self) -> None:
        if self.cancelled.is_set():
            raise HTTPException(409, "企业工具调用已取消")
        if self.deadline is not None and perf_counter() >= self.deadline:
            raise HTTPException(504, "已超过本次工具调用时限")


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

    def audit(self, db: Session, operation: str, allowed: bool) -> bool:
        token = self.token(db, lock=allowed)
        allowed = bool(
            allowed and token and token.revoked_at is None and as_utc(token.expires_at) > utc_now()
        )
        db.add(self.audit_entry(token, operation, "allowed" if allowed else "denied"))
        db.commit()
        return allowed

    async def record(self, operation: str, allowed: bool) -> bool:
        async with db_session(self.request) as db:
            return await run_in_threadpool(self.audit, db, operation, allowed)

    def update_tool_audit(
        self, db: Session, call: ToolCallAudit, outcome: ToolAuditOutcome
    ) -> None:
        # 审计与唯一回执同事务提交。即使提交结果未知，也能核对原调用而不猜测自增编号。
        lookup = (
            select(AuditLog)
            .join(EnterpriseCallReceipt)
            .where(EnterpriseCallReceipt.call_id == call.call_id)
            .with_for_update(of=AuditLog)
        )
        entry = db.scalar(lookup)
        if entry is None:
            entry = self.audit_entry(self.token(db), call.operation, outcome)
            db.add(EnterpriseCallReceipt(call_id=call.call_id, audit=entry))
            try:
                db.commit()
                return
            except IntegrityError:
                # 原事务可能刚提交。补写因唯一回执回滚后，改写原行。
                db.rollback()
                entry = db.scalar(lookup)
                if entry is None:
                    raise
        entry.action = f"mcp.{call.operation}.{outcome}"
        db.commit()

    async def reconcile_tool_audit(self, call: ToolCallAudit, outcome: ToolAuditOutcome) -> None:
        if outcome != "denied":
            call.cancelled.set()
        try:
            with anyio.CancelScope(shield=True):
                for attempt in range(2):
                    try:
                        async with db_session(self.request) as db:
                            await run_in_threadpool(self.update_tool_audit, db, call, outcome)
                    except DBAPIError as error:
                        if attempt or not error.connection_invalidated:
                            raise
                    else:
                        call.denied = outcome == "denied"
                        break
        except Exception as error:  # noqa: BLE001 - 协议响应及日志不回显凭据或正文。
            logger.warning("企业 MCP 终态审计写入失败 kind=%s", type(error).__name__)

    def prepare_delivery(
        self, db: Session, call: ToolCallAudit
    ) -> tuple[dict[str, Any], datetime, AuditLog]:
        call.require_running()
        call.limit_transaction(db)
        assert call.prepare_result is not None
        payload = call.prepare_result(db)
        token = self.require_active_token(db)
        entry = self.audit_entry(token, call.operation, "allowed")
        db.add(EnterpriseCallReceipt(call_id=call.call_id, audit=entry))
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
        ruling = ontology_queries(db, facts.context).effective_ruling(facts.mapping.id, business_day)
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
            await run_in_threadpool(operation.limit_transaction, db)
            if tool not in tools.TOOL_ACCESS:
                await run_in_threadpool(self.context, db)
                raise HTTPException(403, FORBIDDEN)
            permission, schema = tools.TOOL_ACCESS[tool]
            form = schema.model_validate(arguments)
            if type(form) is tools.ToolInput:
                expected = await run_in_threadpool(self.context, db, permission)
                return partial(self.operate, name=tool, permission=permission, expected=expected)
            scope = await run_in_threadpool(self.snapshot, db, permission)

        if isinstance(form, (ExploreInput, MarginQuery, DraftInput)):
            exploration: ExplorationPort = self.request.app.state.exploration

            def recheck(tx: Session) -> PermissionContext:
                operation.require_running()
                with self.confirmed_source(tx, permission, scope):
                    return scope.context

            # 准备阶段自持短会话，模型出站前释放。草稿与最终审计沿用同一交付事务。
            operation.require_running()
            complete = await exploration.prepare(scope.context, form, recheck=recheck, deadline=operation.deadline)

            def deliver(tx: Session) -> dict[str, Any]:
                operation.require_running()
                result = complete(tx)
                # 超时或受限结果也不得绕过令牌、发布状态与警告依据校验。
                recheck(tx)
                return tools.response_with_warnings(tool, result, scope.warnings)

            return deliver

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
    if error.status_code == 504:
        return failure("本次查询或起草已超时，未确认结果，请核对后再试")
    if error.status_code in {401, 403, 404}:
        return failure(protocol_error(error).message)
    return failure("业务依据或配置已变化，请稍后重试")


def tool_success(payload: dict[str, Any], *, operation: str = "") -> types.ServerResult:
    # 毛利结果与起草回执均与 Web 共用，发布门禁的提示随完整文字回执返回。
    structured = payload
    if operation in {"call.query_margin", "call.draft_stop"}:
        structured = {key: value for key, value in payload.items() if key not in {"warnings", "limitations"}}
    return types.ServerResult(
        types.CallToolResult(
            content=[types.TextContent(type="text", text=dumps(payload, ensure_ascii=False))],
            structuredContent=structured,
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


@dataclass
class PendingTool:
    action: EnterpriseRequest
    call: ToolCallAudit
    started: bool = False
    handler_returned: bool = False


def make_server(
    calls: dict[types.RequestId, PendingTool],
    local_request: EnterpriseRequest | None,
) -> Server[dict[str, Any], Request]:
    server: Server[dict[str, Any], Request] = Server("制造业 AI 知识中心 · 企业消费")

    async def incoming() -> EnterpriseRequest:
        if local_request is not None:
            return local_request
        request = server.request_context.request
        assert isinstance(request, Request)
        return EnterpriseRequest(request, await bearer(request))

    async def list_tools(_request: types.ListToolsRequest) -> types.ServerResult:
        context = await protocol_access(await incoming(), "list_tools")
        return types.ServerResult(types.ListToolsResult(tools=tools.list_tools(context)))

    async def ping(_request: types.PingRequest) -> types.ServerResult:
        await protocol_access(await incoming(), "ping")
        return types.ServerResult(types.EmptyResult())

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        pending = calls[server.request_context.request_id]
        action, call = pending.action, pending.call
        pending.started = True
        try:
            call.prepare_result = await action.call(
                request.params.name, request.params.arguments or {}, call
            )
        except HTTPException as error:
            return tool_denial(error)
        except ValidationError:
            return failure("调用参数格式不正确")
        except ModelUnavailable:
            return failure("模型暂不可用，请稍后重试")
        except Exception as error:  # noqa: BLE001 - 不记录凭据、工具输入或业务结果。
            logger.warning("企业 MCP 调用失败 kind=%s", type(error).__name__)
        finally:
            pending.handler_returned = True
        # 只把稳定占位结果交给 SDK。应用出口会在交付前生成经重新授权的业务正文。
        return failure(TOOL_FAILURE)

    server.request_handlers.update(
        {
            types.ListToolsRequest: list_tools,
            types.PingRequest: ping,
            types.CallToolRequest: call_tool,
        }
    )
    return server


async def finish_tool(
    pending: PendingTool,
    envelope: SessionMessage,
    message: types.JSONRPCResponse | types.JSONRPCError,
) -> SessionMessage:
    action, call = pending.action, pending.call
    if (
        isinstance(message, types.JSONRPCResponse)
        and call.prepare_result is not None
        and not call.cancelled.is_set()
    ):
        with anyio.CancelScope(shield=True):
            async with db_session(action.request) as db:
                try:
                    payload, expires_at, entry = await run_in_threadpool(
                        action.prepare_delivery, db, call
                    )
                    if expires_at <= utc_now():
                        raise HTTPException(401, UNAUTHORIZED)
                    outbound = tool_response(message, tool_success(payload, operation=call.operation))
                    call.require_running()
                    await run_in_threadpool(db.commit)
                    call.entry_id = entry.id
                except HTTPException as error:
                    await run_in_threadpool(db.rollback)
                    envelope = tool_response(message, tool_denial(error))
                except Exception as error:  # noqa: BLE001 - 审计提交未确认，不放行业务结果。
                    logger.warning("企业 MCP 出口复核失败 kind=%s", type(error).__name__)
                    await run_in_threadpool(db.rollback)
                else:
                    envelope = outbound

    # 提交回执丢失时也要核对原行。现有结论若已落库，在同一行修正终态。
    if not call.cancelled.is_set() and call.entry_id is None:
        await action.reconcile_tool_audit(call, "denied")
    # 拒绝审计提交期间也可能收到取消，交付前以最新终态为准。
    if call.cancelled.is_set():
        await action.reconcile_tool_audit(call, "cancelled")
        return SessionMessage(
            types.JSONRPCMessage(
                types.JSONRPCError(
                    jsonrpc="2.0",
                    id=message.id,
                    error=types.ErrorData(code=0, message="Request cancelled"),
                )
            )
        )
    return envelope


async def run_protocol(
    reader: MemoryObjectReceiveStream[SessionMessage | Exception],
    writer: MemoryObjectSendStream[SessionMessage],
    local_request: EnterpriseRequest | None = None,
) -> None:
    incoming, sdk_input = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    sdk_output, outgoing = anyio.create_memory_object_stream[SessionMessage](0)
    calls: dict[types.RequestId, PendingTool] = {}
    server = make_server(calls, local_request)
    input_eof = False

    async def verify_messages(errors: MemoryObjectSendStream[SessionMessage]) -> None:
        nonlocal input_eof
        async with reader, incoming, errors:
            async for envelope in reader:
                received_at = perf_counter()
                if not isinstance(envelope, SessionMessage):
                    if local_request is not None:
                        await local_request.record("message", False)
                    continue
                action = local_request
                if action is None:
                    assert isinstance(envelope.metadata, ServerMessageMetadata)
                    request = envelope.metadata.request_context
                    assert isinstance(request, Request)
                    action = EnterpriseRequest(request, await bearer(request))
                message = envelope.message.root
                tool = ToolCallAudit(message_operation(message), received_at=received_at) if (
                    isinstance(message, types.JSONRPCRequest) and message.method == "tools/call"
                ) else None
                if isinstance(message, types.JSONRPCRequest) and message.id in calls:
                    # 活跃 ID 属于已接纳的调用，重复请求不得更改其身份或审计。
                    await action.record(message_operation(message), False)
                    continue
                try:
                    if isinstance(message, types.JSONRPCRequest) and message.method == "initialize":
                        await protocol_access(action, "initialize")
                    else:
                        async with db_session(action.request) as db:
                            if tool is not None:
                                await run_in_threadpool(tool.limit_transaction, db)
                            await run_in_threadpool(action.context, db)
                except (HTTPException, McpError) as error:
                    if isinstance(error, HTTPException):
                        await action.record(message_operation(message), False)
                        details = protocol_error(error)
                    else:
                        details = error.error
                    if isinstance(message, types.JSONRPCRequest):
                        denied = types.JSONRPCError(jsonrpc="2.0", id=message.id, error=details)
                        await errors.send(SessionMessage(types.JSONRPCMessage(denied)))
                    continue

                if isinstance(message, types.JSONRPCRequest) and message.method == "tools/call":
                    assert tool is not None
                    calls[message.id] = PendingTool(action, tool)
                elif (
                    isinstance(message, types.JSONRPCNotification)
                    and message.method == "notifications/cancelled"
                ):
                    try:
                        notice = types.CancelledNotification.model_validate(message.model_dump())
                    except ValidationError:
                        continue
                    key = notice.params.requestId
                    pending = calls.get(key) if key is not None else None
                    if pending is not None:
                        if pending.call.cancelled.is_set():
                            continue
                        pending.call.cancelled.set()
                        # 已返回的处理器由应用出口处理取消。在途处理器仍由 SDK 取消。
                        if pending.handler_returned:
                            continue
                await incoming.send(envelope)
            input_eof = True

    async def deliver() -> None:
        async with outgoing:
            async for envelope in outgoing:
                message = envelope.message.root
                if (
                    isinstance(message, (types.JSONRPCResponse, types.JSONRPCError))
                    and message.id is not None
                ):
                    pending = calls.get(message.id)
                    if pending is not None:
                        envelope = await finish_tool(pending, envelope, message)
                        calls.pop(message.id)
                await writer.send(envelope)

    try:
        async with writer, sdk_output, anyio.create_task_group() as tasks:

            async def forward() -> None:
                try:
                    await deliver()
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    tasks.cancel_scope.cancel()

            tasks.start_soon(verify_messages, sdk_output.clone())
            tasks.start_soon(forward)
            await server.run(sdk_input, sdk_output, server.create_initialization_options())
            # 输入半关闭时，仍交付已经被出口接收的最后一条响应。
            if not input_eof:
                tasks.cancel_scope.cancel()
            await sdk_output.aclose()
    finally:
        for pending in calls.values():
            if pending.started and not pending.call.denied:
                await pending.action.reconcile_tool_audit(
                    pending.call,
                    "cancelled" if pending.call.cancelled.is_set() else "aborted",
                )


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
        await run_protocol(reader, writer)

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
    async with stdio_server() as (reader, writer):
        await run_protocol(reader, writer, action)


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
