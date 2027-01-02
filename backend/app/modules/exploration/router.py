from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.exploration.authority import ExploreContext, WriteContext, read_operation
from app.modules.exploration.planning import READ, SAVE
from app.modules.exploration.reads import TIMEOUT, commit_with_budget, expired, statement_budget
from app.modules.exploration.service import Complete, Exploration
from app.modules.exploration.source_review import ConfirmInput
from app.modules.ontology.locks import sqlite_contention
from app.spec07_ports import DraftInput, ExploreInput, JsonObject
from app.web_authority import WebAuthority

router = APIRouter(prefix="/exploration", tags=["经营查证"])


def runtime(request: Request) -> Exploration:
    return request.app.state.exploration


def require(context: PermissionContext, permission: str) -> None:
    if context.is_fde_admin or not context.allows(permission):
        raise HTTPException(403, "当前账号缺少经营查证操作权限")


def finalize(db: Session, callback: Complete, deadline: float) -> JsonObject:
    result = callback(db)
    commit_with_budget(db, deadline)
    return result


@router.post("/plan")
async def plan(
    request: Request, response: Response, context: ExploreContext, form: ExploreInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    require(context, READ)
    authority = WebAuthority.capture(context)
    return await runtime(request).plan(
        context, form, authority.recheck, deadline=request.state.exploration_deadline,
    )


@router.post("/query")
async def query(
    request: Request, response: Response, context: ExploreContext, form: ExploreInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    require(context, READ)
    authority = WebAuthority.capture(context)
    deadline = request.state.exploration_deadline
    callback = await runtime(request).prepare(context, form, recheck=authority.recheck, deadline=deadline)

    try:
        # 查证回调只核事实和权限；事务关闭即释放结果复核锁，无需提交业务变更。
        return await read_operation(request, deadline, callback)
    except Exception as error:
        if not expired(error):
            raise
        return {"status": "timeout", "plan": [], "answer": TIMEOUT, "metrics": [],
                "evidence": [], "limitations": [TIMEOUT], "follow_up": None, "draft": None}


@router.post("/confirmations", status_code=409)
async def confirm_source(context: WriteContext, form: ConfirmInput) -> None:
    """兼容旧客户端的请求格式。核权后直接拒绝，不读取原文或生成后续保存标识。"""
    require(context, READ)
    require(context, SAVE)
    raise HTTPException(409, "凭证归属确认暂未开放，原文仅供查阅")


@router.post("/drafts", status_code=201)
async def draft(
    request: Request, response: Response, context: WriteContext, form: DraftInput,
) -> JsonObject:
    response.headers["Cache-Control"] = "private, no-store"
    deadline = request.state.exploration_deadline

    def write(db: Session, callback: Complete) -> JsonObject:
        try:
            with statement_budget(db, deadline):
                return finalize(db, callback, deadline)
        except DBAPIError as error:
            db.rollback()
            if expired(error):
                raise HTTPException(503, TIMEOUT) from None
            if sqlite_contention(error):
                raise HTTPException(503, "存储繁忙，请稍后重试") from None
            raise
        except TimeoutError:
            db.rollback()
            raise HTTPException(503, TIMEOUT) from None

    try:
        check = WebAuthority.capture(context).recheck
        callback = await runtime(request).prepare(context, form, recheck=check, deadline=deadline)
        return await read_operation(request, deadline, lambda db: write(db, callback))
    except TimeoutError:
        raise HTTPException(503, TIMEOUT) from None
