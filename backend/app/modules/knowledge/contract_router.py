from collections import defaultdict
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import StringConstraints
from sqlalchemy import select

from app.core.policy import require_current_web_session
from app.infra.db import Database
from app.modules.knowledge import service
from app.modules.knowledge.contract_projection_service import (
    automatic,
    contract_records,
    link_number,
    link_view,
    lock_mapping,
    original_contract,
    require_contract_access,
    reviewable,
    verify_mapping,
)
from app.modules.knowledge.models import Document, Status
from app.modules.knowledge.permissions import (
    MANAGE,
    READ,
    formal_document_condition,
    readable_documents,
)
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.router import no_store
from app.modules.ontology.router_mapping import Read as MappingRead
from app.modules.ontology.ruling_sources import active_mapping, ruling_warehouse
from app.modules.system.models import User
from app.modules.system.schemas import Id, Input
from app.modules.system.service import audit
from app.web_authority import Bearer, current_web_authority

router = APIRouter(prefix="/knowledge", tags=["合同原件"], dependencies=[Depends(no_store)])


class LinkInput(Input):
    record_id: Annotated[str, StringConstraints(min_length=1, max_length=720)]


@router.get("/documents/{document_id}/contract-link")
def get_link(
    document_id: Id, request: Request, context: MappingRead, db: Database
) -> dict[str, str | None]:
    require_contract_access(db, context, document_permission=READ)
    document = service.readable_document(db, context, document_id)
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    version = active_mapping(db, workspace)
    record = None
    original = None
    selected = None
    if version is not None and document.version and document.status == Status.ACTIVE:
        selected = db.get(ContractLink, document_id)
        job = db.get(RecognitionJob, document_id)
        with ruling_warehouse(request, db, workspace) as warehouse:
            if selected is not None and (number := link_number(selected.record_id)):
                records = contract_records(db, warehouse, version, number)
                record = reviewable(records).get(selected.record_id)
            elif job and job.status == "READY" and (found := original_contract(job.pages)):
                original = found
                record = automatic(contract_records(db, warehouse, version, found[0]), found[1])
    require_contract_access(db, context, document_permission=READ)
    final = service.readable_document(db, context, document_id)
    if not final.version or final.status != Status.ACTIVE:
        return link_view(None)
    if version is not None:
        verify_mapping(db, workspace, version.id)
    if record is not None:
        latest = db.get(ContractLink, document_id, populate_existing=True)
        if selected is not None:
            if latest is None or latest.record_id != record.id:
                return link_view(None)
        else:
            job = db.get(RecognitionJob, document_id, populate_existing=True)
            if (
                latest
                or not job
                or job.status != "READY"
                or original_contract(job.pages) != original
            ):
                return link_view(None)
    return link_view(record)


@router.put("/documents/{document_id}/contract-link")
def set_link(
    document_id: Id, form: LinkInput, request: Request, context: MappingRead, db: Database,
    credentials: Bearer,
) -> dict[str, str | None]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    require_contract_access(db, context, document_permission=MANAGE)
    document = service.readable_document(db, context, document_id)
    workspace = context.selected_workspace()
    # 资料写入在空间锁内写审计外键，先占工作空间锁会与这些写入形成反向等待。
    service.space_for(db, context, document.space_id, lock=True, operation=MANAGE)
    lock_mapping(db, workspace, write=True)
    document = service.editable_document(db, context, document_id, lock=True)
    current = authorize()
    require_contract_access(db, current, document_permission=MANAGE)
    version = active_mapping(db, workspace)
    number = link_number(form.record_id)
    selected = None
    if version is not None and number and document.version and document.status == Status.ACTIVE:
        with ruling_warehouse(request, db, workspace) as warehouse:
            records = contract_records(db, warehouse, version, number)
            selected = reviewable(records).get(form.record_id)
    user = (
        db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
        if context.user_id is not None else None
    )
    require_current_web_session(context, user)
    current = authorize()
    require_contract_access(db, current, document_permission=MANAGE)
    service.readable_document(db, current, document_id)
    if selected is None:
        raise HTTPException(
            422, "请重新查询本企业生效台账，并选择可核对区分的合同记录", headers=service.NO_STORE
        )
    link = db.get(ContractLink, document_id)
    authorize()
    previous = link.record_id.rpartition(".")[2] if link is not None else None
    if link is None:
        db.add(ContractLink(document_id=document_id, record_id=form.record_id))
    elif link.record_id == form.record_id:
        return link_view(selected)
    else:
        link.record_id = form.record_id
    audit(
        db, context.user_id, workspace, "knowledge.contract.confirm", document_id,
        before={"document_id": document_id, "review_id": previous},
        after={"document_id": document_id, "review_id": form.record_id.rpartition(".")[2]},
    )
    db.commit()
    return link_view(selected)


@router.get("/contracts")
def list_contracts(
    request: Request,
    context: MappingRead,
    db: Database,
    contract_no: Annotated[str, Query(min_length=1, max_length=120)],
) -> list[dict[str, object]]:
    require_contract_access(db, context)
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    version = active_mapping(db, workspace)
    if version is None or not (number := contract_no.strip()):
        return []
    with ruling_warehouse(request, db, workspace) as warehouse:
        records = contract_records(db, warehouse, version, number)
    if not records:
        return []
    eligible = readable_documents(context).where(formal_document_condition()).subquery()
    documents: dict[str, list[tuple[int, str, tuple[str, str] | None]]] = defaultdict(list)
    keys = reviewable(records)
    for document_id, filename, saved, status, pages in db.execute(
        select(
            eligible.c.id,
            eligible.c.filename,
            ContractLink.record_id,
            RecognitionJob.status,
            RecognitionJob.pages,
        )
        .outerjoin(ContractLink, ContractLink.document_id == eligible.c.id)
        .outerjoin(RecognitionJob, RecognitionJob.document_id == eligible.c.id)
        .order_by(eligible.c.id)
    ):
        found = None
        match = saved
        if saved is None and status == "READY" and len(records) == 1:
            found = original_contract(pages)
            if found is not None and found[0] == number:
                record = automatic(records, found[1])
                match = record.id if record is not None else None
        if match is not None and match in keys:
            documents[match].append((document_id, filename, found))
    require_contract_access(db, context)
    verify_mapping(db, workspace, version.id)
    current = {
        document_id: (saved, status, pages)
        for document_id, saved, status, pages in db.execute(
            readable_documents(context)
            .outerjoin(ContractLink, ContractLink.document_id == Document.id)
            .outerjoin(RecognitionJob, RecognitionJob.document_id == Document.id)
            .where(
                formal_document_condition(),
                Document.id.in_({doc_id for group in documents.values() for doc_id, _, _ in group}),
            )
            .with_only_columns(
                Document.id, ContractLink.record_id, RecognitionJob.status, RecognitionJob.pages
            )
        )
    }
    links: dict[str, list[dict[str, object]]] = defaultdict(list)
    for key, entries in documents.items():
        for doc_id, filename, origin in entries:
            if doc_id not in current:
                continue
            saved, status, pages = current[doc_id]
            valid = (
                saved == key
                if origin is None
                else saved is None and status == "READY" and original_contract(pages) == origin
            )
            if valid:
                links[key].append(
                    {
                        "id": doc_id,
                        "filename": filename,
                        "preview_url": f"/api/v1/knowledge/documents/{doc_id}/preview?page=1",
                    }
                )
    return [
        {
            "id": record.id,
            "contract_no": record.contract_no,
            "customer_name": record.customer_name,
            "source_batch_id": record.source_batch_id,
            "source_record_no": record.source_record_no,
            "signed_date": record.signed_date,
            "contract_amount": record.contract_amount,
            "documents": links[record.id],
        }
        for record in records
    ]
