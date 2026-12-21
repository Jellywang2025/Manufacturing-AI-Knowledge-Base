import re
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from json import dumps
from logging import INFO, WARNING, getLogger
from time import perf_counter, sleep
from typing import Annotated, Any
from unicodedata import category, normalize

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import StringConstraints
from sqlalchemy import Connection, Engine, literal, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    bearer,
    get_permission_context,
    get_web_context,
    require_web_permission,
)
from app.infra.db import Database, UnacquiredPoolTimeout, checkout_with_pool_evidence
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.infra.worker_queue import limit_lock_wait
from app.modules.knowledge import _qa_boundaries, qa_index, review_service, service
from app.modules.knowledge import qa_material as material
from app.modules.knowledge.models import Document
from app.modules.knowledge.permissions import READ
from app.modules.knowledge.qa_history import visible_questions
from app.modules.knowledge.qa_models import Citation, Question, QuestionBasis
from app.modules.knowledge.router import Read, no_store
from app.modules.system.schemas import Id, Input
from app.modules.system.service import effective_model

logger = getLogger("uvicorn.error").getChild(__name__)
router = APIRouter(prefix="/knowledge", tags=["知识空间问答"], dependencies=[Depends(no_store)])
qa_read = require_web_permission(READ)
NO_EVIDENCE = "当前空间没有可用于回答这个问题的资料。"
INDEX_WAIT_SECONDS = 20.0
LOCAL_RETRIEVAL_SECONDS = 2.0
TIMELY_RETRIEVAL_SECONDS = 0.5
INDEX_ERROR = "问答索引暂未就绪，请稍后重试"
RETRIEVAL_ERROR = "问答检索暂忙，请稍后重试"
CHANGED_ERROR = "可用资料或模型设置已变化，请重新提问"


class QuestionInput(Input):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


class StreamInput(QuestionInput):
    parent_question_id: Id | None = None


def changed() -> HTTPException:
    return HTTPException(409, CHANGED_ERROR, headers=service.NO_STORE)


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
    response: Response,
    filters: Filters,
    page: ListPage,
    before_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
) -> list[dict[str, Any]]:
    service.space_for(db, context, space_id, operation=READ)
    visible = visible_questions(context, space_id)
    if before_id is not None:
        visible = visible.where(Question.id < before_id)
    visible = filters.apply(
        visible, at=Question.created_at, status=literal("answered"), actor=Question.asked_by,
        text=(Question.question,),
    )
    selected = page.scalars(db, visible, response, Question.id.desc(), default_limit=50)
    result = [question_view(db, context, question) for question in selected]
    service.space_for(db, context, space_id, operation=READ)
    final = visible_questions(context, space_id).with_only_columns(Question.id)
    readable = set(db.scalars(final.where(Question.id.in_([item["id"] for item in result]))))
    if len(readable) != len(result):
        raise changed()
    return result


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


_LOCAL_QUESTION_BREAK = re.compile(r"[。；;！？!?，,、\n]+|以及")
_LOCAL_EVIDENCE_BREAK = re.compile(r"[。；;！？!?\n]+")
_LOCAL_EVIDENCE_CANDIDATE = re.compile(rf"(?:{_LOCAL_EVIDENCE_BREAK.pattern})|\.")
_LOCAL_CAPTION_QUALIFIERS = (
    (("进料", "来料", "入库", "入场"), {"incoming", "inbound", "receiving"}),
    (("出货", "出库", "发货", "出场"), {"outgoing", "outbound", "shipping", "shipment"}),
)
_LOCAL_CAPTION_GENERIC = re.compile(r"^(?:设备|资料|文件|文档|记录|登记|清单|表|单)*$")
_LOCAL_QUESTION_PREFIX = re.compile(r"^(?:请(?:问|核对|查找|查询|查看|确认|说明|列出)|请|想知道)\s*")
_LOCAL_QUESTION_END = re.compile(
    r"(?:在哪里|在哪儿|在哪|是什么|是多少|是哪里|是谁|"
    r"(?:核对|确认)?(?:是|有)?(?:多少|几)[\u3400-\u9fff]{0,3})$"
)
_LOCAL_OBJECT_ROLES = r"(?:工单|订单|合同|文档|记录|批次|单据)"
_LOCAL_OBJECT_LABEL = re.compile(_LOCAL_OBJECT_ROLES + r"\s*[:=]?\s*$")
_LOCAL_OBJECT_MENTION = re.compile(_LOCAL_OBJECT_ROLES)
_LOCAL_CURRENT_OBJECT = re.compile(r"^本" + _LOCAL_OBJECT_ROLES)
_LOCAL_IDENTITY_REFERENCE = re.compile(r"(?:本|此|该)(?:" + _LOCAL_OBJECT_ROLES + r"|件)")
_LOCAL_UNBOUND_REFERENCE = re.compile(r"^(?:其|该(?:" + _LOCAL_OBJECT_ROLES + r"|件))")
_LOCAL_NEW_OBJECT_MENTION = re.compile(r"(?<!本)" + _LOCAL_OBJECT_ROLES)
_LOCAL_INLINE_FIELD = re.compile(r"^\w+\s*[:=]")
_LOCAL_ADJACENT_FIELD = re.compile(r"[^\W\d]\w*\s*[:=]")
_LOCAL_LIMIT_LABEL = re.compile(
    r"^(?:上限|下限|阈值|限值|限额|最多|最少|至少|至多|最大|最小|"
    r"(?:不|不得)?(?:超过|高于|低于|大于|小于)|[≤≥<>])|(?:以上|以下|以内)"
)
_LOCAL_CAPTION_TYPES = (
    (("交接", "移交"), {"handover", "handoff", "transfer"}),
    (("检验", "验收", "检测"), {"inspection", "acceptance"}),
    (("校验", "校准"), {"calibration", "verification"}),
    (("合同", "协议"), {"contract", "agreement"}),
    (("发票",), {"invoice"}),
    (("工单", "订单"), {"order", "ticket"}),
    (("报告",), {"report"}),
)
_LOCAL_ID_LABEL = re.compile(r"(?:编号|单号|号码|代号|\b(?:id|code)\b)\s*[:=]?\s*$")
_LOCAL_REFERENCE_LABEL = re.compile(
    r"适用|标准|规范|依据|引用|参考|关联|参照|上游|下游|前序|后序|"
    r"\b(?:applicable|standard|reference|related|upstream|downstream|linked)\b"
)


_LOCAL_SCOPE_REFERENCE = re.compile(
    r"^(?:引用|参考|关联|参照|上游|下游|前序|后序|\b(?:reference|related|upstream|downstream|linked)\b)"
    r"|^(?:标准|规范)(?:(?:为|是|作为).*?(?:依据|参考)"
    r"|\s*[:=]\s*[^的以为:=]+的[^以为:=]*(?:依据|参考)$)"
)
_LOCAL_VALUE_PART = re.compile(r"(?<!\d)[,，]|[,，](?!\d)")
_LOCAL_DECLARATION_BREAK = re.compile(f"(?:{_LOCAL_EVIDENCE_BREAK.pattern})|(?:{_LOCAL_VALUE_PART.pattern})")
_LOCAL_CLOSING_BRACKET = _qa_boundaries.CLOSING_BRACKETS
_LOCAL_PAIRED_MARKS = _qa_boundaries.PAIRED_MARKS
_LOCAL_TYPE_DECLARATION = re.compile(r"^(?:是|为|作为)\s*")
_LOCAL_IDENTITY_DENIAL = re.compile(
    r"^(?:并|也)?(?:非|不是|不属于|不对应|(?:不能|无法|尚未)(?:确认|确定)(?:是否)?)\s*"
)
_LOCAL_TRAILING_NOTE = re.compile(r"(?:\([^()]*\))+$")
_LOCAL_NON_IDENTIFIER_LABEL = re.compile(
    r"型号|规格|版本|人员|经办人|审核人|复核人|责任人|员工|"
    r"\b(?:model|version|specification|operator|reviewer|reviewed|author|employee|by)\b"
)
_LOCAL_PLACEHOLDER = re.compile(r"^(?:(?:由|须经|需经|待).*(?:确认|批准|核实|确定|填写)|[-—–/]+)$")
_LOCAL_UNAVAILABLE = re.compile(
    r"未(?:记载|记录|注明|填写|提供|核实|确认|公布)|(?:暂|尚)无|"
    r"未知|待(?:填写|核实|确认|补充)|另行(?:确定|提供|约定)|"
    r"\b(?:unknown|not (?:available|recorded|provided))\b"
)


_LOCAL_QUANTITY_QUESTION = re.compile(r"(?:多少|几)[\u3400-\u9fff]{0,3}[吗]?$")
_LOCAL_NUMBER_VALUE = re.compile(r"(?<![a-z0-9./-])[-+]?\d|[零〇一二三四五六七八九十百千万亿两]{2,}|^[零〇一二三四五六七八九十两]")
_LOCAL_PROCESS = re.compile(
    r"^(?:的)?(?:(?:核对|核验|审核|检查|登记|记录|确认|计算|校验))?(?:流程|方法|要求|步骤|规则|标准|说明)"
)
_LOCAL_GENERIC_ID_FIELDS = frozenset({"编号", "单号", "号码", "代号", "id", "code"})
_LOCAL_ASCII_LABEL = re.compile(r"[a-z]+(?:\s+[a-z]+)*")
_LOCAL_ASCII_QUALIFIER = re.compile(
    r"\b(?:not|no|or|nor|either|neither|without|pending|unknown|unconfirmed|unverified)\b"
)


def _local_code_tokens(text: str) -> Iterator[re.Match[str]]:
    for token in qa_index.WORD.finditer(text):
        word = token[0]
        if (
            word.isascii() and any(char.isalpha() for char in word)
            and any(char.isdigit() for char in word)
        ):
            yield token


def _local_codes(text: str) -> set[str]:
    return {token[0] for token in _local_code_tokens(normalize("NFKC", text).casefold())}


@dataclass(frozen=True)
class _LocalInlineIdentifier:
    subject: str
    field: str
    value: str

    def answers(self, question: tuple[str, str] | None) -> bool:
        return question is not None and question[0] == self.subject and question[1] in (
            self.field, f"{self.field} number",
        )


def _local_inline_identifier(line: str, *, legacy: bool = False) -> _LocalInlineIdentifier | None:
    text = normalize("NFKC", line).casefold()
    header, separator, _ = text.partition(":")
    if not separator or (not legacy and not header.isascii()):
        return None
    codes = list(_local_code_tokens(text))
    if len(codes) != 2:
        return None
    subject, value = codes
    heading = text[:subject.start()].rstrip()
    after_subject = text[subject.end():value.start()].lstrip()
    field = after_subject.removeprefix(":").strip()
    if legacy:
        role = _LOCAL_ID_LABEL.sub("", heading).rstrip()
        labeled = not role or _LOCAL_OBJECT_LABEL.fullmatch(role)
    else:
        labeled = (
            _LOCAL_ASCII_LABEL.fullmatch(heading) and not _LOCAL_ID_LABEL.fullmatch(heading)
            and text[subject.start() - 1].isspace()
        )
    if (
        not labeled
        or not after_subject.startswith(":") or not text[value.start() - 1].isspace()
        or text[value.end():].strip() not in {"", ".", "。"}
        or not _LOCAL_ASCII_LABEL.fullmatch(field)
        or _LOCAL_ASCII_QUALIFIER.search(f"{heading} {field}") or _LOCAL_REFERENCE_LABEL.search(heading)
        or _LOCAL_NON_IDENTIFIER_LABEL.search(heading)
    ):
        return None
    return _LocalInlineIdentifier(subject[0], " ".join(field.split()), value[0])


def _local_inline_identifier_question(question: str) -> tuple[str, str] | None:
    text = normalize("NFKC", question).casefold()
    subject = next(_local_code_tokens(text), None)
    if subject is None or subject.start() or not text.endswith("?"):
        return None
    suffix = text[subject.end():-1]
    field = suffix.strip()
    if not suffix[:1].isspace() or not _LOCAL_ASCII_LABEL.fullmatch(field):
        return None
    return subject[0], " ".join(field.split())


def _local_compact(text: str) -> str:
    return "".join(normalize("NFKC", text).casefold().split()).replace("的", "")


def _local_fields(question: str) -> list[tuple[str, set[str], bool]]:
    fields = []
    scope: set[str] = set()
    for clause in _LOCAL_QUESTION_BREAK.split(question):
        normalized = normalize("NFKC", clause).casefold()
        identifiers = list(_local_code_tokens(normalized))
        if identifiers:
            scope = {code[0] for code in identifiers}
        for code in reversed(identifiers):
            normalized = normalized[:code.start()] + " " + normalized[code.end():]
        text = _LOCAL_QUESTION_PREFIX.sub("", normalized.strip()).removesuffix("吗")
        quantity = _LOCAL_QUANTITY_QUESTION.search(text) is not None
        field = _LOCAL_QUESTION_END.sub("", FOLLOWUP_SUFFIX.sub("", text)).strip(" ：:的")
        if field.endswith("分别"):
            parts = re.split(r"[和与]", field.removesuffix("分别"))
            fields.extend((part, scope, quantity) for part in parts if part)
        elif field:
            fields.append((field, scope, quantity))
    return fields


@dataclass(frozen=True)
class _LocalField:
    phrase: str
    subjects: set[str]
    title_topic: str | None
    quantity: bool


def _local_requested_fields(
    questions: list[tuple[str, set[str], bool]], topic: str | None, requested: set[str],
) -> list[_LocalField]:
    fields = []
    inherited = _local_fields(topic or "")
    for field_text, subjects, quantity in questions:
        phrase = _local_compact(field_text)
        previous = [(codes, numeric) for old, codes, numeric in inherited if _local_compact(old) == phrase]
        if not subjects:
            subjects = {code for codes, _ in previous for code in codes}
            if not subjects and len(requested) == 1:
                subjects = requested
        quantity = quantity or any(
            numeric and (not codes or not subjects or bool(codes & subjects))
            for codes, numeric in previous
        )
        if not subjects and len(requested) > 1:
            continue
        label = _LOCAL_ID_LABEL.search(field_text)
        title_topic = (
            _local_compact(field_text[:label.start()].split("的", 1)[0].removesuffix("里").removesuffix("中"))
            if label else None
        )
        fields.append(_LocalField(phrase, subjects, title_topic, quantity))
    return fields


def _local_has_ascii_word_neighbors(text: str, index: int) -> bool:
    return _qa_boundaries.has_ascii_word_neighbors(text, index)


def _local_identity_value_conflicts(value: str) -> bool:
    value = value.strip()
    if closing := _LOCAL_PAIRED_MARKS.get(value[:1]):
        end = _local_field_end(value, len(value))
        if value[end - 1:end] == closing:
            value = value[:end]
    while len(value) > 1 and _LOCAL_PAIRED_MARKS.get(value[0]) == value[-1]:
        if any(not value[index].isspace() for index in _local_outer_positions(value)):
            break
        value = value[1:-1].strip()
    body = "".join(value[index] for index in _local_outer_positions(value)).strip(" .")
    body = body[:_local_field_end(body, len(body))]
    denial = _LOCAL_IDENTITY_DENIAL.match(body)
    if denial:
        reference = _LOCAL_IDENTITY_REFERENCE.match(body, denial.end())
        if reference:
            suffix = body[reference.end():].strip().removeprefix("的").lstrip()
            if not suffix:
                return True
            label = _LOCAL_ID_LABEL.search(suffix)
            if label and (not suffix[:label.start()].strip() or _LOCAL_OBJECT_LABEL.fullmatch(suffix[:label.start()])):
                return True
    declaration = _LOCAL_TYPE_DECLARATION.match(body)
    return declaration is not None and any(
        label.end() == len(body) for label in _LOCAL_NON_IDENTIFIER_LABEL.finditer(body, declaration.end())
    )


def _local_disputes_identity(text: str) -> bool:
    for part in _local_field_parts(text):
        field = _LOCAL_INLINE_FIELD.match(part)
        if _local_identity_value_conflicts(part[field.end():] if field else part):
            return True
    return False


def _local_declared_type(tail: str) -> tuple[str, bool, str]:
    definition = _LOCAL_TYPE_DECLARATION.match(tail)
    if definition:
        parts = _local_field_parts(tail[definition.end():])
        text = next(parts, "").removesuffix(".").rstrip()
        if "或" in text:
            return text.strip(), True, ""
        for note in parts:
            if _local_disputes_identity(note) or (
                not _LOCAL_INLINE_FIELD.match(note)
                and (_local_role_alternative(note) or _LOCAL_NEW_OBJECT_MENTION.search(note))
            ):
                return text.strip(), True, ""
        return text.strip(), False, ""
    closing = _LOCAL_PAIRED_MARKS.get(tail[:1])
    if not closing:
        return "", False, tail
    endings = [(closing, False)]
    ignored = 0
    words: list[str] = []
    for index, char in enumerate(tail[1:], 1):
        if char in "'’" and _local_has_ascii_word_neighbors(tail, index):
            if not ignored:
                words.append(char)
            continue
        if char == endings[-1][0]:
            _, annotation = endings.pop()
            ignored -= annotation
            if not endings:
                text, *notes = _LOCAL_VALUE_PART.split("".join(words))
                detail = ",".join(notes)
                # 补充括注里的“本件”不声明另一对象，其他竞争角色仍须检查。
                value_role = _LOCAL_NON_IDENTIFIER_LABEL.search(text + "," + detail)
                object_role = _LOCAL_OBJECT_MENTION.search(text) or _LOCAL_NEW_OBJECT_MENTION.search(detail)
                remainder = tail[index + 1:].lstrip(" ,，")
                competing_type = (
                    "或" in text or any(note.lstrip().startswith("或") for note in notes)
                    or _local_role_alternative(remainder)
                    or _local_disputes_identity(detail)
                )
                conflicting = competing_type or bool(notes and value_role and object_role) or (
                    _LOCAL_TYPE_DECLARATION.match(remainder) is not None
                )
                return text.strip(), conflicting, remainder
        elif nested := _LOCAL_PAIRED_MARKS.get(char):
            # 引号保留被引用的角色文字，只有内层注记才从角色声明中排除。
            annotation = char in _LOCAL_CLOSING_BRACKET
            endings.append((nested, annotation))
            ignored += annotation
        elif not ignored:
            words.append(char)
    return "", True, ""


def _local_first_field(tail: str) -> str:
    end = next((index for index, char in enumerate(tail) if char in _LOCAL_CLOSING_BRACKET), len(tail))
    return _LOCAL_VALUE_PART.split(tail[:end], maxsplit=1)[0]


def _local_statement_head(text: str) -> str:
    normalized = normalize("NFKC", text)
    start = next(
        (index for index, char in enumerate(normalized) if not (char.isspace() or category(char).startswith("P"))),
        len(normalized),
    )
    return normalized[start:]


def _local_role_alternative(text: str) -> bool:
    return _local_statement_head(text).startswith("或")


def _local_references_object(text: str) -> bool:
    head = _local_statement_head(text)
    label = _LOCAL_REFERENCE_LABEL.match(head)
    return bool(label and _LOCAL_OBJECT_MENTION.match(_local_compact(head[label.end():]).lstrip(":=")))


def _local_subjects(clause: str, phrases: list[str]) -> tuple[set[str] | None, str | None]:
    text = normalize("NFKC", clause).casefold()
    if _local_role_alternative(text) or any(
        _local_role_alternative(text[separator.end():])
        for separator in _local_top_level_breaks(text, _LOCAL_DECLARATION_BREAK)
    ):
        return None, None
    if _local_references_object(text) and any(phrase in _local_compact(text) for phrase in phrases):
        # 关联件省略编号时，存有它的字段也不能让主件继承。
        return None, None
    first = qa_index.WORD.search(text)
    subjects = set()
    inline_field = None
    for token in _local_code_tokens(text):
        prefix = text[:token.start()].rstrip()
        tail = text[token.end():].lstrip()
        closing = _LOCAL_CLOSING_BRACKET.get(prefix[-1:])
        if closing and tail.startswith(closing):
            prefix, tail = prefix[:-1].rstrip(), tail[1:].lstrip()
        if _LOCAL_REFERENCE_LABEL.search(prefix):
            # 括注也是实际摘录会读到的原文，不能让其中的关联件字段沿用主件范围。
            reference_text = _local_compact(tail)
            if any(phrase in reference_text for phrase in phrases):
                return None, None
            start = 0
            for end in (*_local_top_level_commas(tail), len(tail)):
                reference_field = _local_first_field(tail[start:end].strip())
                if _LOCAL_INLINE_FIELD.match(reference_field):
                    return None, None
                start = end + 1
            continue
        if _LOCAL_NON_IDENTIFIER_LABEL.search(prefix):
            continue
        if _local_role_alternative(tail):
            return None, None
        if _local_references_object(tail) and any(phrase in _local_compact(tail) for phrase in phrases):
            return None, None
        if _LOCAL_SCOPE_REFERENCE.match(tail):
            continue
        lead = first is not None and first.start() == token.start()
        role_prefix = _LOCAL_ID_LABEL.sub("", prefix).rstrip()
        heading = _LOCAL_OBJECT_LABEL.search(role_prefix)
        exact_heading = _LOCAL_OBJECT_LABEL.fullmatch(role_prefix)
        labeled = _LOCAL_ID_LABEL.fullmatch(prefix) or exact_heading
        explicit = lead or labeled
        if not explicit:
            if prefix.endswith((":", "=")):
                if (subjects and not heading) or _local_compact(prefix.rstrip(" :=")) in phrases:
                    continue
                # 复合标题只能与紧接编号的行内字段相互证明。
                field = _local_first_field(tail)
                compact_field = _local_compact(field)
                if not (_LOCAL_INLINE_FIELD.match(field) or any(compact_field.startswith(p) for p in phrases)):
                    return None, None
                inline_field = compact_field
            else:
                before, after = _local_compact(prefix), _local_compact(tail)
                if heading or any(phrase in after and phrase not in before for phrase in phrases):
                    return None, None
                continue
        declared_type, conflicting, remainder = _local_declared_type(tail)
        if conflicting:
            return None, None
        value_roles = list(_LOCAL_NON_IDENTIFIER_LABEL.finditer(declared_type))
        if value_roles:
            if (
                not (heading or labeled) and not _LOCAL_OBJECT_MENTION.search(declared_type)
                and value_roles[-1].end() == len(declared_type)
            ):
                continue
            return None, None
        relation = _LOCAL_REFERENCE_LABEL.match(tail)
        if relation and tail[relation.end():].lstrip().startswith((":", "=")):
            return None, None
        body = remainder.lstrip(" ,，:=")
        field = _local_first_field(body)
        label = _LOCAL_INLINE_FIELD.match(field)
        if _local_disputes_identity(body):
            return None, None
        if labeled or (lead and declared_type):
            if declared_type and not _LOCAL_OBJECT_LABEL.search(declared_type):
                return None, None
            # 尾注只证明其声明的类型，后续文字仍需独立证明是该编号的事实。
            if body.strip(" .") and not label:
                compact_field = _local_compact(field)
                if not any(compact_field.startswith(p) for p in phrases):
                    return None, None
                inline_field = compact_field
        if lead and tail.strip(" .") and not (
            _LOCAL_OBJECT_LABEL.fullmatch(tail.rstrip(".").rstrip())
            or _LOCAL_OBJECT_LABEL.fullmatch(declared_type)
        ):
            field = _local_first_field(tail)
            if not _LOCAL_INLINE_FIELD.match(field):
                compact_field = _local_compact(field)
                if phrases:
                    if not any(compact_field.startswith(p) for p in phrases):
                        return None, None
                elif declared_type:
                    return None, None
                # 单独查号可用本句中直述的编号，正文仍不能承接到下一句。
                inline_field = compact_field
        subjects.add(token[0])
    if len(subjects) > 1:
        return None, None
    return subjects, inline_field



def _local_identifier_caption(clause: str) -> bool:
    # 无显式编号标签的短标题可提供正文编号，但关系、规范和字段值不充当本件编号。
    text = normalize("NFKC", clause).casefold()
    words = qa_index.WORD.findall(text)
    codes = _local_codes(text)
    return (
        len(words) >= 2 and len(codes) == 1 and words[-1] in codes
        and not re.search(r"[:=]", text)
        and not (_LOCAL_REFERENCE_LABEL.search(text) or _LOCAL_NON_IDENTIFIER_LABEL.search(text))
    )


def _local_value(intent: _LocalField, compact: str) -> bool:
    suffix = MARKER.sub("", compact.partition(intent.phrase)[2]).strip(":=")
    if not suffix or _LOCAL_PROCESS.match(suffix) or _LOCAL_PLACEHOLDER.fullmatch(suffix):
        return False
    if not intent.quantity:
        return True
    value = _LOCAL_TRAILING_NOTE.sub("", _LOCAL_VALUE_PART.split(suffix, maxsplit=1)[0])
    return not _LOCAL_LIMIT_LABEL.search(value) and bool(_LOCAL_NUMBER_VALUE.search(value))


def _local_title_caption(title: str) -> str:
    normalized = normalize("NFKC", title).casefold()
    # 题名前置区位和末尾编号不是事实，只采用最后一个描述性标题段定位。
    parts = re.split(r"(?<![a-z0-9])-|-(?![a-z0-9])|[–—|:]", normalized)
    heading = next(
        (part for part in reversed(parts) if any(word.isalpha() for word in qa_index.WORD.findall(part))),
        title,
    )
    return _local_compact(heading)


def _local_caption_supports(topic: str, title: str, clause: str) -> bool:
    heading = re.sub(r"\([^()]*\)", " ", normalize("NFKC", clause).casefold())
    if "(" in heading or ")" in heading:
        return False
    if topic in _local_compact(heading):
        return True
    # 只对齐主标题类别及其限定语。正文括注和题名区位都不参与类别匹配。
    words = qa_index.WORD.findall(heading)
    for chinese, english in _LOCAL_CAPTION_TYPES:
        role = next((label for label in chinese if label in topic), None)
        if role is None or english.isdisjoint(words):
            continue
        qualifiers = topic.replace(role, "", 1)
        directions = set().union(*(expected for _, expected in _LOCAL_CAPTION_QUALIFIERS))
        adjacent = {
            cue for index, word in enumerate(words) if word in english
            if (cue := next((item for item in reversed(words[max(0, index - 2):index]) if item in directions), ""))
        }
        explicit = any(label in topic for labels, _ in _LOCAL_CAPTION_QUALIFIERS for label in labels)
        for labels, expected in _LOCAL_CAPTION_QUALIFIERS:
            if not explicit and any(f"{label}{role}" in title for label in labels) and not adjacent & expected:
                break
            for label in labels:
                if label in qualifiers and adjacent & expected:
                    qualifiers = qualifiers.replace(label, "")
        else:
            if _LOCAL_CAPTION_GENERIC.fullmatch(qualifiers):
                return True
    return False


@dataclass(frozen=True)
class _LocalPassage:
    source: material.Source
    clause: str
    subjects: set[str]
    boundary: set[str] | None
    local_subjects: set[str]
    inline_field: str | None
    caption: bool


def _local_outer_positions(text: str) -> Iterator[int]:
    yield from _qa_boundaries.outer_positions(text, [])


def _local_top_level_breaks(text: str, separators: re.Pattern[str]) -> Iterator[re.Match[str]]:
    candidates = {separator.start(): separator for separator in separators.finditer(text)}
    for index in _local_outer_positions(text):
        if index in candidates:
            yield candidates[index]


def _local_top_level_commas(text: str) -> Iterator[int]:
    for separator in _local_top_level_breaks(text, _LOCAL_VALUE_PART):
        yield separator.start()


def _local_field_end(text: str, end: int) -> int:
    # 只去掉字段外的分隔区间，保留实际值的关闭符。
    closing = _LOCAL_PAIRED_MARKS.values()
    while end:
        preceding = text[end - 1]
        if preceding in closing or not (preceding.isspace() or category(preceding).startswith("P")):
            break
        end -= 1
    return end


def _local_field_parts(text: str) -> Iterator[str]:
    # 字段头保留在片段中，成对标记内的冒号和数字的千分位都不另开字段。
    boundaries = {comma: comma + 1 for comma in _local_top_level_commas(text)}
    for label in _local_top_level_breaks(text, _LOCAL_ADJACENT_FIELD):
        index = label.start()
        boundary = _local_field_end(text, index)
        if boundary < index or (boundary and text[boundary - 1] in _LOCAL_PAIRED_MARKS.values()):
            boundaries[boundary] = index
    start = 0
    for end, next_start in sorted(boundaries.items()):
        if end < start:
            continue
        if part := text[start:end].strip():
            yield part
        start = next_start
    if part := text[start:].strip():
        yield part


def _local_starts_number_declaration(text: str, *, require_label: bool = False) -> bool:
    text = normalize("NFKC", text).casefold().lstrip()
    identifier = next(_local_code_tokens(text), None)
    if identifier is None:
        return False
    prefix = text[:identifier.start()].rstrip()
    tail = text[identifier.end():].lstrip()
    closing = _LOCAL_CLOSING_BRACKET.get(prefix[-1:])
    if closing and tail.startswith(closing):
        prefix, tail = prefix[:-1].rstrip(), tail[1:].lstrip()
    if not prefix:
        return not require_label and _LOCAL_TYPE_DECLARATION.match(tail) is not None
    role = _LOCAL_ID_LABEL.sub("", prefix).rstrip()
    return bool(_LOCAL_ID_LABEL.fullmatch(prefix) or _LOCAL_OBJECT_LABEL.fullmatch(role))


def _local_has_complete_subject(text: str) -> bool:
    body = normalize("NFKC", text).casefold().rstrip()
    subjects, inline_field = _local_subjects(body, [])
    if not subjects or inline_field is not None:
        return False
    if body[-1].isascii() and body[-1].isalpha():
        # 末尾编号属于词法边界，普通字段引用的编号不会改变已核实主体。
        return any(code.end() == len(body) for code in _local_code_tokens(body))
    return True


def _local_complete_number_declaration(text: str) -> bool:
    if _local_has_complete_subject(text):
        return True
    boundary = max(_local_clause_breaks(text), default=-1)
    return boundary >= 0 and _local_has_complete_subject(text[boundary + 1:])


def _local_ambiguous_dotted_declaration(text: str, period: int) -> bool:
    body = normalize("NFKC", text).casefold()
    offset = len(normalize("NFKC", text[:period]).casefold())
    compound = next((code for code in _local_code_tokens(body) if code.start() < offset < code.end()), None)
    if compound is None:
        return False
    left, right = body[:offset], body[offset + 1:]
    if not (_local_starts_number_declaration(left) and _local_starts_number_declaration(right)):
        return False
    before, _ = _local_subjects(left, [])
    after, _ = _local_subjects(right, [])
    position = offset - compound.start()
    if before != {compound[0][:position]} or after != {compound[0][position + 1:]}:
        return False
    subjects, _ = _local_subjects(body, [])
    return subjects == {compound[0]}


def _local_evidence_sentences(text: str) -> Iterator[tuple[str, bool]]:
    breaks = []
    left = 0
    for separator in _local_top_level_breaks(text, _LOCAL_EVIDENCE_CANDIDATE):
        if separator[0] == ".":
            right = text[separator.end():].split("\n", 1)[0]
            inside_word = _local_has_ascii_word_neighbors(text, separator.start())
            # 同一行的独立声明先结束旧主体，后段归属另行判断。
            if (
                not _local_complete_number_declaration(text[left:separator.start()])
                or not _local_starts_number_declaration(right, require_label=inside_word)
            ):
                continue
        breaks.append(separator)
        left = separator.end()
    start = 0
    independent_declaration = False
    for index, separator in enumerate(breaks):
        end = breaks[index + 1].start() if index + 1 < len(breaks) else len(text)
        if _local_role_alternative(text[separator.end():end].strip()):
            continue
        yield text[start:separator.start()], independent_declaration
        start = separator.end()
        independent_declaration = separator[0] == "."
    yield text[start:], independent_declaration


def _local_clause_breaks(text: str) -> Iterator[int]:
    commas = list(_local_top_level_commas(text))
    for index, comma in enumerate(commas):
        end = commas[index + 1] if index + 1 < len(commas) else len(text)
        part = text[comma + 1:end].strip()
        if _local_role_alternative(part):
            continue
        subjects, _ = _local_subjects(part, [])
        normalized = normalize("NFKC", part).casefold()
        identifier = next(_local_code_tokens(normalized), None)
        reference = _local_references_object(normalized) or (
            identifier is not None and _LOCAL_REFERENCE_LABEL.search(normalized[:identifier.start()])
        )
        if subjects is None or subjects or reference:
            yield comma


def _local_evidence_clauses(text: str) -> Iterator[tuple[str, bool]]:
    for fragment, independent_declaration in _local_evidence_sentences(text):
        start = 0
        for comma in _local_clause_breaks(fragment):
            yield fragment[start:comma], independent_declaration
            start = comma + 1
            independent_declaration = False
        yield fragment[start:], independent_declaration


def _local_passages(match: qa_index.Match, phrases: list[str]) -> list[_LocalPassage]:
    output = []
    for source in match.item.sources:
        for fragment, independent_declaration in _local_evidence_clauses(source.excerpt):
            clause = fragment.strip()
            if not clause:
                continue
            if any(
                separator[0] == "."
                and _local_has_ascii_word_neighbors(clause, separator.start())
                and _local_ambiguous_dotted_declaration(clause, separator.start())
                for separator in _local_top_level_breaks(clause, _LOCAL_EVIDENCE_CANDIDATE)
            ):
                # 两种声明都成立时，保留原文并清空此处归属。
                output.append(_LocalPassage(source, clause, set(), set(), set(), None, False))
                continue
            detected, inline_field = _local_subjects(clause, phrases)
            subjects = detected or set()
            unbound_reference = False
            if not subjects:
                starts = [0, *(comma + 1 for comma in _local_top_level_commas(clause))]
                unbound_reference = any(
                    _LOCAL_UNBOUND_REFERENCE.match(_local_statement_head(clause[start:])) for start in starts
                )
            caption = detected is not None and not unbound_reference and _local_identifier_caption(clause)
            local_subjects = set()
            boundary = subjects or None
            if inline_field is not None:
                local_subjects = subjects
                clause = clause[:next(_local_top_level_commas(clause), len(clause))].rstrip()
            elif caption and not subjects and source.evidence_id is None:
                local_subjects = _local_codes(clause)
            if (
                detected is None or unbound_reference or local_subjects
                or (independent_declaration and not subjects)
            ):
                # 独立声明先结束旧主体，新的归属仍需正文证明。
                boundary = set()
            output.append(_LocalPassage(source, clause, subjects, boundary, local_subjects, inline_field, caption))
    return output


def _local_inline_evidence(
    matches: list[qa_index.Match], question: tuple[str, str],
) -> list[tuple[int, str, set[int | str], tuple[material.Source, ...]]] | None:
    facts: set[tuple[str, str]] = set()
    evidence: list[tuple[int, str, set[int | str], tuple[material.Source, ...]]] = []
    unknown = False
    for index, match in enumerate(matches, 1):
        sources: dict[material.Source, None] = {}
        for source in match.item.sources:
            if source.evidence_id is not None:
                continue
            if source.inline_spans is None:
                # 旧索引只能提示有待核对的同字段内容，不能成为新声明的证明。
                unknown |= any(
                    identifier.answers(question) for raw in source.excerpt.splitlines()
                    if (identifier := _local_inline_identifier(raw.strip())
                        or _local_inline_identifier(raw.strip(), legacy=True)) is not None
                )
                continue
            for start, end in source.inline_spans:
                line = source.excerpt[start:end]
                original = _local_inline_identifier(line)
                identifier = original or _local_inline_identifier(line, legacy=True)
                if identifier is None or not identifier.answers(question):
                    continue
                facts.add((identifier.field, identifier.value))
                if original is not None:
                    # 保留原页与原框，引文只采用已确认归属的原文行。
                    sources[source._replace(excerpt=line, inline_spans=None)] = None
        if sources:
            evidence.append((index, "\n".join(source.excerpt for source in sources), {0}, tuple(sources)))
    if not evidence:
        return None
    # number 仅在完整字段唯一时可作后缀，两个字段的值相同也不能消歧。
    return evidence if len(facts) == 1 and not unknown else []


def _local_evidence(
    prepared: Prepared,
) -> Iterator[tuple[int, str, set[int | str], tuple[material.Source, ...]]]:
    question = REFERENCE.sub("", prepared.question, count=1).strip()
    if inline_question := _local_inline_identifier_question(question):
        evidence = _local_inline_evidence(prepared.matches, inline_question)
        if evidence is not None:
            yield from evidence
            return
    requested = _local_codes(question) or _local_codes(prepared.topic or "")
    field_question = (
        prepared.topic if prepared.topic and RESTATEMENT.fullmatch(question) else question
    )
    questions = _local_fields(field_question)
    fields = _local_requested_fields(questions, prepared.topic, requested)
    phrases = [intent.phrase for intent in fields]
    lookup = bool(requested) and not questions

    candidates = [(match, _local_passages(match, phrases)) for match in prepared.matches]
    document_subjects: dict[int, set[str]] = {}
    local_subjects: dict[int, set[str]] = {}
    uncertain_documents: set[int] = set()
    for match, passages in candidates:
        document_id = match.item.document_id
        known = document_subjects.setdefault(document_id, set())
        inline = local_subjects.setdefault(document_id, set())
        for passage in passages:
            known.update(passage.boundary or ())
            inline.update(passage.local_subjects)
            if (
                passage.boundary is not None and not (passage.boundary or passage.local_subjects)
                and _local_codes(passage.clause)
            ):
                uncertain_documents.add(document_id)

    for index, (match, passages) in enumerate(candidates, 1):
        title = match.item.filename.rsplit(".", 1)[0]
        title_terms = _local_title_caption(title)
        formal = any(source.evidence_id is not None for source in match.item.sources)
        known = document_subjects[match.item.document_id]
        # 原文按段落顺读，不能拿后出现的编号回填先出现的普通事实。
        # 正式证据缺少编号时才定位归属，并优先采用同件已召回正文的编号。
        inherited: set[str] | None = set()
        if formal and match.item.document_id not in uncertain_documents:
            owner = known if len(known) == 1 else (_local_codes(title) if not known else set())
            # 当前正文身份冲突时，正式证据需要直接的归属证明。
            inherited = owner if local_subjects[match.item.document_id] <= owner else set()

        excerpts = []
        sources: dict[material.Source, None] = {}
        answered: set[int | str] = set()
        for passage in passages:
            if passage.boundary is not None:
                inherited = passage.boundary or None
            scope = passage.local_subjects or inherited
            if scope is None or (requested and not (requested & scope)):
                continue
            clause = passage.clause
            declared = passage.local_subjects or passage.boundary
            if lookup and declared and requested & declared:
                excerpts.append(clause)
                sources[passage.source] = None
                answered.update(requested & declared)
                continue
            if _LOCAL_UNAVAILABLE.search(normalize("NFKC", clause).casefold()):
                continue
            fact_clause = clause
            if passage.source.evidence_id is None:
                visible = list(_local_outer_positions(clause))
                compact = _local_compact("".join(clause[index] for index in visible))
                end = visible[-1] + 1 if visible else 0
                if MARKER.sub("", clause[end:]).strip():
                    fact_clause = clause[:end].rstrip()
            else:
                compact = _local_compact(clause)
            inherited_field = _LOCAL_CURRENT_OBJECT.sub("", compact, count=1)
            covered = set()
            uses_identity = False
            for number, intent in enumerate(fields):
                if intent.subjects and (not scope or not scope <= intent.subjects):
                    continue
                inline_field = passage.inline_field
                if inline_field is not None and not inline_field.startswith(intent.phrase):
                    continue
                title_match = intent.title_topic is not None and (
                    (intent.title_topic and intent.title_topic in title_terms)
                    or (not intent.title_topic and (requested or prepared.topic is not None))
                )
                caption = passage.caption and (
                    (intent.title_topic and _local_caption_supports(intent.title_topic, title_terms, clause))
                    or (not intent.title_topic and bool(intent.subjects & _local_codes(clause)))
                )
                identifier = title_match and (
                    caption or (bool(passage.subjects) and intent.phrase in _LOCAL_GENERIC_ID_FIELDS)
                )
                field_bound = (
                    passage.source.evidence_id is not None or bool(passage.subjects) or not scope
                    or inherited_field.startswith(intent.phrase)
                )
                if identifier or (field_bound and _local_value(intent, compact)):
                    covered.add(number)
                    uses_identity = uses_identity or bool(identifier)
            if covered:
                excerpts.append(clause if uses_identity else fact_clause)
                sources[passage.source] = None
                answered.update(covered)
        if excerpts:
            yield index, "\n".join(excerpts), answered, tuple(sources)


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
        self.started = perf_counter()
        self.attempt = 1
        self.first_failure: tuple[float, str] | None = None
        self.retrieval_reason: str | None = None
        self.retrieval_complete = False
        self.retrieval_result: tuple[str, str, float] | None = None
        self.terminal_logged = False
        self.local_elapsed = 0.0
        self.eligibility_elapsed = 0.0
        self.vector_elapsed = 0.0
        self.vector_authorize_elapsed = 0.0
        self.ranking_elapsed = 0.0
        self.index_wait = 0.0
        self.external_vector = 0.0
        self.first_sent = False
        self.phase = "eligibility"
        self.request = request
        self.credentials = credentials
        self.space_id = space_id
        self.inline_changes: qa_index.InlineIndexChanges | None = getattr(
            request.app.state, "inline_index_changes", None
        )
        self.index_generation = self.inline_changes.current() if self.inline_changes else 0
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
        *,
        deadline: float | None = None,
    ) -> tuple[str | None, dict[int, qa_index.Stamp]]:
        if parent_id is None:
            return None, {}
        parent = db.scalar(
            visible_questions(context, self.space_id).where(Question.id == parent_id)
        )
        if parent is None:
            raise service.unavailable()
        qa_index.cap_statement(db, deadline)
        expected = {
            row.document_id: qa_index.Stamp(
                row.recognition_id, row.document_version, row.fact_revision
            )
            for row in db.scalars(
                select(QuestionBasis).where(QuestionBasis.question_id == parent_id)
            )
        }
        if expected:
            qa_index.cap_statement(db, deadline)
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
            qa_index.cap_statement(db, deadline)
            citations = db.scalars(select(Citation).where(Citation.question_id == parent_id)).all()
            document_ids = {row.document_id for row in citations}
            qa_index.cap_statement(db, deadline)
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
                if row.evidence_id is not None:
                    qa_index.cap_statement(db, deadline)
                    if review_service.reference(
                        db, context, row.document_id, row.evidence_id,
                    )["corrected"]:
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
        deadline: float,
    ) -> str:
        visible = visible_questions(context, self.space_id)
        while uses_prior_topic(question):
            qa_index.cap_statement(db, deadline)
            ancestor = db.scalar(visible.where(Question.id == parent_id))
            if ancestor is None:
                raise changed()
            previous = ancestor.parent_question_id
            if previous is None or previous >= parent_id:
                break
            parent_id = previous
            qa_index.cap_statement(db, deadline)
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
        try:
            with self.factory() as db:
                limit_lock_wait(db)
                qa_index.cap_statement(db, perf_counter() + 2)
                self.keep(db, prepared)
        except (PoolTimeout, qa_index.RetrievalTimeout):
            raise changed() from None
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) in {"55P03", "57014"}:
                raise changed() from None
            raise
        yield

    def prepare(self, question: str, parent_id: int | None = None) -> Prepared:
        self.deferred_observations: list[Callable[[], None]] = []
        outcome = "failed"
        ended = None
        try:
            prepared = self.retrieve(question, parent_id)
            self.check_local_budget()
            if self.deferred_observations:
                self.phase = "observation"
            # 召回事务已经释放。同步提交本身仍占用同一次检索的预算。
            while self.deferred_observations:
                self.check_local_budget()
                submit = self.deferred_observations.pop(0)
                try:
                    submit()
                except Exception:
                    self.check_local_budget()
                    raise
            ended = perf_counter()
            self.check_local_budget(ended)
            outcome = "complete"
            return prepared
        except (qa_index.RetrievalTimeout, PoolTimeout) as error:
            outcome = "pool_timeout" if isinstance(error, PoolTimeout) else "ranking_timeout"
            self.retrieval_reason = (
                "pool_contention" if isinstance(error, PoolTimeout) else "retrieval_timeout"
            )
            raise HTTPException(409, RETRIEVAL_ERROR, headers=service.NO_STORE) from None
        except DBAPIError as error:
            sqlstate = getattr(error.orig, "sqlstate", None)
            if sqlstate == "40001":
                outcome = "sources_changed"
                self.retrieval_reason = "sources_changed"
                raise changed() from None
            if sqlstate not in {"55P03", "57014"}:
                raise
            outcome = "ranking_timeout"
            self.retrieval_reason = "retrieval_timeout"
            raise HTTPException(409, RETRIEVAL_ERROR, headers=service.NO_STORE) from None
        except HTTPException as error:
            outcome = f"http_{error.status_code}"
            self.retrieval_reason = self.failure_reason(error)
            raise
        finally:
            finished = ended if ended is not None else perf_counter()
            if outcome != "complete":
                if self.first_failure is None:
                    self.first_failure = finished - self.started, self.phase
                # 仅移交已发生模型调用留下的审计并归还预留容量，清退不能改判失败。
                for submit in self.deferred_observations:
                    try:
                        submit()
                    except BaseException:  # noqa: BLE001 - 清退不能替换已经确定的请求失败。
                        logger.warning("qa_observation_submit_failed phase=%s", self.phase)
                self.deferred_observations.clear()
                self.freeze_retrieval(outcome, perf_counter())

    def freeze_retrieval(self, outcome: str, ended: float) -> None:
        elapsed = ended - self.started
        self.local_elapsed = max(0, elapsed - self.index_wait - max(0, self.external_vector))
        self.retrieval_result = outcome, self.phase, elapsed
        self.retrieval_complete = outcome == "complete"

    def handoff_retrieval(self) -> None:
        # 在实际交给答复或 SSE 前冻结计时，日志留到终态再同步写入。
        ended = perf_counter()
        if ended >= self.local_deadline():
            if self.first_failure is None:
                self.first_failure = ended - self.started, self.phase
            self.retrieval_reason = "retrieval_timeout"
            self.freeze_retrieval("ranking_timeout", ended)
            raise HTTPException(409, RETRIEVAL_ERROR, headers=service.NO_STORE)
        self.freeze_retrieval("complete", ended)

    def local_deadline(self) -> float:
        return self.started + LOCAL_RETRIEVAL_SECONDS + self.index_wait + max(0, self.external_vector)

    def check_local_budget(self, now: float | None = None) -> None:
        if (perf_counter() if now is None else now) >= self.local_deadline():
            raise qa_index.RetrievalTimeout

    def measure_external(self, seconds: float) -> None:
        self.external_vector += seconds

    def verify_snapshot(
        self, db: Session, pending: Prepared, sources: dict[int, qa_index.Stamp], deadline: float
    ) -> PermissionContext:
        qa_index.cap_statement(db, deadline)
        context = self.access(db)
        qa_index.cap_statement(db, deadline)
        if self.config(db, context) != pending.config:
            raise changed()
        if pending.parent_id is not None:
            qa_index.cap_statement(db, deadline)
            if self.parent(db, context, pending.parent_id, deadline=deadline) != (
                pending.parent_question, pending.basis,
            ):
                raise changed()
        if sources:
            qa_index.cap_statement(db, deadline)
            if qa_index.source_stamps(
                db, context.selected_workspace(), set(sources), context, self.space_id
            ) != sources:
                raise changed()
        if perf_counter() >= deadline:
            raise qa_index.RetrievalTimeout
        return context

    def await_indexes(
        self,
        pending: Prepared,
        revision: str,
        batch: qa_index.IndexBatch,
        expected: dict[int, qa_index.Stamp],
        deadline: float,
    ) -> None:
        attempted_sleep = 0.0
        probes = 0.0
        poll_interval = 0.175
        outcome = "timeout"
        logger.info("qa_index_wait_started existing=%d enqueued=%d", batch.existing, batch.enqueued)
        try:
            notify_inline = getattr(self.request.app.state, "notify_inline_index", None)
            if notify_inline is not None:
                notify_inline()
            while True:
                waiting_started = perf_counter()
                remaining_wait = deadline - waiting_started
                if remaining_wait > 0 and self.inline_changes is not None:
                    # SQLite 内联消费提交后唤醒，等待时不争用 Worker 的单连接池。
                    self.index_generation = self.inline_changes.wait(self.index_generation, remaining_wait)
                    waited = perf_counter() - waiting_started
                    self.index_wait += waited
                    attempted_sleep += waited
                elif remaining_wait > 0:
                    # 调度已确认索引未就绪，首次休眠后才需要重新探测。
                    sleep(min(poll_interval, remaining_wait))
                    waited = perf_counter() - waiting_started
                    self.index_wait += waited
                    attempted_sleep += waited
                    poll_interval = min(1.75, poll_interval * 1.8)
                iteration_started = perf_counter()
                last_probe = iteration_started >= deadline
                self.check_local_budget()
                try:
                    with self.factory() as db:
                        # 异步等待到期只做一次本地限时读，核对最后一次休眠期间的提交。
                        qa_index.cap_statement(db, self.local_deadline())
                        try:
                            ready, failed = qa_index.index_batch_status(db, revision, batch)
                        except DBAPIError as error:
                            if getattr(error.orig, "sqlstate", None) != "57014":
                                raise
                            outcome = "cancelled"
                            break
                        self.check_local_budget()
                        if ready:
                            outcome = "ready"
                            return
                        if failed:
                            outcome = "failed"
                            break
                finally:
                    probes += perf_counter() - iteration_started
                if last_probe:
                    break
                self.check_local_budget()
        finally:
            logger.info(
                "qa_index_wait elapsed_ms=%.3f probe_ms=%.3f existing=%d enqueued=%d status=%s",
                attempted_sleep * 1000,
                probes * 1000,
                batch.existing,
                batch.enqueued,
                outcome,
            )
        self.check_local_budget()
        with self.factory() as db:
            self.verify_snapshot(db, pending, expected, self.local_deadline())
        self.check_local_budget()
        raise HTTPException(409, INDEX_ERROR, headers=service.NO_STORE)

    @contextmanager
    def eligibility_session(self) -> Iterator[Session]:
        for attempt in (1, 2):
            self.check_local_budget()
            self.attempt = attempt
            with self.factory() as db:
                engine = db.get_bind()
                if not isinstance(engine, Engine):
                    with db.begin():
                        yield db
                    return
                try:
                    pooled = checkout_with_pool_evidence(engine)
                except UnacquiredPoolTimeout:
                    now = perf_counter()
                    if attempt == 1:
                        self.first_failure = now - self.started, self.phase
                    retry = attempt == 1 and now < self.local_deadline()
                    logger.warning(
                        "qa_attempt attempt=%d status=failed reason=pool_contention "
                        "phase=eligibility elapsed_ms=%.3f retry=%s",
                        attempt, (now - self.started) * 1000, str(retry).lower(),
                    )
                    if not retry:
                        raise
                    continue
                # 引擎连接事件、建事务、权限、查询和清退均在捕获范围之外。
                try:
                    self.check_local_budget()
                    connection = Connection(engine, connection=pooled)
                except BaseException:
                    pooled.close()
                    raise
                with connection:
                    db.bind = connection
                    with db.begin():
                        yield db
                return

    def retrieve(self, question: str, parent_id: int | None) -> Prepared:
        with self.eligibility_session() as db:
            qa_index.cap_statement(db, self.local_deadline())
            context = self.access(db)
            qa_index.cap_statement(db, self.local_deadline())
            parent, parent_basis = self.parent(db, context, parent_id, deadline=self.local_deadline())
            if parent_id is not None:
                qa_index.cap_statement(db, self.local_deadline())
            config = self.config(db, context)
            self.check_local_budget()
            if parent_id is not None and parent is not None and uses_prior_topic(question):
                topic = self.prior_topic(db, context, parent_id, parent, self.local_deadline())
            else:
                topic = None
            pending = Prepared(config, question, parent_id, parent, basis=parent_basis, topic=topic)
            parent_documents = None
            if topic is not None:
                qa_index.cap_statement(db, self.local_deadline())
                parent_documents = set(
                    db.scalars(
                        select(Citation.document_id).where(Citation.question_id == parent_id)
                    )
                )
                if not parent_documents:
                    return pending
            if not (self.gateway.embedding_available(config) or self.gateway.mock_mode):
                raise ModelUnavailable
            revision = self.gateway.embedding_revision(config)
            batch = qa_index.schedule_readable(
                db, context, self.space_id, revision, parent_documents, deadline=self.local_deadline(),
            )
            self.check_local_budget()
            if not batch.has_eligible:
                return pending
        self.eligibility_elapsed = perf_counter() - self.started
        self.phase = "index_wait"
        wait_deadline = perf_counter() + INDEX_WAIT_SECONDS
        waited_sources: dict[int, qa_index.Stamp] = {}
        while batch.sources:
            self.check_local_budget()
            waited_sources.update(batch.sources)
            self.await_indexes(pending, revision, batch, waited_sources, wait_deadline)
            self.check_local_budget()
            if not batch.more:
                break
            with self.factory.begin() as db:
                current = self.verify_snapshot(db, pending, waited_sources, self.local_deadline())
                batch = qa_index.schedule_readable(
                    db, current, self.space_id, revision, parent_documents, deadline=self.local_deadline(),
                )
                self.check_local_budget()

        query = None
        self.phase = "query_vector"
        vector_authority_budget: float | None = None
        wire_authority_deadline: float | None = None

        def transport_preflight() -> None:
            nonlocal vector_authority_budget
            started = perf_counter()
            self.check_local_budget(started)
            vector_authority_budget = self.local_deadline() - started

        @contextmanager
        def authorize_budget() -> Iterator[None]:
            nonlocal vector_authority_budget, wire_authority_deadline
            started = perf_counter()
            if self.gateway.uses_local_embeddings:
                vector_authority_budget = self.local_deadline() - started
            if vector_authority_budget is None or vector_authority_budget <= 0:
                raise qa_index.RetrievalTimeout
            wire_authority_deadline = started + vector_authority_budget
            try:
                yield
            finally:
                elapsed = perf_counter() - started
                self.vector_authorize_elapsed += elapsed
                vector_authority_budget -= elapsed
            if vector_authority_budget <= 0:
                raise qa_index.RetrievalTimeout

        @contextmanager
        def authorize_vector() -> Iterator[None]:
            deadline = wire_authority_deadline
            if deadline is None:
                raise qa_index.RetrievalTimeout
            with self.factory() as db:
                self.verify_snapshot(db, pending, waited_sources, deadline)
            if perf_counter() >= deadline:
                raise qa_index.RetrievalTimeout
            yield

        if self.gateway.embedding_available(config):
            self.check_local_budget()
            query_text = f"{topic}\n{question}" if topic is not None else question
            vector_started = perf_counter()
            try:
                (query,) = self.gateway.embeddings(
                    config,
                    [query_text],
                    authorize=authorize_vector,
                    local_timeout=min(0.3, self.local_deadline() - perf_counter()),
                    network_time=self.measure_external,
                    transport_preflight=transport_preflight,
                    authorize_budget=authorize_budget,
                    deferred_observations=self.deferred_observations,
                )
            except ModelUnavailable:
                # 向量失败已在网关落盘，仍可在同一授权范围执行词法检索。
                pass
            finally:
                self.vector_elapsed = perf_counter() - vector_started - max(0, self.external_vector)

        self.phase = "ranking"
        self.check_local_budget()
        ranking_started = perf_counter()
        try:
            with self.factory() as db:
                if db.get_bind().dialect.name == "postgresql":
                    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                deadline = self.local_deadline()
                context = self.verify_snapshot(db, pending, waited_sources, deadline)
                # 起始阶段已经补齐可用索引，排序只读取同一快照仍有效的授权片段。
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
        finally:
            self.ranking_elapsed = perf_counter() - ranking_started
        self.check_local_budget()
        if topic is not None:
            matches = [match for match in matches if supports_followup(question, match)]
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

    def local_answer(self, prepared: Prepared) -> tuple[Prepared, str]:
        available = list(_local_evidence(prepared))
        selected: dict[int, tuple[str, tuple[material.Source, ...]]] = {}
        answered: set[int | str] = set()
        # 先覆盖不同字段，再用余下名额补充相关证据。标号沿用检索数组位置。
        for index, excerpt, fields, sources in available:
            if fields - answered:
                selected[index] = (excerpt, sources)
                answered.update(fields)
            if len(selected) == 3:
                break
        for index, excerpt, _, sources in available:
            if len(selected) == 3:
                break
            selected.setdefault(index, (excerpt, sources))
        if not selected:
            return prepared, NO_EVIDENCE

        # 仍保留原编号与完整新鲜度基准，只保存本地答案实际采用的原始证据。
        matches = [
            replace(match, item=replace(match.item, sources=selected[index][1]))
            if index in selected else match
            for index, match in enumerate(prepared.matches, 1)
        ]
        answer = "\n".join(
            f"{MARKER.sub(lambda marker: f'［{marker[1]}］', excerpt)}[{index}]"
            for index, (excerpt, _) in sorted(selected.items())
        )
        return replace(prepared, matches=matches), answer

    def record_first(self, protocol: str) -> None:
        if not self.first_sent:
            logger.info(
                "qa_first elapsed_ms=%.3f protocol=%s",
                (perf_counter() - self.started) * 1000,
                protocol,
            )
            self.first_sent = True

    @staticmethod
    def failure_reason(error: BaseException | None) -> str:
        if isinstance(error, PoolTimeout):
            return "pool_contention"
        if isinstance(error, HTTPException):
            if error.detail == INDEX_ERROR:
                return "index_not_ready"
            if error.detail == CHANGED_ERROR:
                return "sources_changed"
            if error.detail == RETRIEVAL_ERROR:
                return "retrieval_timeout"
            if error.status_code in {401, 403, 404}:
                return "access_denied"
        return "model_unavailable" if isinstance(error, ModelUnavailable) else "interrupted"

    def record_complete(self, protocol: str, status: str, error: BaseException | None = None) -> None:
        if self.terminal_logged:
            return
        self.terminal_logged = True
        level = INFO if status == "complete" else WARNING
        ended = perf_counter()
        elapsed = ended - self.started
        if status != "complete" and self.first_failure is None:
            self.first_failure = elapsed, self.phase
        first_elapsed, first_phase = self.first_failure or (-0.001, "none")
        if self.retrieval_result is None:
            self.freeze_retrieval("failed", ended)
        assert self.retrieval_result is not None
        outcome, phase, retrieval_elapsed = self.retrieval_result
        logger.log(
            INFO if outcome == "complete" else WARNING,
            "qa_retrieval local_ms=%.3f index_wait_ms=%.3f external_vector_ms=%.3f "
            "total_preflight_ms=%.3f status=%s phase=%s "
            "eligibility_ms=%.3f vector_local_ms=%.3f vector_auth_ms=%.3f ranking_ms=%.3f",
            self.local_elapsed * 1000,
            self.index_wait * 1000,
            max(0, self.external_vector) * 1000,
            retrieval_elapsed * 1000,
            outcome,
            phase,
            (retrieval_elapsed if phase == "eligibility" else self.eligibility_elapsed) * 1000,
            self.vector_elapsed * 1000,
            self.vector_authorize_elapsed * 1000,
            self.ranking_elapsed * 1000,
        )
        logger.log(
            level,
            "qa_complete elapsed_ms=%.3f protocol=%s status=%s",
            elapsed * 1000,
            protocol,
            status,
        )
        logger.log(
            level,
            "qa_attempt_final protocol=%s attempt=%d retried=%s status=%s reason=%s phase=%s "
            "first_failure_ms=%.3f first_failure_phase=%s "
            "local_ms=%.3f index_wait_ms=%.3f external_vector_ms=%.3f timely=%s",
            protocol, self.attempt, str(self.attempt > 1).lower(), status,
            "none" if status == "complete" else self.retrieval_reason or self.failure_reason(error),
            self.phase, first_elapsed * 1000, first_phase,
            self.local_elapsed * 1000, self.index_wait * 1000, max(0, self.external_vector) * 1000,
            str(self.retrieval_complete and self.local_elapsed <= TIMELY_RETRIEVAL_SECONDS).lower(),
        )

    def ask(self, question: str) -> dict[str, Any]:
        prepared = self.prepare(question)
        self.handoff_retrieval()
        self.phase = "answer"
        if not prepared.matches or self.gateway.mock_mode:
            prepared, answer = self.local_answer(prepared)
        else:
            answer = self.gateway.answer(
                prepared.config,
                question,
                prepared.excerpts(),
                authorize=partial(self.outbound, prepared),
                structured=True,
            )
        self.phase = "save"
        return self.save(prepared, answer)

    def publishable(self, prepared: Prepared) -> None:
        with self.outbound(prepared):
            pass

    async def events(self, prepared: Prepared) -> AsyncGenerator[str, None]:
        status = "interrupted"
        failure = None
        try:
            self.phase = "answer"
            if not prepared.matches or self.gateway.mock_mode:
                local, answer = self.local_answer(prepared)
                self.phase = "save"
                result = await run_in_threadpool(self.save, local, answer)
                if prepared.matches:
                    self.record_first("sse")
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
                            self.record_first("sse")
                            yield event("delta", {"text": publish})
                self.phase = "save"
                result = await run_in_threadpool(self.save, prepared, answer)
                if held:
                    self.record_first("sse")
                    yield event("delta", {"text": held})
            self.record_first("sse")
            status = "complete"
            yield event("done", result)
        except (HTTPException, ModelUnavailable, PoolTimeout) as error:
            failure = error
            status = "failed"
            yield event("error", {"message": "问答未完成，请重新提问"})
        finally:
            self.record_complete("sse", status, failure)


class QuestionStream(StreamingResponse):
    def __init__(self, action: AskRequest, prepared: Prepared) -> None:
        self.action = action
        self.events = action.events(prepared)
        super().__init__(
            self.events, media_type="text/event-stream",
            headers={**service.NO_STORE, "X-Accel-Buffering": "no"},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with aclosing(self.events):
                await super().__call__(scope, receive, send)
        finally:
            # 若客户端在开始迭代前断开，生成器本身不会运行终态代码。
            self.action.record_complete("sse", "interrupted")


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
        result = await run_in_threadpool(action.ask, form.question)
    except ModelUnavailable as error:
        action.record_complete("sync", "failed", error)
        raise HTTPException(503, MODEL_ERROR, headers=service.NO_STORE) from None
    except PoolTimeout as error:
        action.record_complete("sync", "failed", error)
        raise HTTPException(409, RETRIEVAL_ERROR, headers=service.NO_STORE) from None
    except BaseException as error:
        action.record_complete("sync", "failed", error)
        raise
    action.record_first("sync")
    action.record_complete("sync", "complete")
    return result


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
        action.handoff_retrieval()
    except ModelUnavailable as error:
        action.record_complete("sse", "failed", error)
        raise HTTPException(503, MODEL_ERROR, headers=service.NO_STORE) from None
    except BaseException as error:
        action.record_complete("sse", "failed", error)
        raise
    return QuestionStream(action, prepared)
