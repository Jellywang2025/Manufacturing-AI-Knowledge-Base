from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.knowledge import service
from app.modules.knowledge.schemas import AccessInput


def stage_document_acl(
    document_id: int, form: AccessInput, context: PermissionContext, db: Session,
) -> None:
    document = service.editable_document(db, context, document_id)
    service.space_for(db, context, document.space_id, lock=True)
    document = service.editable_document(db, context, document_id, lock=True)
    service.update_acl(db, context, document, form)
