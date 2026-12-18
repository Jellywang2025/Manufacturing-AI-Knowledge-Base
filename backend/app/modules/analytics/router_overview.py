from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError

from app.core.policy import PermissionContext, bearer, require_web_permission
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
from app.modules.system.schemas import Id
from app.modules.system.service import audit

router = APIRouter(prefix="/analysis/overview", tags=["经营预警"])
Read = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Configure = Annotated[PermissionContext, Depends(require_web_permission(SETTINGS))]
Supplement = Annotated[PermissionContext, Depends(require_web_permission(SUPPLEMENT))]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
NO_STORE = {"Cache-Control": "no-store"}


@router.get("")
def overview(request: Request, db: Database, context: Read, response: Response) -> Overview:
    response.headers.update(NO_STORE)
    with overview_source(request, db, context) as warehouse:
        if warehouse is None:
            return Overview(
                priority=preference(db, context), warning_days=warning_days(db, context)
            )
        return build_overview(
            db, context, warehouse, today=business_date(), writable=context.allows(SUPPLEMENT)
        )


@router.put("/preference", status_code=204)
def update_preference(form: PreferenceInput, db: Database, context: Read) -> None:
    workspace = context.selected_workspace()
    if context.user_id is None:
        raise HTTPException(403, "请使用工作台账号")
    lock_mapping(db, workspace, write=True)
    db.merge(
        OverviewPreference(workspace_id=workspace, user_id=context.user_id, priority=form.priority)
    )
    db.commit()


@router.put("/settings", status_code=204)
def update_settings(form: SettingsInput, db: Database, context: Configure) -> None:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace, write=True)
    previous = warning_days(db, context)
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
    record_id: str, request: Request, db: Database, context: Read, response: Response
) -> list[SupplementView]:
    response.headers.update(NO_STORE)
    with overview_source(request, db, context, day=business_date()) as warehouse:
        contract = visible_record(db, warehouse, record_id)
        return supplement_service.history(db, context, contract.settlement_key)


@router.get("/receivables/{record_id}/supplement/attachments/{attachment_id}")
def supplement_attachment(
    record_id: str, attachment_id: Id, request: Request, db: Database, context: Read
) -> Response:
    with overview_source(request, db, context, day=business_date()) as warehouse:
        contract = visible_record(db, warehouse, record_id)
        revisions = supplement_service.revisions_for(db, context, contract.settlement_key)
        if not any(attachment_id in row.attachment_ids for row in revisions):
            raise HTTPException(404, "补录附件不存在", headers=NO_STORE)
        attachment = supplement_service.attachment_rows(
            db, context, contract.settlement_key, {attachment_id}
        ).get(attachment_id)
        if attachment is None:
            raise HTTPException(404, "补录附件不存在", headers=NO_STORE)
        try:
            content = request.app.state.storage_provider.get(
                supplement_service.NAMESPACE, context.selected_workspace(), attachment.object_key
            )
        except supplement_service.STORAGE_ERRORS:
            raise HTTPException(503, "暂时无法读取附件，请稍后重试", headers=NO_STORE) from None
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                **NO_STORE,
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(attachment.filename)}",
                "X-Content-Type-Options": "nosniff",
            },
        )
