from time import perf_counter
from typing import Annotated

from fastapi import Depends, HTTPException, Request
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


async def current_context(request: Request, credentials: Bearer) -> PermissionContext:
    # 入站身份事务和 SQLite 会话门闩均须在模型调用前释放。
    request.state.exploration_started = perf_counter()
    deadline = request.state.exploration_started + (3 if request.url.path.endswith("/plan") else ROUND_SECONDS)

    def authenticate(db):
        with statement_budget(db, deadline):
            return get_readonly_web_context(request, db, credentials)

    async with db_session(request) as db:
        try:
            return await run_in_threadpool(authenticate, db)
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
