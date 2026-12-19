from asyncio import to_thread
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from itertools import batched
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import StringConstraints
from sqlalchemy import Select, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    get_web_context,
    require_web_permission,
)
from app.infra.db import Database, db_session
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.knowledge import qa_material as material
from app.modules.knowledge import review_service, service
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import READ, readable_history_document_ids
from app.modules.knowledge.qa_models import Citation, Question
from app.modules.knowledge.router import Read, no_store
from app.modules.system.schemas import Id, Input
from app.modules.system.service import effective_model

router = APIRouter(prefix="/knowledge", tags=["知识空间问答"], dependencies=[Depends(no_store)])
qa_read = require_web_permission(READ)
NO_EVIDENCE = "当前空间没有可用于回答这个问题的资料。"


class QuestionInput(Input):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


def changed() -> HTTPException:
    return HTTPException(409, "可用资料或模型设置已变化，请重新提问", headers=service.NO_STORE)


def visible_questions(context: PermissionContext, space_id: int) -> Select[tuple[Question]]:
    # 重识状态影响新取材；旧回答按引用资料的现时阅读权和正式业务状态回读。
    readable = readable_history_document_ids(context, space_id)
    missing_source = (
        select(Citation.id)
        .where(Citation.question_id == Question.id, Citation.document_id.not_in(readable))
        .exists()
    )
    return select(Question).where(
        Question.space_id == space_id, Question.asked_by == context.user_id, ~missing_source
    )


def source_view(
    db: Session, context: PermissionContext, source: Citation, filename: str
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": source.id,
        "document_id": source.document_id,
        "evidence_id": source.evidence_id,
        "filename": filename,
        "excerpt": source.excerpt,
        "page_no": source.page_no,
        "bbox": source.bbox,
        "preview_url": (
            f"/api/v1/knowledge/documents/{source.document_id}/preview?page={source.page_no}"
        ),
    }
    if source.evidence_id is not None:
        current = review_service.reference(db, context, source.document_id, source.evidence_id)
        if current["corrected"]:
            view["corrected"] = True
            new = current["replacement"]
            view["replacement"] = {"id": new["id"], "value": new["value"]} if new else None
    return view


def question_view(db: Session, context: PermissionContext, question: Question) -> dict[str, Any]:
    return {
        "id": question.id,
        "question": question.question,
        "answer": question.answer,
        "citations": [
            source_view(db, context, row, filename)
            for row, filename in db.execute(
                select(Citation, Document.filename)
                .join(Document, Document.id == Citation.document_id)
                .where(Citation.question_id == question.id)
                .order_by(Citation.id)
            )
        ],
    }


@router.get("/spaces/{space_id}/questions")
def history(
    space_id: Id,
    context: Read,
    db: Database,
    before_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
) -> list[dict[str, Any]]:
    service.space_for(db, context, space_id, operation=READ)
    visible = visible_questions(context, space_id)
    if before_id is not None:
        visible = visible.where(Question.id < before_id)
    result = [
        question_view(db, context, question)
        for question in db.scalars(visible.order_by(Question.id.desc()).limit(50))
    ]
    service.space_for(db, context, space_id, operation=READ)
    final = visible_questions(context, space_id).with_only_columns(Question.id)
    readable = set(db.scalars(final.where(Question.id.in_([item["id"] for item in result]))))
    return [item for item in result if item["id"] in readable]


@router.get("/spaces/{space_id}/questions/{question_id}")
def history_question(space_id: Id, question_id: Id, context: Read, db: Database) -> dict[str, Any]:
    service.space_for(db, context, space_id, operation=READ)
    visible = visible_questions(context, space_id).where(Question.id == question_id)
    question = db.scalar(visible)
    if question is None:
        raise service.unavailable()
    result = question_view(db, context, question)
    service.space_for(db, context, space_id, operation=READ)
    if db.scalar(visible.with_only_columns(Question.id)) is None:
        raise service.unavailable()
    return result


@router.get("/spaces/{space_id}/questions/{question_id}/citations/{citation_id}")
def open_citation(
    space_id: Id, question_id: Id, citation_id: Id, context: Read, db: Database
) -> dict[str, Any]:
    service.space_for(db, context, space_id, operation=READ)
    visible = visible_questions(context, space_id).where(Question.id == question_id)
    row = db.execute(
        select(Citation, Document.filename)
        .join(Document, Document.id == Citation.document_id)
        .where(
            Citation.id == citation_id,
            Citation.question_id.in_(visible.with_only_columns(Question.id)),
        )
    ).one_or_none()
    if row is None:
        raise service.unavailable()
    result = source_view(db, context, row[0], row[1])
    service.space_for(db, context, space_id, operation=READ)
    if db.scalar(visible.with_only_columns(Question.id)) is None:
        raise service.unavailable()
    return result


class AskRequest:
    def __init__(
        self, request: Request, credentials: HTTPAuthorizationCredentials | None, space_id: int
    ) -> None:
        self.request = request
        self.credentials = credentials
        self.space_id = space_id
        self.gateway: ModelGateway = request.app.state.model_gateway
        self.factory: sessionmaker[Session] = request.app.state.session_factory

    def access(self, db: Session) -> PermissionContext:
        context = qa_read(
            get_web_context(get_permission_context(self.request, db, self.credentials))
        )
        service.space_for(db, context, self.space_id, operation=READ)
        return context

    def config(self, db: Session, context: PermissionContext) -> ModelConfig:
        return effective_model(
            db, context.selected_workspace(), self.request.app.state.credential_cipher, self.gateway
        )[0]

    def snapshot(
        self, db: Session, config: ModelConfig | None = None, ids: set[int] | None = None
    ) -> tuple[PermissionContext, ModelConfig, dict[str, material.Material]]:
        context = self.access(db)
        current = self.config(db, context) if config is not None else None
        if current is not None and current != config:
            raise changed()
        items = material.materials(db, context, self.space_id, ids)
        current = current or (self.config(db, context) if items else self.gateway.default)
        revision = self.gateway.embedding_revision(current)
        return context, current, {item.digest(revision): item for item in items}

    def keep(
        self, db: Session, config: ModelConfig, items: dict[str, material.Material]
    ) -> PermissionContext:
        ids = {item.document_id for item in items.values()}
        context, _, current = self.snapshot(db, config, ids)
        if not items.keys() <= current.keys():
            raise changed()
        return context

    def lock_current(
        self, db: Session, config: ModelConfig, items: dict[str, material.Material]
    ) -> PermissionContext:
        context = self.access(db)
        workspace_id = context.selected_workspace()
        material.lock_material(
            db, workspace_id, self.space_id, {item.document_id for item in items.values()}
        )
        material.lock_readers(db, workspace_id, {service.actor_id(context)})
        db.expire_all()
        return self.keep(db, config, items)

    @contextmanager
    def outbound(self, config: ModelConfig, items: dict[str, material.Material]) -> Iterator[None]:
        with self.factory() as db:
            self.lock_current(db, config, items)
        yield

    def candidates(
        self, db: Session, config: ModelConfig, size: int
    ) -> tuple[dict[str, material.Material], set[str]]:
        _, _, items = self.snapshot(db, config)
        return items, material.cached_digests(db, items, size)

    def store(
        self,
        db: Session,
        config: ModelConfig,
        items: dict[str, material.Material],
        vectors: list[list[float]],
    ) -> None:
        self.lock_current(db, config, items)
        material.store_vectors(
            db,
            (
                (digest, item, vector)
                for (digest, item), vector in zip(items.items(), vectors, strict=True)
            ),
        )
        db.commit()

    def select_sources(
        self,
        db: Session,
        config: ModelConfig,
        candidates: dict[str, material.Material],
        query: list[float],
    ) -> dict[str, material.Material]:
        context, _, current = self.snapshot(db, config)
        items = {key: item for key, item in candidates.items() if key in current}
        revision = self.gateway.embedding_revision(config)
        return {
            item.digest(revision): item
            for item in material.rank(db, context, self.space_id, items, query)
        }

    def save(
        self,
        db: Session,
        question: str,
        answer: str,
        config: ModelConfig | None = None,
        items: dict[str, material.Material] | None = None,
    ) -> dict[str, Any]:
        context = (
            self.lock_current(db, config, items)
            if config is not None and items
            else self.access(db)
        )
        record = Question(
            space_id=self.space_id,
            asked_by=service.actor_id(context),
            question=question,
            answer=answer,
        )
        db.add(record)
        db.flush()
        for item in (items or {}).values():
            for source in item.sources:
                db.add(
                    Citation(
                        question_id=record.id,
                        document_id=item.document_id,
                        evidence_id=source.evidence_id,
                        page_no=source.page_no,
                        bbox=list(source.bbox),
                        excerpt=source.excerpt,
                    )
                )
        db.flush()
        result = question_view(db, context, record)
        if config is not None and items:
            self.keep(db, config, items)
        db.commit()
        return result


@router.post("/spaces/{space_id}/questions", status_code=201)
async def ask(
    space_id: Id,
    form: QuestionInput,
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> dict[str, Any]:
    action = AskRequest(request, credentials, space_id)
    async with db_session(request) as db:
        _, config, first = await run_in_threadpool(action.snapshot, db)
        if not first:
            return await run_in_threadpool(action.save, db, form.question, NO_EVIDENCE)

    # 发送前核验权限和证据，事务在网络调用前结束。
    try:
        (query,) = await to_thread(
            action.gateway.embeddings,
            config,
            [form.question],
            authorize=partial(action.outbound, config, {}),
            authorize_body=partial(action.outbound, config, {}),
        )
        async with db_session(request) as db:
            items, cached = await run_in_threadpool(action.candidates, db, config, len(query))
        for keys in batched((key for key in items if key not in cached), material.MODEL_BATCH):
            window = {key: items[key] for key in keys}
            vectors = await to_thread(
                action.gateway.embeddings,
                config,
                [item.text for item in window.values()],
                authorize=partial(action.outbound, config, window),
                authorize_body=partial(action.outbound, config, window),
            )
            if any(len(vector) != len(query) for vector in vectors):
                raise ModelUnavailable()
            async with db_session(request) as db:
                await run_in_threadpool(action.store, db, config, window, vectors)
        async with db_session(request) as db:
            sources = await run_in_threadpool(action.select_sources, db, config, items, query)
            if not sources:
                return await run_in_threadpool(action.save, db, form.question, NO_EVIDENCE)
        excerpt = "\n\n".join(
            f"资料 {index}，{item.filename}\n{item.text}"
            for index, item in enumerate(sources.values(), 1)
        )
        answer = await to_thread(
            action.gateway.answer,
            config,
            form.question,
            excerpt,
            authorize=partial(action.outbound, config, sources),
            authorize_body=partial(action.outbound, config, sources),
        )
    except ModelUnavailable:
        async with db_session(request) as db:
            await run_in_threadpool(action.access, db)
        raise HTTPException(
            503, "问答服务暂不可用，请联系管理员检查模型配置后重试", headers=service.NO_STORE
        ) from None
    async with db_session(request) as db:
        return await run_in_threadpool(action.save, db, form.question, answer, config, sources)
