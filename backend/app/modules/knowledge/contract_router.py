from collections import defaultdict
from datetime import date
from functools import partial
from typing import Annotated, NotRequired, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import StringConstraints
from sqlalchemy import and_, false, or_, select
from sqlalchemy.orm import Session

from app.core.pagination import counted_page
from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    get_web_user,
    require_current_web_session,
)
from app.infra.db import Database
from app.modules.ingestion.quality_values import business_event_date
from app.modules.knowledge import service
from app.modules.knowledge.contract_list_queries import (
    contract_rows,
    contract_warehouse,
    logical_contract_number,
)
from app.modules.knowledge.contract_projection_service import (
    ContractEvidenceBinding,
    ContractRecord,
    automatic,
    contract_evidence_binding,
    contract_page_candidates,
    contract_projections,
    contract_records,
    link_number,
    link_view,
    lock_contract_confirmation,
    lock_mapping,
    original_contract,
    receivables_evidence_condition,
    require_contract_access,
    reviewable,
    verify_mapping,
)
from app.modules.knowledge.models import Document, Space, Status
from app.modules.knowledge.permissions import (
    MANAGE,
    READ,
    formal_document_condition,
    readable_documents,
)
from app.modules.knowledge.qa_material import lock_material
from app.modules.knowledge.qa_models import ContractLink
from app.modules.knowledge.review_models import FormalEvidence, RecognitionJob
from app.modules.knowledge.review_service import formal_evidence_query
from app.modules.knowledge.router import no_store
from app.modules.ontology.mapping_schemas import Draft
from app.modules.ontology.mapping_service import READ as MAPPING_READ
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
    lock_contract_confirmation(db, workspace)
    service.space_for(db, context, document.space_id, lock=True, operation=MANAGE)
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


def _contract_view(record: ContractRecord, documents: list[dict[str, object]]) -> dict[str, object]:
    return {
        "id": record.id,
        "contract_no": record.contract_no,
        "customer_name": record.customer_name,
        "source_batch_id": record.source_batch_id,
        "source_record_no": record.source_record_no,
        "signed_date": record.signed_date,
        "signed_business_date": business_event_date(record.signed_date),
        "contract_amount": record.contract_amount,
        "documents": documents,
    }


class AnalysisReference(TypedDict):
    document_id: int
    record_id: str
    document_version: str
    evidence_bindings: NotRequired[list[ContractEvidenceBinding]]


def _analysis_references(
    db: Session, context: PermissionContext, records: list[ContractRecord],
    *, document_ids: set[int] | None = None,
) -> list[AnalysisReference]:
    keys = reviewable(records)
    automatic_record = records[0] if len(records) == 1 else None
    automatic_link = (
        and_(ContractLink.record_id.is_(None), RecognitionJob.status == "READY")
        if automatic_record is not None else false()
    )
    query = (
        readable_documents(context)
        .outerjoin(ContractLink, ContractLink.document_id == Document.id)
        .outerjoin(RecognitionJob, RecognitionJob.document_id == Document.id)
        .where(
            formal_document_condition(),
            current_web_operation_condition(context, MAPPING_READ, all_company=True),
            or_(ContractLink.record_id.in_(keys), automatic_link),
        )
        .with_only_columns(Document.id, Document.version, ContractLink.record_id, RecognitionJob.pages)
        .order_by(Document.id)
    )
    if document_ids is not None:
        query = query.where(Document.id.in_(document_ids))
    references: list[AnalysisReference] = []
    for document_id, document_version, linked_id, pages in db.execute(query):
        if linked_id is None and automatic_record is not None:
            origin = original_contract(pages)
            if origin is not None and origin[0] == automatic_record.contract_no:
                match = automatic(records, origin[1])
                linked_id = match.id if match is not None else None
        if linked_id is not None and linked_id in keys and document_version:
            references.append({
                "document_id": document_id, "record_id": linked_id, "document_version": document_version,
            })
    return references


def _verified_analysis_references(
    db: Session, context: PermissionContext, records: list[ContractRecord],
) -> list[AnalysisReference]:
    document_ids = {item["document_id"] for item in _analysis_references(db, context, records)}
    if not document_ids:
        return []
    workspace = context.selected_workspace()
    by_space: dict[int, set[int]] = defaultdict(set)
    for document_id, space_id in db.execute(
        select(Document.id, Document.space_id)
        .join(Space, Space.id == Document.space_id)
        .where(Space.workspace_id == workspace, Document.id.in_(document_ids))
    ):
        by_space[space_id].add(document_id)
    # 与资料授权、空间成员和正式版次写入共用空间、文件锁；等待完成后重读。
    for space_id, ids in sorted(by_space.items()):
        lock_material(db, workspace, space_id, ids)
    locked_ids = {document_id for ids in by_space.values() for document_id in ids}
    references = _analysis_references(db, context, records, document_ids=locked_ids)
    by_document = {item["document_id"]: item for item in references}
    if by_document:
        evidence = (
            formal_evidence_query(context)
            .join(RecognitionJob, RecognitionJob.document_id == FormalEvidence.document_id)
            .where(
                RecognitionJob.status == "READY",
                FormalEvidence.document_id.in_(by_document),
                receivables_evidence_condition(),
            )
            .with_only_columns(FormalEvidence.document_id, FormalEvidence.id)
            .order_by(FormalEvidence.document_id, FormalEvidence.id)
        )
        for document_id, evidence_id in db.execute(evidence):
            reference = by_document[document_id]
            reference.setdefault("evidence_bindings", []).append(contract_evidence_binding(
                evidence_id, reference["record_id"], reference["document_version"],
            ))
    return references


@router.get("/contracts")
def list_contracts(
    request: Request,
    response: Response,
    context: MappingRead,
    db: Database,
    credentials: Bearer,
    contract_no: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    customer_name: Annotated[str | None, Query(min_length=1, max_length=160)] = None,
    source_batch_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
    signed_from: date | None = None,
    signed_to: date | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    record_id: Annotated[str | None, Query(min_length=1, max_length=705)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    analysis_receipt: bool = False,
) -> list[dict[str, object]]:
    try:
        result = _read_contracts(
            request, response, context, db, contract_no=contract_no, customer_name=customer_name,
            source_batch_id=source_batch_id, signed_from=signed_from, signed_to=signed_to,
            q=q, record_id=record_id, limit=limit, offset=offset, analysis_receipt=analysis_receipt,
        )
    except HTTPException:
        # 台账读权不足与请求过程中登录失效要用各自的状态码。
        get_web_user(request, db, credentials)
        raise
    if analysis_receipt:
        # 与注销、角色变更串行。人员锁排在工作空间、资料空间和文件锁之后。
        db.scalar(select(User.id).where(User.id == context.user_id).with_for_update(read=True))
    get_web_user(request, db, credentials)
    if analysis_receipt:
        require_contract_access(db, context)
    return result


def _read_contracts(
    request: Request, response: Response, context: PermissionContext, db: Session, *,
    contract_no: str | None, customer_name: str | None, source_batch_id: int | None,
    signed_from: date | None, signed_to: date | None, q: str | None, record_id: str | None,
    limit: int, offset: int, analysis_receipt: bool,
) -> list[dict[str, object]]:
    require_contract_access(db, context)
    if analysis_receipt and record_id is None:
        raise HTTPException(422, "分析核对需要精确合同记录", headers=service.NO_STORE)
    if signed_from is not None and signed_to is not None and signed_from > signed_to:
        raise HTTPException(422, "签约开始日期不能晚于结束日期", headers=service.NO_STORE)
    response.headers["X-Total-Count"] = "0"
    workspace = context.selected_workspace()
    lock_mapping(db, workspace)
    version = active_mapping(db, workspace)
    number = contract_no.strip() if contract_no is not None else None
    detail_number = link_number(record_id) if record_id is not None else None
    if version is None or number == "" or (
        record_id is not None and (detail_number is None or number not in (None, detail_number))
    ):
        return []
    draft = Draft.model_validate(version.public_draft)
    with contract_warehouse(request, db, workspace, draft) as warehouse:
        projected = contract_rows(
            warehouse, draft,
            exact=detail_number or number, number_search=q, batch_id=source_batch_id,
            customer_name=(customer_name or "").strip().casefold() or None,
            signed_from=signed_from, signed_to=signed_to,
        )
        if projected is None:
            return []
        visible = select(projected).where(
            current_web_operation_condition(context, MAPPING_READ, all_company=True),
        )
        projections = contract_projections(draft)
        candidates = None
        if detail_number is not None:
            # 复用合同号内原有的版本消歧，精确到原始行后才做 SQL 计数与分页。
            candidates = contract_page_candidates(db, warehouse, version, draft, {detail_number})
            target = next((raw for raw, entry in candidates[detail_number] if entry.id == record_id), None)
            if target is None:
                return []
            bindings = [
                index for index, (binding, fields) in enumerate(projections)
                if (binding.source.table_name, fields) == (target.table, target.columns)
            ]
            visible = visible.where(
                projected.c.batch == target.batch, projected.c.position == target.row_witness,
                projected.c.binding.in_(bindings),
            )
        page, total = counted_page(
            db, visible.subquery(), (("number", False), ("binding", False), ("batch", False), ("position", False)),
            limit=limit, offset=offset,
        )
        logical_page = [
            (logical_contract_number(row["number"]), row) for row in page
        ]
        if candidates is None:
            candidates = contract_page_candidates(
                db, warehouse, version, draft, {number for number, _ in logical_page},
            )
        indexed = {
            (number, raw.table, raw.columns, raw.batch, raw.row_witness): record
            for number, entries in candidates.items() for raw, record in entries
        }
        records = [
            indexed[(number, row["source_table"], projections[row["binding"]][1], row["batch"], row["position"])]
            for number, row in logical_page
        ]
        all_records = {
            number: [record for _, record in entries] for number, entries in candidates.items()
        }
    if analysis_receipt and records:
        if total != 1 or len(records) != 1:
            return []
        (selected,) = records
        same_number = all_records[selected.contract_no]
        if selected.source_record_no and sum(
            (entry.source_batch_id, entry.source_record_no) == (selected.source_batch_id, selected.source_record_no)
            for entry in same_number
        ) > 1:
            return []
        references = _verified_analysis_references(db, context, same_number)
        verify_mapping(db, workspace, version.id)
        response.headers["X-Total-Count"] = "1"
        return [{
            **_contract_view(selected, []),
            "analysis_receipt": {"mapping_version_id": version.id, "references": references},
        }]
    require_contract_access(db, context)
    verify_mapping(db, workspace, version.id)
    response.headers["X-Total-Count"] = str(total)
    if not records:
        return []
    eligible = readable_documents(context).where(formal_document_condition()).subquery()
    documents: dict[str, list[tuple[int, str, tuple[str, str] | None]]] = defaultdict(list)
    page_ids = {row.id for row in records}
    keys = page_ids.intersection(
        key for number in {row.contract_no for row in records} for key in reviewable(all_records[number])
    )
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
        if saved is None and status == "READY":
            found = original_contract(pages)
            if found is not None:
                record = automatic(all_records.get(found[0], []), found[1])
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
    return [_contract_view(record, links[record.id]) for record in records]
