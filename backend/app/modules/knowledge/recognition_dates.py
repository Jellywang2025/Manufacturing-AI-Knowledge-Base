"""日期原页补读的内部队列交接。正式复核仍由入口按原会话提交。"""

from asyncio import sleep
from hashlib import sha256
from json import dumps, loads
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.core.policy import PermissionContext
from app.infra.worker_queue import (
    Claim,
    Queue,
    Task,
    enqueue,
    finish,
    limit_lock_wait,
    lock_timed_out,
    offline_worker_available,
    ticks,
    utc_now,
)
from app.modules.knowledge import qa_material, review_service, service
from app.modules.knowledge.models import Document
from app.modules.knowledge.recognition import OfflineOcr, RecognitionError
from app.modules.knowledge.review_types import RecognitionPage
from app.web_authority import WebAuthority


def unavailable() -> HTTPException:
    return HTTPException(503, "暂时无法重读日期原页，可保留待核对", headers=service.NO_STORE)


async def read_pages(
    request: Request, context: PermissionContext, document: Document, pages: list[int], deadline: int,
) -> list[RecognitionPage]:
    app = request.app
    if not app.state.settings.worker_offline_ocr:
        raise unavailable()
    factory = app.state.session_factory
    cipher = app.state.credential_cipher

    def submit() -> int:
        with factory.begin() as db:
            limit_lock_wait(db)
            if not offline_worker_available(db, ticks(utc_now())):
                raise unavailable()
            return enqueue(db, context.selected_workspace(), "date_pages", {
                "authority": cipher.encrypt(WebAuthority.capture(context).model_dump_json()),
                "document_id": document.id, "space_id": document.space_id,
                "version": document.version,
                "object_digest": sha256(document.object_key.encode()).hexdigest(),
                "pages": pages,
            }, deadline=deadline)

    def read() -> tuple[str, dict[str, Any] | None]:
        with factory() as db:
            task = db.get(Task, task_id)
            if task is None:
                return "CANCELLED", None
            if task.state in {"QUEUED", "RUNNING"} and not offline_worker_available(db, ticks(utc_now())):
                return "CANCELLED", None
            return task.state, task.result

    def discard() -> None:
        try:
            with factory.begin() as db:
                limit_lock_wait(db)
                db.execute(delete(Task).where(Task.id == task_id, Task.kind == "date_pages"))
        except SQLAlchemyError:
            # 截止时间已经作废，应答行交由 Worker 的过期清理移除。
            pass

    try:
        task_id = await run_in_threadpool(submit)
    except OperationalError as error:
        if lock_timed_out(error):
            raise unavailable() from None
        raise
    try:
        while ticks(utc_now()) < deadline:
            if await request.is_disconnected():
                break
            state, result = await run_in_threadpool(read)
            if state == "SUCCEEDED" and result is not None and ticks(utc_now()) < deadline:
                values = loads(cipher.decrypt(result["pages"]))
                return [RecognitionPage.model_validate(item) for item in values]
            if state not in {"QUEUED", "RUNNING"}:
                break
            await sleep(0.2)
        raise unavailable()
    finally:
        await run_in_threadpool(discard)


def execute(app: FastAPI, queue: Queue, claim: Claim) -> None:
    payload = claim.payload
    provider: OfflineOcr = app.state.ocr_provider
    if provider.python is None or provider.models is None:
        queue.fail(claim, "离线补读未启用", retryable=False)
        return
    document_id = int(payload["document_id"])
    workspace = claim.workspace_id
    # 升级前的短期任务没有原会话边界，禁止按用户的全部本地岗位补读。
    protected_authority = payload.get("authority")
    try:
        if not isinstance(protected_authority, str):
            raise TypeError
        authority = WebAuthority.model_validate_json(app.state.credential_cipher.decrypt(protected_authority))
    except (TypeError, ValueError):
        queue.fail(claim, "日期补读授权已失效，请重新发起", retryable=False)
        return
    if authority.workspace_id != workspace:
        raise service.unavailable()

    def current_document(db, *, lock_binding: bool = False) -> Document:
        context = authority.recheck(db, lock_binding=lock_binding)
        document = review_service.writable_document(db, context, document_id, lock=False)
        if (
            document.space_id != payload["space_id"] or document.version != payload["version"]
            or sha256(document.object_key.encode()).hexdigest() != payload["object_digest"]
        ):
            raise service.unavailable()
        return document

    with queue.factory() as db:
        document = current_document(db)
    try:
        original = app.state.storage_provider.get(service.NAMESPACE, workspace, document.object_key)
        pages = provider.recognize_pages(original, payload["pages"])
    except (RecognitionError, *service.STORAGE_FAILURES):
        queue.fail(claim, "离线补读失败", retryable=False)
        return
    protected = app.state.credential_cipher.encrypt(dumps(
        [page.model_dump(mode="json") for page in pages], ensure_ascii=False,
    ))
    with queue.factory.begin() as db:
        qa_material.lock_material(db, workspace, document.space_id, {document_id})
        qa_material.lock_readers(db, workspace, {authority.user_id})
        checked = current_document(db, lock_binding=True)
        task = queue.owned(db, claim)
        if task is None:
            return
        if checked.object_key != document.object_key:
            finish(task, "CANCELLED")
            return
        task.result = {"pages": protected}
        finish(task, "SUCCEEDED")


def reap_expired(queue: Queue) -> None:
    with queue.factory.begin() as db:
        expired = select(Task.id).where(
            Task.kind == "date_pages", Task.deadline <= ticks(queue.clock()),
        ).limit(100).with_for_update(skip_locked=True)
        db.execute(delete(Task).where(Task.id.in_(expired)))
