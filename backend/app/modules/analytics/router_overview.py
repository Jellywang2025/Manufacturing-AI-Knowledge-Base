from typing import Annotated
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    require_current_web_session,
    require_fresh_web_authority,
    require_web_permission,
)
from app.infra.db import Database
from app.modules.analytics import supplement_service
from app.modules.analytics.models import OverviewPreference, OverviewSettings
from app.modules.analytics.overview_service import (
    build_overview,
    business_date,
    preference,
    warning_days,
)
from app.modules.analytics.schemas import (
    READ,
    SETTINGS,
    SUPPLEMENT,
    Overview,
    PreferenceInput,
    SettingsInput,
    SupplementInput,
    SupplementView,
)
from app.modules.analytics.supplement_service import overview_source, visible_record
from app.modules.knowledge.contract_projection_service import lock_mapping
from app.modules.system.models import User
from app.modules.system.schemas import Id
from app.modules.system.service import audit

router = APIRouter(prefix="/analysis/overview", tags=["经营预警"])
Read = Annotated[PermissionContext, Depends(require_web_permission(READ))]
require_configure = require_web_permission(SETTINGS)
Configure = Annotated[PermissionContext, Depends(require_configure)]
Supplement = Annotated[PermissionContext, Depends(require_web_permission(SUPPLEMENT))]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
NO_STORE = {"Cache-Control": "no-store"}


@router.get("")
def overview(
    request: Request, db: Database, context: Read, response: Response,
    receivable_id: Annotated[str | None, Query(min_length=1, max_length=705)] = None,
) -> Overview:
    response.headers.update(NO_STORE)
    with overview_source(request, db, context) as warehouse:
        if warehouse is None:
            return Overview(
                priority=preference(db, context), warning_days=warning_days(db, context)
            )
        return build_overview(
            db, context, warehouse, today=business_date(), writable=context.allows(SUPPLEMENT),
            receivable_id=receivable_id,
        )


@router.put("/preference", status_code=204)
def update_preference(form: PreferenceInput, db: Database, context: Read) -> None:
    workspace = context.selected_workspace()
    if context.user_id is None:
        raise HTTPException(403, "请使用工作台账号")
    lock_mapping(db, workspace, write=True)
    require_fresh_web_authority(db, context, READ)
    db.merge(
        OverviewPreference(workspace_id=workspace, user_id=context.user_id, priority=form.priority)
    )
    db.commit()


@router.put("/settings", status_code=204)
def update_settings(
    form: SettingsInput, db: Database, context: Configure, request: Request, credentials: Bearer,
) -> None:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace, write=True)
    actor = (
        db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
        if context.user_id is not None else None
    )
    require_current_web_session(context, actor, lock_binding=True)
    current = require_configure(get_permission_context(request, db, credentials))
    if current.selected_workspace() != workspace:
        raise HTTPException(403, "无权配置当前工作空间的预警")
    previous = warning_days(db, current)
    db.merge(OverviewSettings(workspace_id=workspace, warning_days=form.warning_days))
    audit(
        db, context.user_id, workspace, "analytics.overview.settings",
        before={"warning_days": previous}, after={"warning_days": form.warning_days},
    )
    db.commit()


@router.put("/receivables/{record_id}/supplement", status_code=204)
def supplement(
    record_id: str, request: Request, db: Database, context: Supplement, form: SupplementInput,
    credentials: Bearer,
) -> None:
    supplement_service.save_supplement(record_id, request, db, context, form, credentials)


@router.post("/receivables/{record_id}/supplement", status_code=204)
def supplement_with_files(
    record_id: str,
    request: Request,
    db: Database,
    context: Supplement,
    basis: Annotated[str, Form(max_length=6500)],
    attachments: Annotated[list[UploadFile], File()],
    credentials: Bearer,
) -> None:
    try:
        form = SupplementInput.model_validate_json(basis)
    except ValidationError:
        raise HTTPException(422, "请检查结算依据及情况说明") from None
    supplement_service.save_supplement(
        record_id,
        request,
        db,
        context,
        form,
        credentials,
        supplement_service.read_uploads(attachments, len(form.attachment_ids)),
    )


@router.get("/receivables/{record_id}/supplement/history")
def supplement_history(
    record_id: str, request: Request, db: Database, context: Read, response: Response,
    filters: Filters, page: ListPage,
    revision_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
) -> list[SupplementView]:
    response.headers.update(NO_STORE)
    with overview_source(request, db, context, day=business_date()) as warehouse:
        contract = visible_record(db, warehouse, record_id)
        return supplement_service.history(
            db, context, contract.settlement_key, filters, page, response, revision_id=revision_id,
        )


@router.get("/receivables/{record_id}/supplement/attachments/{attachment_id}")
def supplement_attachment(
    record_id: str, attachment_id: Id, request: Request, db: Database, context: Read,
    credentials: Bearer,
) -> Response:
    filename, content = supplement_service.read_supplement_attachment(
        record_id, attachment_id, request, db, context, credentials
    )
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            **NO_STORE,
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "X-Content-Type-Options": "nosniff",
        },
    )
