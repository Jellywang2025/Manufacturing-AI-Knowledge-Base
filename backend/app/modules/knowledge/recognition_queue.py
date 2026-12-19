from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from itertools import islice
from logging import getLogger
from typing import cast

from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.infra.minio_client import StorageProvider
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.infra.worker_queue import Claim, Queue, Task, finish, ticks
from app.infra.worker_queue import enqueue as enqueue_task
from app.modules.knowledge.models import Document, Space, SpaceMember
from app.modules.knowledge.ocr_release import DESCRIPTION_FIELDS
from app.modules.knowledge.office_parser import MIME_TYPES, office_pages
from app.modules.knowledge.qa_material import (
    MODEL_BATCH,
    eligible_for_index,
    lock_material,
    lock_readers,
    recognized_material,
    store_vectors,
)
from app.modules.knowledge.recognition import (
    OcrChildError,
    OcrProvider,
    OfflineOcr,
    RecognitionError,
    recognize,
)
from app.modules.knowledge.review_extraction import critical_field, extract
from app.modules.knowledge.review_models import RecognitionJob, ReviewFact
from app.modules.knowledge.review_service import publish_scan
from app.modules.knowledge.review_types import RecognitionPage
from app.modules.knowledge.service import NAMESPACE
from app.modules.system.models import utc_now
from app.modules.system.service import effective_model

logger = getLogger(__name__)


def recognition_snapshot(db: Session, document_id: int) -> tuple[RecognitionJob, Task | None] | None:
    row = db.execute(
        select(RecognitionJob, Task)
        .outerjoin(Task, Task.id == RecognitionJob.worker_task_id)
        .where(RecognitionJob.document_id == document_id)
    ).one_or_none()
    return (row[0], row[1]) if row is not None else None


def recognition_state(job: RecognitionJob, task: Task | None) -> tuple[str, int, int]:
    status = job.status
    if task is not None:
        if task.state == "QUEUED":
            return "QUEUED", 0, 0
        if task.state == "RUNNING":
            now = ticks(utc_now())
            if task.lease_until is None or task.lease_until <= now:
                return "QUEUED", 0, 0
            if job.progress_attempt != task.attempt:
                return "PROCESSING", 0, 0
            status = "PROCESSING"
        elif task.state in {"DEAD_LETTER", "FAILED", "CANCELLED"}:
            status = task.state
    if status == "READY" and job.total_pages == 0:
        # 旧记录无进度列，完成页数从保留的页快照读取。
        return status, len(job.pages), len(job.pages)
    return status, job.current_page, job.total_pages


def status(db: Session, job: RecognitionJob) -> str:
    task = db.get(Task, job.worker_task_id) if job.worker_task_id is not None else None
    return recognition_state(job, task)[0]


def enqueue(db: Session, workspace_id: int, document_id: int, *, force: bool) -> RecognitionJob:
    job = db.get(RecognitionJob, document_id)
    if job is None:
        job = RecognitionJob(document_id=document_id, status="QUEUED", force_ocr=force, pages=[])
        db.add(job)
    elif status(db, job) in {"QUEUED", "PROCESSING"} and (not force or job.force_ocr):
        return job
    job.worker_task_id = enqueue_task(db, workspace_id, "recognize", {"document_id": document_id})
    job.status = "QUEUED"
    job.force_ocr = force
    job.error = None
    job.current_page = job.total_pages = job.progress_attempt = 0
    return job


def index_recognized_pages(
    app: FastAPI,
    factory: sessionmaker[Session],
    document: Document,
    workspace_id: int,
    pages: list[RecognitionPage],
    *,
    queue: Queue | None = None,
    claim: Claim | None = None,
) -> None:
    gateway: ModelGateway = app.state.model_gateway
    cipher = app.state.credential_cipher
    published = [page.model_dump(mode="json") for page in pages]

    def is_current(db: Session) -> bool:
        job = db.get(RecognitionJob, document.id, populate_existing=True)
        return bool(
            job
            and (
                claim is None
                or job.worker_task_id == claim.payload["recognition_id"]
                and queue is not None and queue.owned(db, claim) is not None
            )
            and job.status == "READY"
            and job.pages == published
            and eligible_for_index(db, document, workspace_id)
            and db.scalar(
                select(ReviewFact.id).where(ReviewFact.document_id == document.id).limit(1)
            )
            is None
        )

    def lock_current(db: Session) -> None:
        lock_material(db, workspace_id, document.space_id, {document.id})
        lock_readers(
            db,
            workspace_id,
            select(SpaceMember.user_id).where(SpaceMember.space_id == document.space_id),
        )

    @contextmanager
    def outbound(config: ModelConfig) -> Iterator[None]:
        with factory() as db:
            lock_current(db)
            if effective_model(db, workspace_id, cipher, gateway)[0] != config or not is_current(
                db
            ):
                raise ModelUnavailable()
        yield

    try:
        with factory() as db:
            config, _ = effective_model(db, workspace_id, cipher, gateway)
            if not gateway.available(config.embedding_override or config) or not is_current(db):
                return
        revision = gateway.embedding_revision(config)
        chunks = list(
            islice(recognized_material(document.id, document.filename, pages), MODEL_BATCH)
        )
        if not chunks:
            return
        # 最多预生成一批，后续切片按发问者权限惰性补齐，避免长期占用识别槽。
        vectors = gateway.embeddings(
            config, [item.text for item in chunks], authorize=partial(outbound, config)
        )
        with factory() as db:
            lock_current(db)
            if effective_model(db, workspace_id, cipher, gateway)[0] == config and is_current(db):
                store_vectors(
                    db,
                    (
                        (item.digest(revision), item, vector)
                        for item, vector in zip(chunks, vectors, strict=True)
                    ),
                )
                db.commit()
    except (HTTPException, ModelUnavailable, SQLAlchemyError):
        # 接入或索引故障不影响识别、原文查阅与复核，问答会按当前身份重建缺少的向量。
        logger.info("资料问答向量暂未预生成 document_id=%d", document.id)


class StaleRecognition(Exception):
    pass


def recognition_progress(
    queue: Queue, claim: Claim, document_id: int, completed: int, total: int,
) -> None:
    with queue.factory.begin() as db:
        document = db.scalar(select(Document.id).join(Space).where(
            Document.id == document_id, Space.workspace_id == claim.workspace_id,
            Document.deleted_at.is_(None), Document.superseded_by_id.is_(None),
        ).with_for_update(of=Document))
        task = queue.owned(db, claim)
        if task is None:
            raise StaleRecognition()
        job = db.get(RecognitionJob, document_id)
        if document is not None and job is not None and job.worker_task_id == claim.id:
            job.current_page, job.total_pages = completed, total
            job.progress_attempt = task.attempt
            return
        finish(task, "CANCELLED")
    raise StaleRecognition()


def execute_recognition(app: FastAPI, queue: Queue, claim: Claim) -> None:
    document_id = int(claim.payload["document_id"])
    workspace = claim.workspace_id
    factory = queue.factory
    with factory() as db:
        document = db.scalar(
            select(Document).join(Space).where(
                Document.id == document_id, Space.workspace_id == workspace,
            )
        )
        job = db.get(RecognitionJob, document_id)
        if document is None or job is None or job.worker_task_id != claim.id:
            db.rollback()
            queue.succeed(claim)
            return
        object_key, version, space_id, force, media_type = (
            document.object_key, document.version, document.space_id, job.force_ocr,
            document.media_type,
        )
    storage: StorageProvider = app.state.storage_provider
    provider = cast(OcrProvider | OfflineOcr, app.state.ocr_provider)
    try:
        progress = partial(recognition_progress, queue, claim, document_id)
        progress(0, 0)
        original = storage.get(NAMESPACE, workspace, object_key)
        if media_type in MIME_TYPES.values():
            pages, facts = office_pages(original, media_type), []
        else:
            pages = recognize(original, force, provider, on_progress=progress)
            facts = extract(pages)
    except StaleRecognition:
        return
    except OcrChildError as failure:
        queue.fail(claim, failure.diagnostic, retryable=True)
        return
    except RecognitionError as failure:
        error = str(failure)
        pages, facts = [], []
    except Exception as failure:  # noqa: BLE001 - 隔离原生引擎和对象存储故障
        logger.warning("资料识别失败 document_id=%d kind=%s", document_id, type(failure).__name__)
        error = "原件读取或识别失败，请检查存储和识别环境后重试"
        pages, facts = [], []
    else:
        error = None
    with factory.begin() as db:
        lock_material(db, workspace, space_id, set())
        document = db.scalar(
            select(Document).join(Space).where(
                Document.id == document_id, Document.space_id == space_id,
                Space.workspace_id == workspace, Document.object_key == object_key,
                Document.version == version, Document.deleted_at.is_(None),
                Document.superseded_by_id.is_(None),
            ).with_for_update(of=Document)
        )
        task = queue.owned(db, claim)
        if task is None:
            return
        job = db.get(RecognitionJob, document_id)
        if document is None or job is None or job.worker_task_id != claim.id:
            finish(task, "CANCELLED")
            return
        if error is not None:
            job.status, job.error = "FAILED", error
            finish(task, "FAILED", error)
            return
        publish_scan(db, document, facts, rescan=bool(job.pages))
        job.pages = [page.model_dump(mode="json") for page in pages]
        job.status, job.error = "READY", None
        job.current_page = job.total_pages = len(pages)
        job.critical_pending = sum(
            item.status == "PENDING" and critical_field(item.field) for item in facts
        )
        job.noncritical_released = sum(
            item.status == "READY" and item.field in DESCRIPTION_FIELDS for item in facts
        )
        enqueue_task(db, workspace, "index_recognition", {
            "document_id": document_id, "recognition_id": claim.id,
        })
        finish(task, "SUCCEEDED")


def execute_index(app: FastAPI, queue: Queue, claim: Claim) -> None:
    with queue.factory() as db:
        document_id = int(claim.payload["document_id"])
        document = db.scalar(select(Document).join(Space).where(
            Document.id == document_id, Space.workspace_id == claim.workspace_id,
        ))
        job = db.get(RecognitionJob, document_id)
        current = (
            document is not None and job is not None and job.status == "READY"
            and job.worker_task_id == claim.payload["recognition_id"]
        )
        pages = [RecognitionPage.model_validate(page) for page in job.pages] if current and job else []
    if document is not None and pages:
        index_recognized_pages(
            app, queue.factory, document, claim.workspace_id, pages, queue=queue, claim=claim,
        )
    queue.succeed(claim)
