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
    require_fde_admin,
)
from app.modules.knowledge.permissions import UPLOAD
from app.modules.knowledge.service import NO_STORE

Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


def current_upload_authority(
    request: Request,
    db: Session,
    initial: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    admin: bool = False,
) -> PermissionContext:
    # 先通过只接受 Web JWT 的入口，避免企业令牌触发认证审计提交。
    get_web_user(request, db, credentials)
    current = get_web_context(get_permission_context(request, db, credentials))
    if current.user_id != initial.user_id or current.selected_workspace() != initial.selected_workspace():
        raise HTTPException(403, "当前账号无权访问所选工作空间", headers=NO_STORE)
    if admin:
        return require_fde_admin(current)
    if not current.allows(UPLOAD):
        raise HTTPException(404, "资料空间不存在或无权访问", headers=NO_STORE)
    return current
