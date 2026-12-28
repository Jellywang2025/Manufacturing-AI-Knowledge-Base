from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from app.core.policy import PermissionContext
from app.infra.db import Database
from app.modules.mcp_server.publication_service import require_publisher, stage_publication
from app.modules.mcp_server.readiness_service import (
    describe,
)
from app.modules.mcp_server.schemas import PublicationInput, Readiness
from app.web_authority import Bearer

router = APIRouter(prefix="/services/mcp", tags=["MCP 服务发布"])
Publisher = Annotated[PermissionContext, Depends(require_publisher)]
NO_STORE = {"Cache-Control": "no-store"}


@router.get("/readiness")
def readiness(
    request: Request, db: Database, context: Publisher, response: Response, credentials: Bearer,
) -> Readiness:
    response.headers.update(NO_STORE)
    return describe(request, db, context, credentials)


@router.put("/publication", status_code=204)
def publication(
    form: PublicationInput,
    request: Request,
    db: Database,
    context: Publisher,
    credentials: Bearer,
) -> None:
    stage_publication(form, request, db, context, credentials)
    db.commit()
