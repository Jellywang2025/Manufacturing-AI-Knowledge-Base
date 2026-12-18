from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.core.policy import (
    PermissionContext,
    bearer,
)
from app.infra.db import Database
from app.modules.mcp_server.publication_service import require_publisher, stage_publication
from app.modules.mcp_server.readiness_service import (
    describe,
)
from app.modules.mcp_server.schemas import PublicationInput, Readiness

router = APIRouter(prefix="/services/mcp", tags=["MCP 服务发布"])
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
    stage_publication(form, request, db, context, credentials)
    db.commit()
