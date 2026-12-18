from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_current_web_session
from app.modules.knowledge import service
from app.modules.knowledge.schemas import AccessInput
from app.modules.system.models import User


def stage_document_acl(
    document_id: int,
    form: AccessInput,
    context: PermissionContext,
    db: Session,
) -> None:
    document = service.editable_document(db, context, document_id)
    service.space_for(db, context, document.space_id, lock=True)
    user = db.get(User, context.user_id, populate_existing=True) if context.user_id else None
    require_current_web_session(context, user)
    document = service.editable_document(db, context, document_id, lock=True)
    service.update_acl(db, context, document, form)
