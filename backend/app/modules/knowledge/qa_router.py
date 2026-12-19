import re
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field
from functools import partial
from json import dumps
from logging import getLogger
from time import monotonic, sleep
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import StringConstraints
from sqlalchemy import Select, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.core.policy import (
    PermissionContext,
    bearer,
    current_web_credential_condition,
    get_permission_context,
    get_web_context,
    require_web_permission,
)
from app.infra.db import Database
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.knowledge import qa_index, review_service, service
from app.modules.knowledge import qa_material as material
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import READ
from app.modules.knowledge.qa_models import Citation, Question, QuestionBasis
from app.modules.knowledge.router import Read, no_store
from app.modules.system.schemas import Id, Input
from app.modules.system.service import effective_model

logger = getLogger(__name__)
router = APIRouter(prefix="/knowledge", tags=["知识空间问答"], dependencies=[Depends(no_store)])
qa_read = require_web_permission(READ)
NO_EVIDENCE = "当前空间没有可用于回答这个问题的资料。"


class QuestionInput(Input):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


class StreamInput(QuestionInput):
    parent_question_id: Id | None = None


def changed() -> HTTPException:
    return HTTPException(409, "可用资料或模型设置已变化，请重新提问", headers=service.NO_STORE)


def visible_questions(context: PermissionContext, space_id: int) -> Select[tuple[Question]]:
    # 重识状态影响新取材；旧回答按引用资料的现时阅读权和正式业务状态回读。
    readable = material.readable_formal_document_ids(context, space_id)
    missing_source = (
        select(Citation.id)
        .where(Citation.question_id == Question.id, Citation.document_id.not_in(readable))
        .exists()
    )
    missing_basis = (
        select(QuestionBasis.document_id)
        .where(QuestionBasis.question_id == Question.id, QuestionBasis.document_id.not_in(readable))
        .exists()
    )
    return select(Question).where(
        Question.space_id == space_id,
        Question.asked_by == context.user_id,
        current_web_credential_condition(context),
        ~missing_source,
        ~missing_basis,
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


@dataclass(frozen=True)
class Prepared:
    config: ModelConfig
    question: str
    parent_id: int | None
    parent_question: str | None
    matches: list[qa_index.Match] = field(default_factory=list)
    basis: dict[int, qa_index.Stamp] = field(default_factory=dict)
    topic: str | None = None

    def excerpts(self) -> str:
        return "\n\n".join(
            f"资料 {index}，{match.item.filename}\n{match.item.text}"
            for index, match in enumerate(self.matches, 1)
        )


MODEL_ERROR = "问答服务暂不可用，请联系管理员检查模型配置后重试"
MARKER = re.compile(r"\[([0-9]+)\]")
PARTIAL_MARKER = re.compile(r"\[[0-9]*$")
REFERENCE = re.compile(
    r"^(?:刚才(?:提到的|说的|这[条份笔个]的|的)|上(?:一)?轮(?:的|提到的)|"
    r"前面(?:的|提到的)|上述|这[条份笔个]的|that\b|the previous\b)",
    re.IGNORECASE,
)
DOCUMENT_CODE = re.compile(r"(?i)\b(?=[a-z0-9./-]*[0-9])[a-z][a-z0-9./-]{2,}\b")
RESTATEMENT = re.compile(
    r"^(?:再(?:说|讲|确认)(?:一下|一遍)?|详细(?:说明|解释)(?:一下)?|内容)[？?。！!]*$"
)
FOLLOWUP_SUFFIX = re.compile(r"(?:再确认(?:一下|一遍)?|是什么|是多少|是哪里)[？?。！!]*$")


def uses_prior_topic(question: str) -> bool:
    return REFERENCE.match(question) is not None


def supports_followup(question: str, match: qa_index.Match) -> bool:
    field = REFERENCE.sub("", question, count=1).strip()
    if RESTATEMENT.fullmatch(field):
        return True
    text = match.item.text
    if field.startswith(("编号", "单号", "号码")) and DOCUMENT_CODE.search(text):
        return True
    terms = qa_index.search_terms(FOLLOWUP_SUFFIX.sub("", field))
    return bool(qa_index.lexical_weight(terms, " ".join(qa_index.search_terms(text))))


def cited_answer(text: str, limit: int) -> tuple[str, list[int]]:
    indices: list[int] = []

    def clean(marker: re.Match[str]) -> str:
        value = marker[1]
        if len(value) > 2 or not 1 <= int(value) <= limit:
            return ""
        index = int(value)
        if index not in indices:
            indices.append(index)
        return f"[{index}]"

    return MARKER.sub(clean, text), indices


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

    def parent(
        self,
        db: Session,
        context: PermissionContext,
        parent_id: int | None,
    ) -> tuple[str | None, dict[int, qa_index.Stamp]]:
        if parent_id is None:
            return None, {}
        parent = db.scalar(
            visible_questions(context, self.space_id).where(Question.id == parent_id)
        )
        if parent is None:
            raise service.unavailable()
        expected = {
            row.document_id: qa_index.Stamp(
                row.recognition_id, row.document_version, row.fact_revision
            )
            for row in db.scalars(
                select(QuestionBasis).where(QuestionBasis.question_id == parent_id)
            )
        }
        if expected:
            current = qa_index.source_stamps(
                db,
                context.selected_workspace(),
                set(expected),
                context,
                self.space_id,
            )
            if current != expected:
                raise changed()
        else:
            # 兼容升级前的问答。历史引用可回读，但失效证据不可再进入下一轮。
            citations = db.scalars(select(Citation).where(Citation.question_id == parent_id)).all()
            document_ids = {row.document_id for row in citations}
            expected = qa_index.source_stamps(
                db,
                context.selected_workspace(),
                document_ids,
                context,
                self.space_id,
            )
            if document_ids != expected.keys():
                raise changed()
            for row in citations:
                if (
                    row.evidence_id is not None
                    and review_service.reference(
                        db,
                        context,
                        row.document_id,
                        row.evidence_id,
                    )["corrected"]
                ):
                    raise changed()
        return parent.question, expected

    def lock(
        self,
        db: Session,
        context: PermissionContext,
        documents: set[int],
    ) -> PermissionContext:
        workspace = context.selected_workspace()
        material.lock_material(db, workspace, self.space_id, documents)
        material.lock_readers(db, workspace, {service.actor_id(context)})
        db.expire_all()
        return self.access(db)

    def prior_topic(
        self,
        db: Session,
        context: PermissionContext,
        parent_id: int,
        question: str,
    ) -> str:
        visible = visible_questions(context, self.space_id)
        while uses_prior_topic(question):
            ancestor = db.scalar(visible.where(Question.id == parent_id))
            if ancestor is None:
                raise changed()
            previous = ancestor.parent_question_id
            if previous is None or previous >= parent_id:
                break
            parent_id = previous
            preceding = db.scalar(visible.where(Question.id == parent_id))
            if preceding is None:
                raise changed()
            question = preceding.question
        return question

    def keep(
        self,
        db: Session,
        prepared: Prepared,
        *,
        check_model: bool = True,
    ) -> PermissionContext:
        context = self.lock(db, self.access(db), set(prepared.basis))
        if check_model and self.config(db, context) != prepared.config:
            raise changed()
        parent, _ = self.parent(db, context, prepared.parent_id)
        if parent != prepared.parent_question:
            raise changed()
        latest = qa_index.source_stamps(
            db,
            context.selected_workspace(),
            set(prepared.basis),
            context,
            self.space_id,
        )
        if latest != prepared.basis:
            raise changed()
        return context

    @contextmanager
    def outbound(self, prepared: Prepared) -> Iterator[None]:
        with self.factory() as db:
            self.keep(db, prepared)
        yield

    def prepare(self, question: str, parent_id: int | None = None) -> Prepared:
        started = monotonic()
        outcome = "failed"
        try:
            prepared = self.retrieve(question, parent_id, started + 0.45)
            outcome = "complete"
            return prepared
        except qa_index.RetrievalTimeout:
            outcome = "timeout"
            raise HTTPException(503, MODEL_ERROR, headers=service.NO_STORE) from None
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != "57014":
                raise
            outcome = "timeout"
            raise HTTPException(503, MODEL_ERROR, headers=service.NO_STORE) from None
        except HTTPException as error:
            outcome = f"http_{error.status_code}"
            raise
        finally:
            logger.info(
                "qa_retrieval elapsed_ms=%.3f status=%s", (monotonic() - started) * 1000, outcome
            )

    def retrieve(self, question: str, parent_id: int | None, deadline: float) -> Prepared:
        with self.factory.begin() as db:
            qa_index.cap_statement(db, deadline)
            context = self.access(db)
            parent, parent_basis = self.parent(db, context, parent_id)
            config = self.config(db, context)
            topic = (
                self.prior_topic(db, context, parent_id, parent)
                if parent_id is not None and parent is not None and uses_prior_topic(question)
                else None
            )
            pending = Prepared(config, question, parent_id, parent, basis=parent_basis, topic=topic)
            allowed = material.eligible_documents(context, self.space_id)
            parent_documents = None
            if topic is not None:
                parent_documents = set(
                    db.scalars(
                        select(Citation.document_id).where(Citation.question_id == parent_id)
                    )
                )
                if not parent_documents:
                    return pending
                allowed = allowed.where(Document.id.in_(parent_documents))
            if db.scalar(allowed.limit(1)) is None:
                return pending
            revision = self.gateway.embedding_revision(config)
            qa_index.cap_statement(db, deadline)
            queued = qa_index.queue_missing(
                db, context.selected_workspace(), revision, allowed=allowed
            )
        notify_inline = getattr(self.request.app.state, "notify_inline_index", None)
        if queued and notify_inline is not None:
            notify_inline()
        query_text = f"{topic}\n{question}" if topic is not None else question
        query = None
        if self.gateway.embedding_available(config):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise qa_index.RetrievalTimeout
            try:
                (query,) = self.gateway.embeddings(
                    config,
                    [query_text],
                    authorize=partial(self.outbound, pending),
                    local_timeout=remaining * 0.7,
                    remote_timeout=remaining * 0.7,
                )
            except ModelUnavailable:
                # 向量失败已在网关落盘，本轮在同一授权范围继续词法检索。
                pass
        elif not self.gateway.mock_mode:
            raise ModelUnavailable
        # 不持入队锁。缺索引时只在请求预算余量内观察 Worker，避免假装已经搜过待索引资料。
        while True:
            if monotonic() >= deadline:
                if queued:
                    raise HTTPException(
                        409, "资料正在建立问答索引，请稍后重试", headers=service.NO_STORE
                    )
                raise qa_index.RetrievalTimeout
            with self.factory() as db:
                qa_index.cap_statement(db, deadline)
                context = self.access(db)
                if self.config(db, context) != config:
                    raise changed()
                matches = qa_index.rank(
                    db,
                    context,
                    self.space_id,
                    revision,
                    question,
                    query,
                    documents=parent_documents,
                    deadline=deadline,
                )
                qa_index.cap_statement(db, deadline)
                if topic is not None:
                    matches = [match for match in matches if supports_followup(question, match)]
                waiting = (
                    queued
                    and not matches
                    and qa_index.indexing_pending(
                        db,
                        context.selected_workspace(),
                        revision,
                        allowed,
                    )
                )
            if not waiting:
                break
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise HTTPException(
                    409, "资料正在建立问答索引，请稍后重试", headers=service.NO_STORE
                )
            sleep(min(0.035, remaining))
        if monotonic() >= deadline:
            raise qa_index.RetrievalTimeout
        basis = {**parent_basis, **{match.item.document_id: match.stamp for match in matches}}
        if any(basis[doc] != stamp for doc, stamp in parent_basis.items()):
            raise changed()
        return Prepared(config, question, parent_id, parent, matches, basis, topic)

    def save(self, prepared: Prepared, answer: str) -> dict[str, Any]:
        filtered, indices = cited_answer(answer, len(prepared.matches))
        filtered = filtered.strip() or NO_EVIDENCE
        with self.factory.begin() as db:
            context = self.keep(db, prepared)
            record = Question(
                space_id=self.space_id,
                asked_by=service.actor_id(context),
                question=prepared.question,
                answer=filtered,
                parent_question_id=prepared.parent_id,
            )
            db.add(record)
            db.flush()
            for document_id, stamp in prepared.basis.items():
                db.add(
                    QuestionBasis(
                        question_id=record.id,
                        document_id=document_id,
                        recognition_id=stamp.recognition_id,
                        document_version=stamp.document_version,
                        fact_revision=stamp.fact_revision,
                    )
                )
            for index in indices:
                item = prepared.matches[index - 1].item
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
            self.keep(db, prepared)
            return result

    def local_answer(self, prepared: Prepared) -> str:
        if not prepared.matches:
            return NO_EVIDENCE
        return "\n".join(
            f"{match.item.text}[{index}]" for index, match in enumerate(prepared.matches[:3], 1)
        )

    def ask(self, question: str) -> dict[str, Any]:
        prepared = self.prepare(question)
        if not prepared.matches or self.gateway.mock_mode:
            return self.save(prepared, self.local_answer(prepared))
        answer = self.gateway.answer(
            prepared.config,
            question,
            prepared.excerpts(),
            authorize=partial(self.outbound, prepared),
            structured=True,
        )
        return self.save(prepared, answer)

    def publishable(self, prepared: Prepared) -> None:
        with self.outbound(prepared):
            pass

    async def events(self, prepared: Prepared) -> AsyncIterator[str]:
        try:
            if not prepared.matches or self.gateway.mock_mode:
                answer = self.local_answer(prepared)
                result = await run_in_threadpool(self.save, prepared, answer)
                if prepared.matches:
                    yield event("delta", {"text": result["answer"]})
            else:
                answer = ""
                held = ""
                stream = self.gateway.stream_answer(
                    prepared.config,
                    prepared.question,
                    prepared.excerpts(),
                    prepared.topic,
                    authorize=partial(self.outbound, prepared),
                )
                async with aclosing(stream):
                    async for part in stream:
                        answer += part
                        pending = held + part
                        trailing = PARTIAL_MARKER.search(pending)
                        boundary = trailing.start() if trailing else len(pending)
                        held = pending[boundary:]
                        publish, _ = cited_answer(pending[:boundary], len(prepared.matches))
                        if publish:
                            await run_in_threadpool(self.publishable, prepared)
                            yield event("delta", {"text": publish})
                result = await run_in_threadpool(self.save, prepared, answer)
                if held:
                    yield event("delta", {"text": held})
            yield event("done", result)
        except (HTTPException, ModelUnavailable):
            yield event("error", {"message": "问答未完成，请重新提问"})


def event(name: str, values: dict[str, Any]) -> str:
    return f"event: {name}\ndata: {dumps(values, ensure_ascii=False)}\n\n"


@router.post("/spaces/{space_id}/questions", status_code=201)
async def ask(
    space_id: Id,
    form: QuestionInput,
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> dict[str, Any]:
    action = AskRequest(request, credentials, space_id)
    try:
        return await run_in_threadpool(action.ask, form.question)
    except ModelUnavailable:
        raise HTTPException(503, MODEL_ERROR, headers=service.NO_STORE) from None


@router.post("/spaces/{space_id}/questions/stream")
async def ask_stream(
    space_id: Id,
    form: StreamInput,
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> StreamingResponse:
    action = AskRequest(request, credentials, space_id)
    try:
        prepared = await run_in_threadpool(action.prepare, form.question, form.parent_question_id)
    except ModelUnavailable:
        raise HTTPException(503, MODEL_ERROR, headers=service.NO_STORE) from None
    return StreamingResponse(
        action.events(prepared),
        media_type="text/event-stream",
        headers={**service.NO_STORE, "X-Accel-Buffering": "no"},
    )
