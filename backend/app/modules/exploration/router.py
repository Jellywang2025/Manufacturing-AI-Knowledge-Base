from functools import partial

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.policy import PermissionContext
from app.decision_ports import fresh_actor
from app.infra.db import db_session
from app.modules.exploration.authority import DENIED, ExploreContext
from app.modules.exploration.planning import DRAFT, READ
from app.modules.exploration.reads import ROUND_SECONDS, TIMEOUT, expired, statement_budget
from app.modules.exploration.service import Complete, Exploration
from app.modules.system.audit import audit
from app.spec07_ports import DraftInput, ExploreInput, JsonObject
from app.web_authority import WebAuthority

router = APIRouter(prefix="/exploration", tags=["经营查证"])


def runtime(request: Request) -> Exploration:
    return request.app.state.exploration


def require(context: PermissionContext, permission: str) -> None:
    if context.is_fde_admin or not context.allows(permission):
        raise HTTPException(403, "当前账号缺少经营查证操作权限")


def finalize(db: Session, callback: Complete) -> JsonObject:
    result = callback(db)
    db.commit()
    return result


@router.post("/plan")
async def plan(
    request: Request, response: Response, context: ExploreContext, form: ExploreInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    require(context, READ)
    authority = WebAuthority.capture(context)
    return await runtime(request).plan(
        context, form, authority.recheck, deadline=request.state.exploration_started + 3,
    )


@router.post("/query")
async def query(
    request: Request, response: Response, context: ExploreContext, form: ExploreInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    require(context, READ)
    authority = WebAuthority.capture(context)
    deadline = request.state.exploration_started + ROUND_SECONDS
    callback = await runtime(request).prepare(context, form, recheck=authority.recheck, deadline=deadline)

    def release(db: Session) -> JsonObject:
        try:
            with statement_budget(db, deadline):
                return finalize(db, callback)
        except Exception as error:
            if not expired(error):
                raise
            db.rollback()
            return {"status": "timeout", "plan": [], "answer": TIMEOUT, "metrics": [],
                    "evidence": [], "limitations": [TIMEOUT], "follow_up": None, "draft": None}

    async with db_session(request) as db:
        return await run_in_threadpool(release, db)


@router.post("/drafts", status_code=201)
async def draft(
    request: Request, response: Response, context: ExploreContext, form: DraftInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    deadline = request.state.exploration_started + 1

    def write(db: Session, callback: Complete) -> JsonObject:
        try:
            with statement_budget(db, deadline):
                return finalize(db, callback)
        except DBAPIError as error:
            db.rollback()
            if expired(error):
                raise HTTPException(503, TIMEOUT) from None
            if not isinstance(error, IntegrityError) and getattr(error.orig, "sqlite_errorcode", 0) not in {5, 517}:
                raise
            raise HTTPException(409, "草稿正在处理，请重新核对状态") from None
        except TimeoutError:
            db.rollback()
            raise HTTPException(503, TIMEOUT) from None

    try:
        require(context, DRAFT)
        check = partial(fresh_actor, initial=context, permission=DRAFT, enterprise_only=True)
        callback = await runtime(request).prepare(context, form, recheck=check, deadline=deadline)
        async with db_session(request) as db:
            return await run_in_threadpool(write, db, callback)
    except HTTPException:
        def record(db: Session) -> None:
            audit(db, context.user_id, context.selected_workspace(), DENIED)
            db.commit()

        async with db_session(request) as db:
            await run_in_threadpool(record, db)
        raise
