from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from app.core.policy import PermissionContext, require_fde_admin
from app.infra.db import Database
from app.modules.sandbox.service import Sandbox, SandboxInput, create_workspace

router = APIRouter(prefix="/workspaces/sandbox", tags=["FDE 实景工作空间"])
Admin = Annotated[PermissionContext, Depends(require_fde_admin)]


@router.post("/otc", response_model=Sandbox, status_code=201)
def create_otc(
    form: SandboxInput, request: Request, response: Response, context: Admin, db: Database,
) -> Sandbox:
    response.headers["Cache-Control"] = "no-store"
    try:
        return create_workspace(
            db, context, request.app.state.storage_provider, form, request.app.state.workspace_created_hooks,
        )
    except (HTTPError, OSError, S3Error):
        raise HTTPException(503, "暂时无法准备华兴演示原件，请稍后重试") from None
