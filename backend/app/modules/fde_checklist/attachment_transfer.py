from collections.abc import Callable

from app.core.policy import PermissionContext
from app.modules.fde_checklist.service import ARCHIVE_NAMESPACE, WorkspaceChecklist
from app.modules.knowledge.attachment_transfer import TransferAttachment, TransferInput, transfer


def transfer_archive_attachment(
    checklist: WorkspaceChecklist,
    context: PermissionContext,
    attachment_id: int,
    form: TransferInput,
    *,
    authorize: Callable[[], PermissionContext],
    check_transfer: Callable[[], None] | None = None,
    before_transfer: Callable[[], None] | None = None,
    expected_object_id: str | None = None,
) -> int:
    def lock_source() -> TransferAttachment:
        row = checklist.locked_attachment(attachment_id)
        return TransferAttachment(row.id, row.filename, row.object_id)

    def read_source(source: TransferAttachment) -> bytes:
        return checklist.storage.get(ARCHIVE_NAMESPACE, checklist.workspace_id, source.object_id)

    return transfer(
        checklist.db,
        checklist.storage,
        context,
        attachment_id,
        form,
        authorize=authorize,
        lock_source=lock_source,
        read_source=read_source,
        check_transfer=check_transfer,
        before_transfer=before_transfer,
        expected_object_id=expected_object_id,
    )
