import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from secrets import token_urlsafe
from typing import Annotated, Any, Literal

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from pydantic import AwareDatetime, BaseModel, Field, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.crypto import mask_secret
from app.core.policy import (
    PermissionContext,
    bearer,
    fde_mcp_context,
    require_fde_admin,
    workspace_target,
)
from app.core.security import hash_mcp_token
from app.infra.db import Database, db_session
from app.modules.mcp_server import draft_service, fde_tools
from app.modules.mcp_server.models import FdeToken, GovernanceDraft
from app.modules.mcp_server.transport import (
    credential_hash,
    enforce_origin,
    failure,
    sdk_private_logging,
    sse_router,
    tool_success,
)
from app.modules.system.models import AuditLog, McpToken, User, as_utc, utc_now
from app.modules.system.schemas import Id, Input, Label
from app.modules.system.service import audit

logger = logging.getLogger(__name__)
TOKEN_PREFIX = "fde_"
MAX_LIFETIME = timedelta(hours=1)
UNAUTHORIZED = "治理令牌无效、已过期或已吊销"
FORBIDDEN = "当前凭据无权使用实施治理服务"
NO_STORE = {"Cache-Control": "no-store"}
Admin = Annotated[PermissionContext, Depends(require_fde_admin)]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


router = APIRouter(
    prefix="/services/mcp/fde",
    tags=["实施治理令牌与草案"],
    dependencies=[Depends(no_store)],
)


class TokenInput(Input):
    name: Label
    expires_at: AwareDatetime


class TokenView(BaseModel):
    id: int
    name: str
    token_mask: str
    expires_at: datetime
    revoked_at: datetime | None
    status: str


class IssuedToken(TokenView):
    plain_token: str = Field(repr=False)


class ConfirmInput(Input):
    warning_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def token_view(row: FdeToken) -> TokenView:
    expires = as_utc(row.expires_at)
    revoked = as_utc(row.revoked_at) if row.revoked_at else None
    return TokenView(
        id=row.id,
        name=row.name,
        token_mask=row.token_mask,
        expires_at=expires,
        revoked_at=revoked,
        status="REVOKED" if revoked else "EXPIRED" if expires <= utc_now() else "ACTIVE",
    )


def audit_entry(token: FdeToken | None, operation: str, result: str | None = None) -> AuditLog:
    return AuditLog(
        workspace_id=token.workspace_id if token else None,
        user_id=token.user_id if token else None,
        fde_mcp_token_id=token.id if token else None,
        action=f"mcp.fde.{operation}" + (f".{result}" if result else ""),
    )


@router.get("/tokens")
def tokens(request: Request, db: Database, context: Admin, credentials: Bearer) -> list[TokenView]:
    rows = db.scalars(
        select(FdeToken)
        .where(FdeToken.workspace_id == context.selected_workspace())
        .order_by(FdeToken.id.desc())
    )
    result = [token_view(row) for row in rows]
    draft_service.require_draft_authority(request, db, context, credentials)
    return result


@router.post("/tokens", status_code=201)
def issue(form: TokenInput, db: Database, context: Admin) -> IssuedToken:
    workspace = context.selected_workspace()
    user = draft_service.require_current_admin(db, context)
    now = utc_now()
    if not now < form.expires_at <= now + MAX_LIFETIME:
        raise HTTPException(422, "请选择未来一小时内的有效期", headers=NO_STORE)
    if "\x00" in form.name:
        raise HTTPException(422, "请输入有效的令牌名称", headers=NO_STORE)
    plain = TOKEN_PREFIX + token_urlsafe(32)
    row = FdeToken(
        workspace_id=workspace,
        user_id=user.id,
        auth_version=user.auth_version,
        name=form.name,
        token_hash=hash_mcp_token(plain),
        token_mask=mask_secret(plain),
        expires_at=form.expires_at,
    )
    db.add(row)
    db.flush()
    audit(
        db,
        user.id,
        workspace,
        "mcp.fde.token.issue",
        row.id,
        fde_mcp_token_id=row.id,
        after={"expires_at": as_utc(row.expires_at).isoformat(), "revoked_at": None},
    )
    db.commit()
    return IssuedToken(**token_view(row).model_dump(), plain_token=plain)


@router.post("/tokens/{token_id}/revoke", status_code=204)
def revoke(token_id: Id, db: Database, context: Admin) -> None:
    row = db.scalar(
        select(FdeToken)
        .where(FdeToken.workspace_id == context.selected_workspace(), FdeToken.id == token_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(404, "当前工作空间中找不到该治理令牌", headers=NO_STORE)
    user = draft_service.require_current_admin(db, context)
    if row.revoked_at is None:
        now = utc_now()
        row.revoked_at = now
        audit(
            db,
            user.id,
            row.workspace_id,
            "mcp.fde.token.revoke",
            row.id,
            fde_mcp_token_id=row.id,
            before={"revoked_at": None},
            after={"revoked_at": now.isoformat()},
        )
        db.commit()


@router.get("/drafts")
def drafts(
    request: Request,
    db: Database,
    context: Admin,
    credentials: Bearer,
    response: Response,
    status: Literal["PENDING", "CONFIRMED", "REJECTED", "all"] | None = None,
    start: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    end: Annotated[AwareDatetime | None, Query(alias="to")] = None,
    operator_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
    limit: Annotated[int | None, Query(gt=0, le=100)] = None,
    offset: Annotated[int | None, Query(ge=0, le=2_147_483_647)] = None,
) -> list[draft_service.DraftSummary]:
    draft_service.require_draft_authority(request, db, context, credentials)
    if start is not None and end is not None and start > end:
        raise HTTPException(422, "开始时间不能晚于结束时间")
    workspace = context.selected_workspace()
    query = select(GovernanceDraft).where(GovernanceDraft.workspace_id == workspace)
    if status != "all":
        query = query.where(GovernanceDraft.status == (status or "PENDING"))
    if start is not None:
        query = query.where(GovernanceDraft.created_at >= as_utc(start))
    if end is not None:
        query = query.where(GovernanceDraft.created_at <= as_utc(end))
    if operator_id is not None:
        issued_by = select(FdeToken.id).where(
            FdeToken.workspace_id == workspace, FdeToken.user_id == operator_id
        )
        query = query.where(
            or_(GovernanceDraft.decided_by == operator_id, GovernanceDraft.token_id.in_(issued_by))
        )
    page = query.order_by(GovernanceDraft.id.desc())
    if any(value is not None for value in (status, start, end, operator_id, limit, offset)):
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        rows = list(db.scalars(page.limit(limit or 20).offset(offset or 0)))
    else:
        rows = list(db.scalars(page))
        total = len(rows)
    response.headers["X-Total-Count"] = str(total)
    return [draft_service.summary(row) for row in rows]


@router.get("/drafts/{draft_id}")
def read_draft(
    draft_id: Id, request: Request, db: Database, context: Admin, credentials: Bearer,
) -> draft_service.DraftDetail:
    draft_service.require_draft_authority(request, db, context, credentials)
    return draft_service.detail(
        db, draft_service.find_draft(db, context.selected_workspace(), draft_id)
    )


@router.post("/drafts/{draft_id}/confirm")
def confirm(
    draft_id: Id,
    request: Request,
    db: Database,
    context: Admin,
    credentials: Bearer,
    form: ConfirmInput | None = None,
) -> draft_service.DraftDetail:
    return draft_service.decide(
        request,
        db,
        context,
        draft_id,
        "confirm",
        credentials,
        form.warning_revision if form else None,
    )


@router.post("/drafts/{draft_id}/reject")
def reject(
    draft_id: Id, request: Request, db: Database, context: Admin, credentials: Bearer
) -> draft_service.DraftDetail:
    return draft_service.decide(request, db, context, draft_id, "reject", credentials)


def fde_digest(credentials: HTTPAuthorizationCredentials | None) -> str | None:
    if credentials is None:
        return None
    value = credentials.credentials
    if value.startswith(TOKEN_PREFIX) and len(value) <= 4096:
        return hash_mcp_token(value)
    return None


def operation_for(message: object) -> str:
    if isinstance(message, types.JSONRPCRequest):
        if message.method == "tools/call":
            return call_operation((message.params or {}).get("name"))
        return {"initialize": "initialize", "ping": "ping", "tools/list": "list_tools"}.get(
            message.method, "message"
        )
    return "message"


def call_operation(name: object) -> str:
    return f"call.{name if isinstance(name, str) and name in fde_tools.CATALOG else 'unknown'}"


def unauthorized() -> HTTPException:
    return HTTPException(401, UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})


def denied() -> HTTPException:
    return HTTPException(403, FORBIDDEN)


@dataclass(frozen=True)
class FdeRequest:
    request: Request
    credentials: HTTPAuthorizationCredentials | None = field(repr=False)

    def token(self, db: Session, *, lock: bool = False) -> FdeToken | None:
        digest = fde_digest(self.credentials)
        if digest is None:
            return None
        query = (
            select(FdeToken)
            .where(FdeToken.token_hash == digest)
            .execution_options(populate_existing=True)
        )
        return db.scalar(query.with_for_update(read=True) if lock else query)

    def binding(self, db: Session, *, lock: bool = False) -> tuple[FdeToken, PermissionContext]:
        if credential_hash(self.credentials) is not None:
            raise denied()
        token = self.token(db, lock=lock)
        if token is None or token.revoked_at is not None or as_utc(token.expires_at) <= utc_now():
            raise unauthorized()
        target = workspace_target(self.request)
        if target is not None and target != token.workspace_id:
            raise denied()
        query = (
            select(User).where(User.id == token.user_id).execution_options(populate_existing=True)
        )
        user = db.scalar(query.with_for_update(read=True) if lock else query)
        if (
            user is None
            or not user.is_fde_admin
            or user.must_change_password
            or user.auth_version != token.auth_version
        ):
            raise unauthorized()
        return token, fde_mcp_context(db, token.workspace_id, user)

    def context(self, db: Session) -> PermissionContext:
        return self.binding(db)[1]

    def authorize_protocol(
        self, db: Session, operation: str, *, check_origin: bool = False
    ) -> PermissionContext:
        if check_origin:
            enforce_origin(self.request)
        token, context = self.binding(db, lock=True)
        db.add(audit_entry(token, operation, "allowed"))
        db.commit()
        return context

    def audit(self, db: Session, operation: str, allowed: bool) -> bool:
        token = self.token(db)
        event = audit_entry(token, operation, "allowed" if allowed else "denied")
        if digest := credential_hash(self.credentials):
            enterprise = db.scalar(select(McpToken).where(McpToken.token_hash == digest))
            if enterprise is not None:
                event.workspace_id = enterprise.workspace_id
                event.user_id = enterprise.bound_user_id
                event.mcp_token_id = enterprise.id
        db.add(event)
        db.commit()
        return allowed

    async def record(self, operation: str, allowed: bool) -> bool:
        async with db_session(self.request) as db:
            return await run_in_threadpool(self.audit, db, operation, allowed)

    def perform(self, db: Session, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        token, context = self.binding(db, lock=True)
        if name not in fde_tools.CATALOG:
            raise denied()
        form = fde_tools.CATALOG[name][0].model_validate(arguments)
        operation = call_operation(name)
        token_id = token.id
        # 可独立提交的原业务操作也有调用起点可追溯，日志只保存稳定动作名。
        db.add(audit_entry(token, operation, "started"))

        def authorize_write() -> None:
            self.binding(db, lock=True)

        def record_completed(batch_id: int) -> None:
            db.add(
                AuditLog(
                    workspace_id=context.workspace_id,
                    user_id=context.user_id,
                    fde_mcp_token_id=token_id,
                    action=f"mcp.fde.{operation}.allowed",
                    resource_id=batch_id,
                )
            )

        # 业务入口先取得其工作空间写锁，避免审计外键提前取得共享键锁。
        with db.no_autoflush:
            response = fde_tools.execute(
                self.request, db, context, token_id, name, form, authorize_write, record_completed
            )
        outcome = "partial" if response.get("failed") else "allowed"
        db.add(
            AuditLog(
                workspace_id=context.workspace_id,
                user_id=context.user_id,
                fde_mcp_token_id=token_id,
                action=f"mcp.fde.{operation}.{outcome}",
            )
        )
        try:
            db.commit()
        except SQLAlchemyError:
            if name != fde_tools.RAW_BATCH:
                raise
            db.rollback()
            # 文件批次已有同事务审计及可回查的请求键，汇总写入失败不丢掉这些回执。
            logger.warning("治理落仓汇总审计写入暂无法确认")
        return response


def protocol_error(error: HTTPException) -> types.ErrorData:
    if error.status_code == 401:
        return types.ErrorData(code=-32001, message=UNAUTHORIZED)
    return types.ErrorData(code=-32002, message=FORBIDDEN)


async def run_fde_protocol(
    reader: MemoryObjectReceiveStream[SessionMessage | Exception],
    writer: MemoryObjectSendStream[SessionMessage],
    local: FdeRequest | None = None,
) -> None:
    server: Server[dict[str, Any], Request] = Server("制造业 AI 知识中心 · 实施治理")

    async def action_for(request: object) -> FdeRequest:
        if local is not None:
            return local
        assert isinstance(request, Request)
        return FdeRequest(request, await bearer(request))

    async def authorize(action: FdeRequest, operation: str) -> None:
        try:
            async with db_session(action.request) as db:
                await run_in_threadpool(action.authorize_protocol, db, operation)
        except HTTPException as error:
            await action.record(operation, False)
            raise McpError(protocol_error(error)) from None

    async def list_tools(_request: types.ListToolsRequest) -> types.ServerResult:
        await authorize(await action_for(server.request_context.request), "list_tools")
        return types.ServerResult(types.ListToolsResult(tools=fde_tools.catalogue()))

    async def ping(_request: types.PingRequest) -> types.ServerResult:
        await authorize(await action_for(server.request_context.request), "ping")
        return types.ServerResult(types.EmptyResult())

    async def call_tool(call: types.CallToolRequest) -> types.ServerResult:
        action = await action_for(server.request_context.request)
        name = call.params.name
        operation = call_operation(name)
        try:
            async with db_session(action.request) as db:
                payload = await run_in_threadpool(
                    action.perform, db, name, call.params.arguments or {}
                )
            return tool_success(payload)
        except HTTPException as error:
            message = (
                protocol_error(error).message
                if error.status_code in {401, 403}
                else "业务资料、参数或状态不符合要求，请通过工作台核对"
            )
        except ValidationError:
            message = "调用参数格式不正确"
        except Exception as error:  # noqa: BLE001 - 业务失败不回显参数及凭据。
            logger.warning("治理调用失败 kind=%s", type(error).__name__)
            message = "暂时无法完成治理调用，请稍后重试"
        await action.record(operation, False)
        return failure(message)

    server.request_handlers.update(
        {
            types.ListToolsRequest: list_tools,
            types.PingRequest: ping,
            types.CallToolRequest: call_tool,
        }
    )
    send, receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)

    async def guard_messages() -> None:
        async with reader, send:
            async for envelope in reader:
                if not isinstance(envelope, SessionMessage):
                    if local is not None:
                        await local.record("message", False)
                    continue
                metadata = envelope.metadata
                action = await action_for(
                    metadata.request_context
                    if isinstance(metadata, ServerMessageMetadata)
                    else None
                )
                message = envelope.message.root
                operation = operation_for(message)
                try:
                    if operation in {"initialize", "message"}:
                        await authorize(action, operation)
                    else:
                        async with db_session(action.request) as db:
                            await run_in_threadpool(action.context, db)
                except (HTTPException, McpError) as error:
                    if isinstance(error, HTTPException):
                        await action.record(operation, False)
                        details = protocol_error(error)
                    else:
                        details = error.error
                    if isinstance(message, types.JSONRPCRequest):
                        response = types.JSONRPCError(jsonrpc="2.0", id=message.id, error=details)
                        await writer.send(SessionMessage(types.JSONRPCMessage(response)))
                    continue
                await send.send(envelope)

    async with writer, anyio.create_task_group() as tasks:
        tasks.start_soon(guard_messages)
        await server.run(receive, writer, server.create_initialization_options())
        tasks.cancel_scope.cancel()


def fde_protocol_router() -> APIRouter:
    return sse_router(
        "/mcp/fde",
        FdeRequest,
        lambda credentials: fde_digest(credentials) or credential_hash(credentials),
        run_fde_protocol,
        identify=operation_for,
        unauthorized=UNAUTHORIZED,
        forbidden=FORBIDDEN,
        message_limit=fde_tools.MAX_ENCODED_UPLOAD_BYTES + 128 * 1024,
    )


async def run_fde_stdio(app: FastAPI) -> None:
    sdk_private_logging()
    token = os.environ.get("MAKB_FDE_MCP_TOKEN")
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})
    credentials = (
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token) if token else None
    )
    action = FdeRequest(request, credentials)
    try:
        async with db_session(request) as db:
            await run_in_threadpool(action.authorize_protocol, db, "connect")
    except HTTPException:
        await action.record("connect", False)
        return
    async with stdio_server() as (reader, writer):
        await run_fde_protocol(reader, writer, action)
