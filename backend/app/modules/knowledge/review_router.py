from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from app.infra.db import Database
from app.infra.model_gateway import ModelGateway
from app.modules.knowledge import preview, recognition_queue, review_service, service
from app.modules.knowledge.permissions import MANAGE, current_operation_condition
from app.modules.knowledge.recognition import OcrProvider, OfflineOcr
from app.modules.knowledge.review_extraction import Fact
from app.modules.knowledge.review_models import RecognitionJob, ReviewFact
from app.modules.knowledge.review_types import (
    BatchDecision,
    RecognitionInput,
    RecognitionPage,
    VisualInput,
)
from app.modules.knowledge.router import Read, no_store, original
from app.modules.knowledge.table_review import document_tables
from app.modules.system.models import User
from app.modules.system.schemas import Id

router = APIRouter(prefix="/knowledge", tags=["资料复核"], dependencies=[Depends(no_store)])


@router.get("/documents/{document_id}/recognition")
def recognition(document_id: Id, context: Read, db: Database) -> dict[str, Any]:
    service.readable_document(db, context, document_id)
    job = db.get(RecognitionJob, document_id)
    if job is None:
        return {"status": "UNPROCESSED", "pages": [], "tables": []}
    pages = [RecognitionPage.model_validate(page) for page in job.pages]
    facts = [
        Fact.model_validate(row.data)
        for row in db.scalars(review_service.facts_query(document_id).where(ReviewFact.active))
    ]
    tables = document_tables(pages, facts)
    service.readable_document(db, context, document_id)
    return {"status": job.status, "pages": job.pages, "tables": tables, "error": job.error}


@router.post("/documents/{document_id}/recognition", status_code=202)
def request_recognition(
    document_id: Id,
    form: RecognitionInput,
    context: Read,
    db: Database,
) -> dict[str, str]:
    review_service.writable_document(db, context, document_id)
    job = recognition_queue.enqueue(db, document_id, force=form.force_ocr)
    db.commit()
    return {"status": job.status}


@router.post("/documents/{document_id}/recognition/visual-review")
def visual_review(
    document_id: Id,
    form: VisualInput,
    context: Read,
    db: Database,
    request: Request,
) -> dict[str, Any]:
    document = review_service.writable_document(db, context, document_id, lock=False)
    if form.engine == "CLOUD":
        raise HTTPException(403, "离线识别禁止调用云端视觉服务", headers=service.NO_STORE)
    data = original(request, context, document)
    provider = cast(OfflineOcr | OcrProvider, request.app.state.ocr_provider)
    if not isinstance(provider, OfflineOcr):
        suggestions = provider.recognize_page(data, form.page_no, engine="LOCAL_VISION")
    else:
        gateway: ModelGateway = request.app.state.model_gateway
        viewer = service.actor_id(context)
        name = db.scalar(select(User.username).where(User.id == viewer))
        raster, _, _ = preview.render_page(
            data,
            document.media_type,
            form.page_no,
            None if document.allow_download else (viewer, name),
            max_edge=1152,
        )
        try:
            suggestions = gateway.local_visual_hints(raster)
        except ValueError as error:
            raise HTTPException(503, str(error), headers=service.NO_STORE) from None
    review_service.writable_document(db, context, document_id, lock=False)
    return {"page_no": form.page_no, "suggestions": suggestions}


@router.get("/spaces/{space_id}/review-items")
def queue(space_id: Id, context: Read, db: Database) -> list[dict[str, Any]]:
    return review_service.review_queue(db, context, space_id)


@router.get("/documents/{document_id}/review-items/{item_id}")
def item(document_id: Id, item_id: Id, context: Read, db: Database) -> dict[str, Any]:
    service.readable_document(db, context, document_id)
    row = db.scalar(
        review_service.facts_query(document_id).where(ReviewFact.id == item_id, ReviewFact.active)
    )
    if row is None:
        raise service.unavailable()
    can_review = bool(db.scalar(select(current_operation_condition(context, MANAGE))))
    document = service.readable_document(db, context, document_id)
    return review_service.item_view(row, document, can_review=can_review)


@router.post("/documents/{document_id}/review-decisions", status_code=204)
def decisions(document_id: Id, form: BatchDecision, context: Read, db: Database) -> None:
    review_service.apply_decisions(db, context, document_id, form.items)


@router.get("/documents/{document_id}/formal-evidence")
def evidence(document_id: Id, context: Read, db: Database) -> list[dict[str, Any]]:
    return review_service.current_evidence(db, context, document_id)


@router.get("/documents/{document_id}/formal-evidence/{evidence_id}")
def evidence_reference(
    document_id: Id, evidence_id: Id, context: Read, db: Database
) -> dict[str, Any]:
    return review_service.reference(db, context, document_id, evidence_id)


@router.get("/documents/{document_id}/calibration-logs")
def logs(document_id: Id, context: Read, db: Database) -> list[dict[str, Any]]:
    service.readable_document(db, context, document_id)
    entries = review_service.calibration_logs(db, document_id)
    service.readable_document(db, context, document_id)
    return entries
