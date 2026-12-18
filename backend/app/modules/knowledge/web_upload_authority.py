from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_fde_admin
from app.modules.knowledge.permissions import UPLOAD
from app.modules.knowledge.service import NO_STORE
from app.web_authority import current_web_authority


def current_upload_authority(
    request: Request,
    db: Session,
    initial: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    admin: bool = False,
) -> PermissionContext:
    current = current_web_authority(request, db, initial, credentials)
    if admin:
        return require_fde_admin(current)
    if not current.allows(UPLOAD):
        raise HTTPException(404, "资料空间不存在或无权访问", headers=NO_STORE)
    return current
