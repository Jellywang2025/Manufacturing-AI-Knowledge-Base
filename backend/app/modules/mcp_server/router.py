from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    require_web_permission,
)
from app.infra.db import Database
from app.modules.knowledge.qa_material import lock_readers
from app.modules.mcp_server.models import Publication
from app.modules.mcp_server.readiness_service import (
    describe,
    evaluated_source,
    lock_publication_workspace,
)
from app.modules.mcp_server.schemas import PUBLISH, PublicationInput, Readiness
from app.modules.system.service import audit

router = APIRouter(prefix="/services/mcp", tags=["MCP 服务发布"])
require_publisher = require_web_permission(PUBLISH)
Publisher = Annotated[PermissionContext, Depends(require_publisher)]
NO_STORE = {"Cache-Control": "no-store"}


@router.get("/readiness")
def readiness(request: Request, db: Database, context: Publisher, response: Response) -> Readiness:
    response.headers.update(NO_STORE)
    return describe(request, db, context)


@router.put("/publication", status_code=204)
def publication(
    form: PublicationInput,
    request: Request,
    db: Database,
    context: Publisher,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    workspace = context.selected_workspace()
    lock_readers(db, workspace, {context.user_id} if context.user_id is not None else set())
    lock_publication_workspace(db, workspace)
    context = require_publisher(get_permission_context(request, db, credentials))
    confirmed = None
    if form.published:
        with evaluated_source(request, db, context, write=True) as (gate, _, _):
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
    db.merge(
        Publication(workspace_id=workspace, enabled=form.published, confirmed_warnings=confirmed)
    )
    event = "mcp.publication.enable" if form.published else "mcp.publication.disable"
    audit(db, context.user_id, workspace, event)
    db.commit()
