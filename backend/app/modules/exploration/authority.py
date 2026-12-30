from collections.abc import Callable
from threading import BoundedSemaphore
from time import perf_counter
from typing import Annotated

import anyio
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    get_readonly_web_context,
)
from app.infra.db import db_session
from app.modules.exploration.models import ExplorationAsset
from app.modules.exploration.planning import READ
from app.modules.exploration.reads import ROUND_SECONDS, TIMEOUT, expired, statement_budget
from app.modules.system.models import utc_now
from app.web_authority import Bearer

DENIED = "exploration.write.denied"
ASSET_CREATED = "exploration.asset.create"
ASSET_UPDATED = "exploration.asset.update"
_DATABASE_THREADS = BoundedSemaphore(5)


async def database_thread[T](deadline: float, operation: Callable[[], T]) -> T:
    def invoke() -> T:
        remaining = deadline - perf_counter()
        if remaining <= 0 or not _DATABASE_THREADS.acquire(timeout=remaining):
            raise TimeoutError(TIMEOUT)
        try:
            if perf_counter() >= deadline:
                raise TimeoutError(TIMEOUT)
            return operation()
        finally:
            _DATABASE_THREADS.release()

    # 取消等候不会释放仍在借连接或回滚中的线程配额。
    with anyio.fail_after(max(0, deadline - perf_counter())):
        return await anyio.to_thread.run_sync(invoke, abandon_on_cancel=True)


async def bounded_database[T](factory: sessionmaker[Session], deadline: float, operation: Callable[[Session], T]) -> T:
    # 线程负责归还自己的连接。借用超过截止时，statement_budget 会在执行首条业务 SQL 前拒绝。
    def invoke() -> T:
        with factory() as db, statement_budget(db, deadline):
            return operation(db)

    return await database_thread(deadline, invoke)


async def read_operation[T](request: Request, deadline: float, operation: Callable[[Session], T]) -> T:
    if request.app.state.sqlite_session_lock is None:
        return await bounded_database(request.app.state.session_factory, deadline, operation)

    def invoke(db: Session) -> T:
        with statement_budget(db, deadline):
            return operation(db)
    with anyio.fail_after(max(0, deadline - perf_counter())):
        async with db_session(request) as db:
            return await run_in_threadpool(invoke, db)


async def current_context(request: Request, credentials: Bearer) -> PermissionContext:
    # 入站身份事务和 SQLite 会话门闩均须在模型调用前释放。
    request.state.exploration_started = perf_counter()
    path = request.url.path.rstrip("/")
    if request.method in {"POST", "PUT"} and (path.endswith(("/drafts", "/assets", "/reauthorize")) or request.method == "PUT"):
        seconds = 1
    elif path.endswith("/plan"):
        seconds = 3
    else:
        seconds = ROUND_SECONDS
    deadline = request.state.exploration_deadline = request.state.exploration_started + seconds

    def authenticate(db: Session) -> PermissionContext:
        context = get_readonly_web_context(request, db, credentials)
        if credentials is None:
            raise HTTPException(401, "请使用有效的工作台会话")
        try:
            session = request.app.state.session_tokens.session(credentials.credentials)
        except ValueError:
            raise HTTPException(401, "请使用有效的工作台会话") from None
        if (session.identifier != context.web_session_id or session.user_id != context.user_id
                or session.version != context.web_auth_version or session.im_binding != context.im_binding):
            raise HTTPException(401, "当前登录会话已变化")
        request.state.exploration_session_expires_at = session.expires_at
        request.state.exploration_deadline = min(
            deadline, perf_counter() + (session.expires_at - utc_now()).total_seconds(),
        )
        return context

    try:
        return await read_operation(request, deadline, authenticate)
    except Exception as error:
        if expired(error):
            raise HTTPException(503, TIMEOUT) from None
        raise


ExploreContext = Annotated[PermissionContext, Depends(current_context)]


def asset_scope(context: PermissionContext):
    if context.is_fde_admin or not context.allows(READ):
        raise HTTPException(403, "当前账号没有经营查证权限")
    return (
        ExplorationAsset.workspace_id == context.selected_workspace(),
        ExplorationAsset.actor_id == context.user_id,
        current_web_operation_condition(context, READ),
    )
