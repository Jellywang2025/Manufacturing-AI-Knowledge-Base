from dataclasses import replace
from typing import Annotated, Self

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    background_web_context,
    bearer,
    get_permission_context,
    get_web_context,
    get_web_user,
    require_current_web_session,
)
from app.modules.system.models import User

Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


class WebAuthority(BaseModel):
    """保留原会话的授权边界。重新读取实际岗位权限，不持久化允许的操作。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    workspace_id: int
    user_id: int
    is_fde_admin: bool
    role_ids: tuple[int, ...]
    auth_version: int
    session_id: str | None = Field(repr=False)
    im_binding: tuple[int, int] | None = Field(repr=False)

    @classmethod
    def capture(cls, context: PermissionContext) -> Self:
        if context.credential_type != "web" or context.user_id is None or context.web_auth_version is None:
            raise HTTPException(403, "请使用有效的工作台身份")
        return cls(
            workspace_id=context.selected_workspace(), user_id=context.user_id,
            is_fde_admin=context.is_fde_admin, role_ids=context.role_ids,
            auth_version=context.web_auth_version, session_id=context.web_session_id,
            im_binding=context.im_binding,
        )

    def recheck(self, db: Session, *, lock_binding: bool = False) -> PermissionContext:
        current = background_web_context(
            db, self.workspace_id, self.user_id, auth_version=self.auth_version, role_limit=self.role_ids,
        )
        if current.is_fde_admin != self.is_fde_admin or (self.im_binding is not None and not self.session_id):
            raise HTTPException(403, "当前账号的授权身份已变化")
        current = replace(current, web_session_id=self.session_id, im_binding=self.im_binding)
        require_current_web_session(current, db.get(User, self.user_id), lock_binding=lock_binding)
        return current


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
