from collections.abc import Callable

from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_current_web_session
from app.modules.knowledge import service
from app.modules.knowledge.permissions import MANAGE
from app.modules.knowledge.schemas import AccessInput
from app.modules.system.models import User


def stage_document_acl(
    document_id: int,
    form: AccessInput,
    context: PermissionContext,
    db: Session,
    *,
    authorize: Callable[[], PermissionContext],
) -> None:
    document = service.editable_document(db, context, document_id)
    service.space_for(db, context, document.space_id, lock=True)
    user = db.get(User, context.user_id, populate_existing=True) if context.user_id else None
    require_current_web_session(context, user)
    document = service.editable_document(db, context, document_id, lock=True)
    authorize()
    service.update_acl(db, context, document, form)
    # 先由 ACL 更新按顺序取得关联账号锁，最后复核会话和资料空间权限。
    with db.no_autoflush:
        user = (
            db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
            if context.user_id is not None else None
        )
        require_current_web_session(context, user, lock_binding=True)
        current = authorize()
        service.space_for(db, current, document.space_id, operation=MANAGE)
