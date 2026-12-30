from collections.abc import Callable
from time import perf_counter
from typing import Annotated

import anyio
from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session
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
from app.web_authority import Bearer

DENIED = "exploration.write.denied"
ASSET_CREATED = "exploration.asset.create"
ASSET_UPDATED = "exploration.asset.update"


async def read_operation[T](request: Request, deadline: float, operation: Callable[[Session], T]) -> T:
    # 持有连接的线程自行归还连接。断开等待时，尚未借到连接的线程不能继续读业务数据。
    def invoke(db: Session) -> T:
        with statement_budget(db, deadline):
            return operation(db)

    def postgres() -> T:
        with request.app.state.session_factory() as db:
            return invoke(db)

    with anyio.fail_after(max(0, deadline - perf_counter())):
        if request.app.state.sqlite_session_lock is None:
            return await anyio.to_thread.run_sync(postgres, abandon_on_cancel=True)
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
