from collections.abc import Iterator
from contextlib import contextmanager
from logging import getLogger
from threading import Lock
from typing import cast

from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.modules.knowledge.models import Document, Space
from app.modules.knowledge.recognition import OcrProvider, OfflineOcr, RecognitionError, recognize
from app.modules.knowledge.review_extraction import extract
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_service import publish_scan
from app.modules.knowledge.service import NAMESPACE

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
        return True
