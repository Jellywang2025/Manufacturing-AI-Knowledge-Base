from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from itertools import islice
from logging import getLogger
from threading import Lock
from typing import cast

from fastapi import FastAPI, HTTPException
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.knowledge.models import Document, Space, SpaceMember
from app.modules.knowledge.qa_material import (
    MODEL_BATCH,
    eligible_for_index,
    lock_material,
    lock_readers,
    recognized_material,
    store_vectors,
)
from app.modules.knowledge.recognition import OcrProvider, OfflineOcr, RecognitionError, recognize
from app.modules.knowledge.review_extraction import extract
from app.modules.knowledge.review_models import RecognitionJob, ReviewFact
from app.modules.knowledge.review_service import publish_scan
from app.modules.knowledge.review_types import RecognitionPage
from app.modules.knowledge.service import NAMESPACE
from app.modules.system.service import effective_model

QUEUE_LOCK_ID = 73572014
local_queue_lock = Lock()
logger = getLogger(__name__)


@contextmanager
def document_slot(engine: Engine) -> Iterator[bool]:
    if engine.dialect.name != "postgresql":
        acquired = local_queue_lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                local_queue_lock.release()
        return
    # 会话级锁覆盖本次识别，进程终止后 PostgreSQL 自动释放。
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        acquired = bool(
            connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": QUEUE_LOCK_ID})
        )
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    connection.execute(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": QUEUE_LOCK_ID}
                    )
                except SQLAlchemyError:
                    connection.invalidate()
                    raise


def enqueue(db: Session, document_id: int, *, force: bool) -> RecognitionJob:
    job = db.get(RecognitionJob, document_id)
    if job is None:
        job = RecognitionJob(document_id=document_id, status="QUEUED", force_ocr=force, pages=[])
        db.add(job)
    elif job.status not in {"QUEUED", "PROCESSING"} or (force and not job.force_ocr):
        job.status = "QUEUED"
        job.force_ocr = force
        job.error = None
    return job


def index_recognized_pages(
    app: FastAPI,
    factory: sessionmaker[Session],
    document: Document,
    workspace_id: int,
    pages: list[RecognitionPage],
) -> None:
    gateway: ModelGateway = app.state.model_gateway
    cipher = app.state.credential_cipher
    published = [page.model_dump(mode="json") for page in pages]

    def is_current(db: Session) -> bool:
        job = db.get(RecognitionJob, document.id, populate_existing=True)
        return bool(
            job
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
            if not gateway.available(config) or not is_current(db):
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


def run_one(app: FastAPI, engine: Engine, factory: sessionmaker[Session]) -> bool:
    with document_slot(engine) as acquired:
        if not acquired:
            return False
        with factory() as db:
            next_id = db.scalar(
                select(RecognitionJob.document_id)
                .where(
                    RecognitionJob.status.in_(("QUEUED", "PROCESSING")),
                )
                .order_by(RecognitionJob.document_id)
                .limit(1)
            )
            if next_id is None:
                return False
            document, space_id = db.execute(
                select(Document, Space.workspace_id)
                .join(Space, Space.id == Document.space_id)
                .where(Document.id == next_id)
                .with_for_update(of=Document)
            ).one()
            job = db.get_one(RecognitionJob, next_id)
            force = job.force_ocr
            job.status = "PROCESSING"
            db.commit()
        result = None
        error = None
        try:
            original = app.state.storage_provider.get(NAMESPACE, space_id, document.object_key)
            provider = cast(OcrProvider | OfflineOcr, app.state.ocr_provider)
            pages = recognize(original, force, provider)
            result = pages, extract(pages)
        except RecognitionError as failure:
            error = str(failure)
        except Exception as failure:  # noqa: BLE001 - 隔离原生引擎和对象存储故障
            # 记录故障类型，避免组件把合同文字或连接信息记录到日志。
            logger.warning("资料识别失败 document_id=%d kind=%s", next_id, type(failure).__name__)
            error = "原件读取或识别失败，请检查存储和识别环境后重试"
        with factory() as db:
            document = db.scalars(
                select(Document).where(Document.id == next_id).with_for_update()
            ).one()
            job = db.get_one(RecognitionJob, next_id)
            if job.status == "QUEUED":
                # 运行期间有人请求了全页重识，交给下一次处理。
                return True
            if result is not None:
                pages, facts = result
                publish_scan(db, document, facts, rescan=bool(job.pages))
                job.pages = [page.model_dump(mode="json") for page in pages]
                job.status = "READY"
            else:
                job.status = "FAILED"
                job.error = error
            db.commit()
        if result is not None and not result[1]:
            index_recognized_pages(app, factory, document, space_id, result[0])
        return True
