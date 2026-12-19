from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from itertools import batched
from logging import getLogger
from threading import Event
from time import perf_counter
from typing import cast

from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.infra.embed_client import EmbeddingCancelled
from app.infra.minio_client import StorageProvider
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.infra.worker_queue import Claim, Queue, Task, finish, limit_lock_wait
from app.infra.worker_queue import enqueue as enqueue_task
from app.modules.knowledge import qa_index
from app.modules.knowledge.models import Document, Space, SpaceMember, UserGrant
from app.modules.knowledge.qa_material import (
    MODEL_BATCH,
    eligible_for_index,
    index_has_readers,
    load_worker_materials,
    lock_material,
    lock_readers,
)
from app.modules.knowledge.recognition import (
    OcrChildError,
    OcrProvider,
    OfflineOcr,
    RecognitionError,
    recognize,
)
from app.modules.knowledge.review_extraction import extract
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_service import publish_scan
from app.modules.knowledge.review_types import RecognitionPage
from app.modules.knowledge.service import NAMESPACE
from app.modules.system.service import effective_model

logger = getLogger(__name__)


def status(db: Session, job: RecognitionJob) -> str:
    task = db.get(Task, job.worker_task_id) if job.worker_task_id is not None else None
    if task is not None:
        if task.state in {"DEAD_LETTER", "FAILED"}:
            return task.state
        if task.state == "RUNNING":
            return "PROCESSING"
    return job.status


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
    return job


def index_recognized_pages(
    app: FastAPI,
    factory: sessionmaker[Session],
    document: Document,
    workspace_id: int,
    pages: list[RecognitionPage] | None = None,
    *,
    queue: Queue | None = None,
    claim: Claim | None = None,
    shutdown: Event | None = None,
) -> None:
    gateway: ModelGateway = app.state.model_gateway
    cipher = app.state.credential_cipher
    published = [page.model_dump(mode="json") for page in pages] if pages is not None else None
    document_id, space_id = document.id, document.space_id

    def check_shutdown() -> None:
        if shutdown is not None and shutdown.is_set():
            raise EmbeddingCancelled

    def snapshot(db: Session, config: ModelConfig) -> qa_index.Stamp | None:
        stamp = qa_index.source_stamps(db, workspace_id, {document_id}).get(document_id)
        if stamp is None or not eligible_for_index(db, document, workspace_id):
            return None
        if claim is not None:
            payload = claim.payload
            if (
                stamp.recognition_id != (payload.get("recognition_id") or 0)
                or queue is None or queue.owned(db, claim) is None
            ):
                return None
            if payload.get("model_revision") is not None and (
                payload["model_revision"] != gateway.embedding_revision(config)
                or payload.get("document_version") != stamp.document_version
                or payload.get("fact_revision") != str(stamp.fact_revision)
            ):
                return None
        return stamp

    def lock_current(db: Session) -> None:
        lock_material(db, workspace_id, space_id, set())
        # 还需序列化同一文档多个补索引尝试，避免旧任务替换新索引。
        db.scalar(select(Document.id).where(Document.id == document_id).with_for_update())
        reader_ids = select(SpaceMember.user_id).where(SpaceMember.space_id == space_id).union(
            select(UserGrant.user_id).where(UserGrant.document_id == document_id)
        ).subquery()
        lock_readers(db, workspace_id, select(reader_ids.c.user_id))

    @contextmanager
    def outbound(config: ModelConfig, expected: qa_index.Stamp) -> Iterator[None]:
        check_shutdown()
        try:
            with factory() as db:
                limit_lock_wait(db)
                qa_index.cap_statement(db, perf_counter() + 2)
                lock_current(db)
                if effective_model(db, workspace_id, cipher, gateway)[0] != config or snapshot(db, config) != expected:
                    raise IndexChanged
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in {"55P03", "57014"}:
                raise ModelUnavailable from None
            raise
        check_shutdown()
        yield

    check_shutdown()
    with factory() as db:
        config, _ = effective_model(db, workspace_id, cipher, gateway)
        if (stamp := snapshot(db, config)) is None:
            return
        if published is not None:
            job = db.get(RecognitionJob, document_id, populate_existing=True)
            if job is None or job.pages != published:
                return
        assemble = load_worker_materials(db, document_id)
    chunks = assemble()
    use_vectors = gateway.embedding_available(config)
    if not use_vectors and not gateway.mock_mode:
        raise ModelUnavailable()
    entries = []
    try:
        for window in batched(chunks, MODEL_BATCH):
            check_shutdown()
            vectors = (
                gateway.embeddings(
                    config, [item.text for item in window],
                    authorize=partial(outbound, config, stamp),
                    shutdown=shutdown,
                )
                if use_vectors else [[1.0] for _ in window]
            )
            entries.extend(zip(window, vectors, strict=True))
        if len({len(vector) for _, vector in entries}) > 1:
            raise ModelUnavailable()
        revision = gateway.embedding_revision(config)
        rows = qa_index.index_rows(entries, revision)
        check_shutdown()
        with factory.begin() as db:
            lock_current(db)
            if effective_model(db, workspace_id, cipher, gateway)[0] != config or snapshot(db, config) != stamp:
                return
            check_shutdown()
            qa_index.replace_index(db, document_id, stamp, revision, rows)
    except IndexChanged:
        return


class IndexChanged(Exception):
    """工作期间文档、权限或模型切换，由当前代次的任务重新处理。"""


def schedule_recognized_index(app: FastAPI, queue: Queue, claim: Claim) -> bool:
    gateway: ModelGateway = app.state.model_gateway
    with queue.factory.begin() as db:
        config, _ = effective_model(db, claim.workspace_id, app.state.credential_cipher, gateway)
        if not (gateway.embedding_available(config) or gateway.mock_mode):
            return False
        allowed = select(Document.id).join(Space, Space.id == Document.space_id).where(
            Document.id == int(claim.payload["document_id"]), index_has_readers(),
        )
        return qa_index.queue_missing(
            db, claim.workspace_id, gateway.embedding_revision(config), allowed=allowed, limit=1,
        )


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
        object_key, version, space_id, force = (
            document.object_key, document.version, document.space_id, job.force_ocr,
        )
    storage: StorageProvider = app.state.storage_provider
    provider = cast(OcrProvider | OfflineOcr, app.state.ocr_provider)
    try:
        pages = recognize(storage.get(NAMESPACE, workspace, object_key), force, provider)
        facts = extract(pages)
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
                Document.version == version,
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
        if not facts:
            enqueue_task(db, workspace, "index_recognition", {
                "document_id": document_id, "recognition_id": claim.id,
            })
        finish(task, "SUCCEEDED")


def execute_index(app: FastAPI, queue: Queue, claim: Claim, *, shutdown: Event | None = None) -> None:
    with queue.factory() as db:
        document_id = int(claim.payload["document_id"])
        document = db.scalar(
            select(Document)
            .join(Space)
            .join(RecognitionJob, RecognitionJob.document_id == Document.id)
            .where(
                Document.id == document_id,
                Space.workspace_id == claim.workspace_id,
                RecognitionJob.status == "READY",
                func.coalesce(RecognitionJob.worker_task_id, 0) == (claim.payload.get("recognition_id") or 0),
            )
        )
    if document is not None:
        try:
            index_recognized_pages(
                app, queue.factory, document, claim.workspace_id, queue=queue, claim=claim,
                shutdown=shutdown,
            )
        except EmbeddingCancelled:
            queue.fail(claim, "Worker 结束，索引任务已取消", retryable=True)
            return
        except ModelUnavailable:
            queue.fail(claim, "问答向量服务暂不可用", retryable=True)
            return
    queue.succeed(claim)
