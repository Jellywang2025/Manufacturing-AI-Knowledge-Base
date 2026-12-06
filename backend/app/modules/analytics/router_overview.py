from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import ValidationError

from app.core.policy import PermissionContext, require_web_permission
from app.infra.db import Database
from app.modules.analytics import supplement_service
from app.modules.analytics.models import OverviewPreference, OverviewSettings
from app.modules.analytics.overview_service import (
    build_overview,
    business_date,
    payments,
    preference,
    receivable_view,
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
from app.modules.analytics.supplement_service import AttachmentContent
from app.modules.analytics.warehouse import AnalyticsWarehouse, ContractRow
from app.modules.ingestion.quality_values import text_value
from app.modules.knowledge.contract_router import link_number, lock_mapping
from app.modules.ontology.ruling_sources import active_mapping, ruling_warehouse
from app.modules.system.schemas import Id
from app.modules.system.service import audit

router = APIRouter(prefix="/analysis/overview", tags=["经营预警"])
Read = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Configure = Annotated[PermissionContext, Depends(require_web_permission(SETTINGS))]
Supplement = Annotated[PermissionContext, Depends(require_web_permission(SUPPLEMENT))]
NO_STORE = {"Cache-Control": "no-store"}


@contextmanager
def source(
    request: Request,
    db: Database,
    context: PermissionContext,
    *,
    write: bool = False,
    day: date | None = None,
) -> Iterator[AnalyticsWarehouse | None]:
    workspace = context.selected_workspace()
    lock_mapping(db, workspace, write=write)
    mapping = active_mapping(db, workspace)
    if mapping is None:
        yield None
        return
    with ruling_warehouse(request, db, workspace) as warehouse:
        yield AnalyticsWarehouse(warehouse, context, mapping, day=day)


@router.get("")
def overview(request: Request, db: Database, context: Read, response: Response) -> Overview:
    response.headers.update(NO_STORE)
    with source(request, db, context) as warehouse:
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
    db.merge(OverviewSettings(workspace_id=workspace, warning_days=form.warning_days))
    audit(db, context.user_id, workspace, "analytics.overview.settings")
    db.commit()


def visible_record(
    db: Database, warehouse: AnalyticsWarehouse | None, record_id: str
) -> ContractRow:
    number = link_number(record_id)
    if number is not None and warehouse is not None:
        for row in warehouse.contracts(db, number):
            if row.id == record_id:
                return row
    raise HTTPException(404, "当前可查范围内没有这条合同记录", headers=NO_STORE)


def apply_supplement(
    record_id: str,
    request: Request,
    db: Database,
    context: PermissionContext,
    form: SupplementInput,
    files: list[AttachmentContent],
) -> None:
    if not context.allows(READ):
        raise HTTPException(403, "当前账号缺少经营预警查看权限", headers=NO_STORE)
    today = business_date()
    with source(request, db, context, write=True, day=today) as warehouse:
        contract = visible_record(db, warehouse, record_id)
        assert warehouse is not None
        if contract.signed_on is None:
            raise HTTPException(409, "请先核对合同签订日期", headers=NO_STORE)
        if not contract.unambiguous:
            raise HTTPException(409, "存在同号合同，请先核对合同台账", headers=NO_STORE)
        previous = next(
            iter(supplement_service.revisions_for(db, context, contract.settlement_key)), None
        )
        if previous is None:
            paid, _ = payments(warehouse, [contract], today)
            number = text_value(contract.values["contract_no"])
            current = receivable_view(
                contract, paid.get(number), None, today, warning_days(db, context), True
            )
            if current is None or not current.can_supplement:
                raise HTTPException(409, "当前合同无需补录结算依据", headers=NO_STORE)
        supplement_service.save_revision(
            db,
            context,
            request.app.state.storage_provider,
            contract.settlement_key,
            form,
            files,
            previous,
        )


@router.put("/receivables/{record_id}/supplement", status_code=204)
def supplement(
    record_id: str, request: Request, db: Database, context: Supplement, form: SupplementInput
) -> None:
    apply_supplement(record_id, request, db, context, form, [])


@router.post("/receivables/{record_id}/supplement", status_code=204)
def supplement_with_files(
    record_id: str,
    request: Request,
    db: Database,
    context: Supplement,
    basis: Annotated[str, Form(max_length=6500)],
    attachments: Annotated[list[UploadFile], File()],
) -> None:
    try:
        form = SupplementInput.model_validate_json(basis)
    except ValidationError:
        raise HTTPException(422, "请检查结算依据及情况说明") from None
    apply_supplement(
        record_id,
        request,
        db,
        context,
        form,
        supplement_service.read_uploads(attachments, len(form.attachment_ids)),
    )


@router.get("/receivables/{record_id}/supplement/history")
def supplement_history(
    record_id: str, request: Request, db: Database, context: Read, response: Response
) -> list[SupplementView]:
    response.headers.update(NO_STORE)
    with source(request, db, context, day=business_date()) as warehouse:
        contract = visible_record(db, warehouse, record_id)
        return supplement_service.history(db, context, contract.settlement_key)


@router.get("/receivables/{record_id}/supplement/attachments/{attachment_id}")
def supplement_attachment(
    record_id: str, attachment_id: Id, request: Request, db: Database, context: Read
) -> Response:
    with source(request, db, context, day=business_date()) as warehouse:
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
