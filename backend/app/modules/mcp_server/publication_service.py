from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, require_web_permission
from app.modules.knowledge.qa_material import lock_readers
from app.modules.mcp_server.models import Publication
from app.modules.mcp_server.readiness_service import evaluated_source, lock_publication_workspace
from app.modules.mcp_server.schemas import PUBLISH, PublicationInput
from app.modules.system.service import audit
from app.web_authority import current_web_authority

require_publisher = require_web_permission(PUBLISH)
NO_STORE = {"Cache-Control": "no-store"}


def stage_publication(
    form: PublicationInput,
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    workspace = context.selected_workspace()
    lock_readers(db, workspace, {context.user_id} if context.user_id is not None else set())
    lock_publication_workspace(db, workspace)
    context = require_publisher(current_web_authority(request, db, context, credentials))
    previous = db.get(Publication, workspace, populate_existing=True)
    was_enabled = previous.enabled if previous is not None else False
    was_published = None
    confirmed = None
    if form.published:
        with evaluated_source(request, db, context, write=True) as (gate, _, _):
            was_published = gate.published
            if gate.status == "red":
                detail = "、".join(reason.message for reason in gate.blockers)
                raise HTTPException(409, detail, headers=NO_STORE)
            if (
                gate.status == "yellow"
                or form.confirm_warnings
                or form.warning_revision is not None
            ):
                confirmed = gate.warning_revision
                if (
                    not form.confirm_warnings
                    or confirmed is None
                    or form.warning_revision != confirmed
                ):
                    raise HTTPException(
                        409, "请重新查看并确认当前数据缺口及调用限制", headers=NO_STORE
                    )
    context = require_publisher(current_web_authority(request, db, context, credentials))
    db.merge(
        Publication(workspace_id=workspace, enabled=form.published, confirmed_warnings=confirmed)
    )
    if was_enabled != form.published or was_published is False:
        event = "mcp.publication.enable" if form.published else "mcp.publication.disable"
        before = {"enabled": was_enabled}
        after = {"enabled": form.published}
        if was_enabled and was_published is not None:
            # 确认新缺口可使仍处于启用状态的服务恢复对外发布。
            before["published"] = was_published
            after["published"] = form.published
        audit(
            db,
            context.user_id,
            workspace,
            event,
            before=before,
            after=after,
        )
