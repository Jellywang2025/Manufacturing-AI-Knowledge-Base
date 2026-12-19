from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    get_web_context,
    get_web_user,
    require_current_web_session,
)
from app.modules.system.models import User

Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def current_web_authority(
    request: Request,
    db: Session,
    initial: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> PermissionContext:
    # 先通过只接受 Web JWT 的入口，避免企业令牌触发认证审计提交。
    actor = get_web_user(request, db, credentials)
    require_current_web_session(initial, db.get(User, actor.id, populate_existing=True))
    current = get_web_context(get_permission_context(request, db, credentials))
    if current.user_id != initial.user_id or current.selected_workspace() != initial.selected_workspace():
        raise HTTPException(
            403, "当前账号无权访问所选工作空间",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )
    return current
