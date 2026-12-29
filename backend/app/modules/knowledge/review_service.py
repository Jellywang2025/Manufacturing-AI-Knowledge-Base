import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import pairwise
from typing import Any
from unicodedata import east_asian_width, normalize
from uuid import uuid4

from fastapi import HTTPException, Response
from sqlalchemy import Select, literal, select
from sqlalchemy.orm import Session

from app.core.pagination import HistoryFilters, Page
from app.core.policy import (
    PermissionContext,
    current_web_credential_condition,
    require_fresh_web_authority,
)
from app.modules.knowledge import service
from app.modules.knowledge.models import Document
from app.modules.knowledge.ocr_release import other_labeled_field_lines
from app.modules.knowledge.permissions import (
    MANAGE,
    current_operation_condition,
    formal_document_condition,
    readable_documents,
)
from app.modules.knowledge.review_extraction import (
    CONDITION_CONTEXT,
    CONDITION_LEAD,
    CONFLICTING_VALUES,
    DATE,
    DATE_FIELDS,
    DELIVERY_SCOPE,
    LABELS,
    NUMBER,
    OBLIGATION_START,
    OTHER_DATE,
    TITLE,
    CandidateLine,
    Fact,
    calendar_value,
    commercial_fact,
    correction_value,
    delivery_fact,
    extract,
    normalized,
    numeric_field,
    page_lines,
    recalculated,
    selected_source_value,
)
from app.modules.knowledge.review_models import (
    CalibrationLog,
    FormalEvidence,
    RecognitionJob,
    ReviewFact,
)
from app.modules.knowledge.review_types import (
    RecognitionPage,
    ReviewDecision,
    SourceAnchor,
    SourceLine,
)
from app.modules.system.models import User, as_utc

MASKED_DIGIT = r"[\d?█■□�]"
DATE_SPAN = re.compile(
    rf"{DATE.pattern}|(?<!\d)\d{{4}}-\d{{2}}-\d{{2}}(?!\d)"
    rf"|{MASKED_DIGIT}{{4}}\s*年\s*{MASKED_DIGIT}{{1,2}}\s*月\s*"
    rf"{MASKED_DIGIT}{{1,2}}\s*[日号]"
)
DATE_UNCERTAIN = re.compile(
    r"待定|未确定|(?:待|需|须).{0,12}(?:确认|核实|核验|核对)|(?:是否|能否)(?:属实|正确|准确|确定|确认)"
)
DATE_VOID = re.compile(r"作废|废止|取消|不再适用")
DATE_CLAUSE_SEPARATOR = ",，;；。"
DATE_CLAUSE_BOUNDARY = rf"[{DATE_CLAUSE_SEPARATOR}]"
AFTER_DATE_CLAUSE = (
    r"(?:(?<=\d[日号])|(?<=\d\s[日号])|(?<=\d{4}-\d{2}-\d{2})"
    r"|(?<=[货毕])|(?<=交付)|(?<=送达)|(?<=完成)"
    r"|(?<=作废)|(?<=废止)|(?<=取消)|(?<=不再适用)|(?<=待定))"
)
UNRELATED_DATE_LABEL = r"(?:实付|付款|支付|签订|签署|签收|验收|结算|发票)(?:日期|时间|日|期限)"
OTHER_DATE_LABEL = re.compile(
    rf"{UNRELATED_DATE_LABEL}"
    rf"(?:[:=为是])?(?:(?:已|仍)?(?:{DATE_VOID.pattern}|{DATE_UNCERTAIN.pattern}))?$"
)
PROVISIONAL_DATE = r"(?<!预计)(?<!预期)(?<!计划)(?<!暂定)(?<!拟定)(?<!要求)"
DATE_ORIGIN_LABELS = {
    "delivery_date": r"(?:约定(?:交货|交付|供货|到货)|交货|交付|供货)(?:日期|时间|日|期限)",
    "actual_arrival_date": r"实际(?:到货|送达)(?:日期|时间|日)",
    "completion_deadline": r"(?:全部)?(?:供货|交货|交付|到货|完成)截止(?:日期|时间|日|期限)",
}
PROVISIONAL_DATE_LABEL = (
    r"(?:预计|预期|计划|暂定|拟定|要求)(?:交货|交付|供货|到货|送达)(?:日期|时间|日|期限)"
)
DATE_LABELS_IN_COLUMNS = "|".join(
    [*DATE_ORIGIN_LABELS.values(), PROVISIONAL_DATE_LABEL, UNRELATED_DATE_LABEL]
)
DATE_COLUMN_LABEL = re.compile(rf"(?:本?合同)?(?:{DATE_LABELS_IN_COLUMNS})")
DATE_COLUMN_GAP = re.compile(r"\s{2,}(?:,\s*)?")
DATE_LABEL_MODIFIER = re.compile(r"(?:约定|要求|预计|预期|计划|暂定|拟定|承诺|确认|否认|认定)$")
DATE_SENTENCE_BOUNDARY = re.compile(rf"[;；。]|{AFTER_DATE_CLAUSE}\s{{2,}}")
DATE_COLUMN_BOUNDARY = re.compile(rf"{DATE_CLAUSE_BOUNDARY}|{DATE_SENTENCE_BOUNDARY.pattern}")
ARRIVAL_NEGATION = r"否认|(?:未|不|没(?:有)?|无|并非)(?:于|在|按|实际|曾|能|会|完成|到货|送达)"
DATE_CONDITION_START = re.compile(
    r"^(?:只有|仅当|唯有|一旦|倘(?:若)?|假如|若(?!干)|除非|如需|如果)"
)
MISSING_DELIVERY_DATE = re.compile(
    r"((?:应当?|须|必须|约定)(?:在|于))(?=\s*(?:交货|交付|供货|到货|送达))"
)
MISSING_ARRIVAL_DATE = re.compile(
    r"(?:已|实际)(?:于|在)(?=\s*(?:实际)?(?:到货|送达))"
    rf"|(?:{DATE_ORIGIN_LABELS['actual_arrival_date']})(?:[:=为是])?\s*$"
)


class DateSourceNeeded(Exception):
    def __init__(
        self, document: Document, pages: set[int], decisions: list[ReviewDecision]
    ) -> None:
        self.document = document
        self.pages = pages
        self.decisions = decisions


def writable_document(
    db: Session,
    context: PermissionContext,
    document_id: int,
    *,
    lock: bool = True,
) -> Document:
    # 与资料授权写入使用相同的加锁次序，再按当前岗位和逐件阅读权复查。
    document = service.readable_document(db, context, document_id)
    if lock:
        service.space_for(db, context, document.space_id, lock=True, operation=MANAGE)
        db.scalar(select(Document.id).where(Document.id == document_id).with_for_update())
    if not db.scalar(select(current_operation_condition(context, MANAGE))):
        raise service.unavailable()
    if lock:
        # 空间和资料行锁之后再锁定原会话。外部识别、原件读取走无锁分支。
        require_fresh_web_authority(db, context, MANAGE)
    return service.readable_document(db, context, document_id)


def facts_query(document_id: int) -> Select[tuple[ReviewFact]]:
    return select(ReviewFact).where(ReviewFact.document_id == document_id).order_by(ReviewFact.id)


def item_view(item: ReviewFact, document: Document, *, can_review: bool) -> dict[str, Any]:
    value = item.data
    return {
        **value,
        "id": item.id,
        "document_id": document.id,
        "filename": document.filename,
        "revision": item.revision,
        "can_review": can_review,
        "requires_source": not value.get("evidence")
        or (
            (value.get("conflicting_evidence") or value["reason"] == CONFLICTING_VALUES)
            and not value.get("dependencies")
        ),
        "kind": "PENDING" if value["status"] == "PENDING" else "SAMPLE",
    }


def review_queue(db: Session, context: PermissionContext, space_id: int) -> list[dict[str, Any]]:
    service.space_for(db, context, space_id)
    can_review = bool(db.scalar(select(current_operation_condition(context, MANAGE))))
    readable = readable_documents(context).where(Document.space_id == space_id).subquery()
    pairs = db.execute(
        select(ReviewFact, Document)
        .join(Document, Document.id == ReviewFact.document_id)
        .join(readable, readable.c.id == Document.id)
        .where(ReviewFact.active)
        .order_by(ReviewFact.id.desc())
    )
    return [item_view(item, document, can_review=can_review) for item, document in pairs]


def indexed_row(db: Session, row: ReviewFact, value: Fact) -> None:
    if not row.active or value.value is None or value.status == "PENDING":
        row.current_evidence_id = None
        return
    content = {
        "field": value.field,
        "label": value.label,
        "value": value.value,
        "evidence": [line.model_dump(mode="json") for line in value.evidence],
        "context": [line.model_dump(mode="json") for line in value.context],
        "dependencies": value.dependencies,
        "continuation_confirmed": value.continuation_confirmed,
        "goods_owner": value.goods_owner,
    }
    existing = db.get(FormalEvidence, row.current_evidence_id) if row.current_evidence_id else None
    if existing is None or existing.data != content:
        revision = FormalEvidence(document_id=row.document_id, field=row.field, data=content)
        db.add(revision)
        db.flush()
        row.current_evidence_id = revision.id


def log_change(
    db: Session,
    row: ReviewFact,
    old: Fact | None,
    new: Fact | None,
    operation: str,
    actor_id: int | None,
    old_evidence_id: int | None,
) -> None:
    previous, next_value = old.value if old else None, new.value if new else None
    current = new or old
    assert current is not None
    db.add(
        CalibrationLog(
            document_id=row.document_id,
            field=row.field,
            operation_id=operation,
            actor_id=actor_id,
            data={
                "label": current.label,
                "old_value": previous,
                "new_value": next_value,
                "old_evidence_id": old_evidence_id,
                "new_evidence_id": row.current_evidence_id,
                "old_status": old.status if old else None,
                "new_status": new.status if new else None,
                "old_continuation_confirmed": old.continuation_confirmed if old else None,
                "new_continuation_confirmed": new.continuation_confirmed if new else None,
                "old_goods_owner": old.goods_owner if old else None,
                "new_goods_owner": new.goods_owner if new else None,
            },
        )
    )


def set_fact(db: Session, row: ReviewFact, value: Fact) -> None:
    payload = value.model_dump(mode="json")
    if row.data != payload:
        if row.id is not None:
            row.revision += 1
        row.data = payload
    indexed_row(db, row, value)


def recompute(
    db: Session,
    rows: dict[str, ReviewFact],
    changed: set[str],
    operation: str,
    *,
    log: bool,
    formulas: dict[str, Fact] | None = None,
    reviewed: set[str] | None = None,
) -> None:
    for row in rows.values():
        if not row.active or (reviewed and row.field in reviewed):
            continue
        previous = Fact.model_validate(row.data) if row.data else None
        current = (formulas or {}).get(row.field) or previous
        if current is None:
            continue
        if row.field not in (formulas or {}) and not changed.intersection(current.dependencies):
            continue
        if row.manual and current.status == "PENDING":
            continue
        inputs = [
            Fact.model_validate(rows[key].data) if key in rows and rows[key].active else None
            for key in current.dependencies
        ]
        result = recalculated(current, inputs)
        preserves_review = False
        if row.manual and previous is not None and previous.value is not None:
            approved = recalculated(current, inputs, reviewed_amount=True)
            if approved.value is not None and Decimal(approved.value) == Decimal(previous.value):
                # 改换输入的原文框仍沿用金额裁定，重建派生证据的坐标。
                preserves_review = True
                result = approved.model_copy(
                    update={
                        "value": previous.value,
                        "status": previous.status,
                        "reason": previous.reason,
                    }
                )
        old_evidence_id = row.current_evidence_id
        if (
            previous is None
            or previous.value != result.value
            or previous.evidence != result.evidence
        ):
            row.manual = preserves_review
        elif row.manual:
            continue
        set_fact(db, row, result)
        if log and previous != result:
            log_change(db, row, previous, result, operation, None, old_evidence_id)


def publish_scan(db: Session, document: Document, facts: Sequence[Fact], *, rescan: bool) -> None:
    rows = {row.field: row for row in db.scalars(facts_query(document.id))}
    seen = {item.field for item in facts}
    operation = str(uuid4())
    previous = {row.field: Fact.model_validate(row.data) for row in rows.values() if row.active}
    previous_refs = {row.field: row.current_evidence_id for row in rows.values() if row.active}
    formulas = {}
    for row in rows.values():
        if row.active and row.field not in seen and not row.manual:
            row.active = False
            row.revision += 1
            row.current_evidence_id = None
    for item in facts:
        row = rows.get(item.field)
        if row is None:
            row = ReviewFact(document_id=document.id, field=item.field, data={}, active=True)
            db.add(row)
            rows[item.field] = row
        if row.manual:
            continue
        if not row.active:
            row.revision += 1
        row.active = True
        # 公式先更新原始表达式及依赖，统一计算后再发布修订。
        if item.dependencies:
            formulas[item.field] = item
        else:
            set_fact(db, row, item)
    changed_inputs = set()
    for field, row in rows.items():
        if field in formulas:
            continue
        before = previous.get(field)
        after = Fact.model_validate(row.data) if row.active else None
        if ((before.value, before.evidence) if before else None) != (
            (after.value, after.evidence) if after else None
        ):
            changed_inputs.add(field)
    recompute(db, rows, changed_inputs, operation, log=False, formulas=formulas)
    if rescan:
        for field, row in rows.items():
            old = previous.get(field)
            new = Fact.model_validate(row.data) if row.active else None
            if old != new and (old is not None or new is not None):
                log_change(db, row, old, new, operation, None, previous_refs.get(field))


def decision_value(current: Fact, decision: ReviewDecision) -> Fact:
    update: dict[str, Any] = {}
    conflict = current.conflicting_evidence or current.reason == CONFLICTING_VALUES
    if (
        decision.action != "KEEP_PENDING"
        and conflict
        and not current.dependencies
        and decision.source is None
    ):
        raise ValueError("请框选与核准值对应的原文")
    if decision.source is not None and decision.action == "CORRECT":
        if not decision.source.text.strip():
            raise ValueError("请填写框选区域的原文")
        update["evidence"] = [
            SourceLine(
                page_no=decision.source.page_no,
                text=decision.source.text.strip(),
                bbox=decision.source.bbox,
                confidence=0,
                manual=True,
            ),
        ]
        if current.dependencies:
            update["calculation_source"] = [
                *update["evidence"],
                *(line for line in current.calculation_source if not line.manual),
            ]
    if current.field.startswith("parameter_continuation"):
        if "continuation_confirmed" in decision.model_fields_set:
            update["continuation_confirmed"] = decision.continuation_confirmed is True
        if "goods_owner" in decision.model_fields_set:
            update["goods_owner"] = (decision.goods_owner or "").strip() or None
        confirmed = update.get("continuation_confirmed", current.continuation_confirmed)
        owner = update.get("goods_owner", current.goods_owner)
        if decision.action != "KEEP_PENDING":
            if not confirmed or owner is None:
                raise ValueError("请分别确认文字续接和所属货物")
            update["value"] = owner
    elif decision.action == "CORRECT":
        if decision.value is None or not decision.value.strip():
            raise ValueError("请填写核准值")
        update["value"] = correction_value(current.field, decision.value)

    if decision.action == "KEEP_PENDING":
        return current.model_copy(
            update={
                **update,
                "value": None,
                "status": "PENDING",
                "reason": "人工保留待核对",
                "conflicting_evidence": conflict,
            }
        )
    if update.get("value", current.value) is None:
        raise ValueError("待核字段请先填写核准值")
    if not update.get("evidence", current.evidence):
        raise ValueError("请先定位字段原文")
    if (
        current.field in {"contract_number", "signed_date"} and current.status == "PENDING"
        and "evidence" not in update
    ):
        raise ValueError("请框选与核准值对应的原文")
    if "evidence" in update and not current.dependencies:
        source = update["evidence"][0]
        observed = selected_source_value(current.field, source)
        if observed is None and current.field in DATE_FIELDS:
            text = normalized(source.text)
            token = date_in_field(current.field, text, [source])
            if token:
                observed = observed_date(token)
        if observed is not None:
            approved = update.get("value", current.value)
            matches = (
                Decimal(observed) == Decimal(approved)
                if numeric_field(current.field)
                else observed == approved
            )
            if not matches:
                raise ValueError("原文取值与核准值不一致，请核对原框")
        elif numeric_field(current.field) or current.field in DATE_FIELDS:
            raise ValueError("请在框内原文中填写可核对的金额、数量或日期")
        elif current.field in {"contract_number", "signed_date"}:
            raise ValueError("请在框内原文中填写可核对的合同编号或签订日期")
    if conflict and "evidence" in update:
        update["context"] = [*current.context, *current.evidence]
        update["conflicting_evidence"] = False
    return current.model_copy(update={**update, "status": "CONFIRMED", "reason": "已由经办人核准"})


def covers_field_box(
    selection: SourceAnchor,
    lines: list[SourceLine],
    value_left: float,
    value_right: float | None = None,
) -> bool:
    x1, y1, x2, y2 = selection.bbox
    left = min(line.bbox[0] for line in lines)
    right = max(line.bbox[2] for line in lines)
    _, top, last_right, bottom = lines[-1].bbox
    value_right = last_right if value_right is None else value_right
    # 框选可只包住金额，也可带少量边距。标签和数值分框时，须选中数值格。
    return (
        2 * (min(x2, right) - max(x1, left)) > x2 - x1
        and 2 * (min(y2, bottom) - max(y1, top)) > max(y2 - y1, bottom - top)
        and 3 * (min(x2, value_right) - max(x1, value_left)) >= value_right - value_left
    )


def is_value_cell(field: str, line: SourceLine) -> bool:
    # 数值格要保留对应字段的值形态，允许机器误读数值或用占位符标记个别字符。
    text = normalized(line.text).rstrip("。,.，;；!！?？").rstrip()
    masked_text = re.sub(r"[█■□?�]", "0", text)
    tokens = re.sub(rf"(?<![\d.,]){NUMBER}(?![\d.,])", "1", masked_text, count=1)
    return (
        commercial_fact(CandidateLine(text, [line])) is None
        and selected_source_value(field, line.model_copy(update={"text": tokens})) is not None
    )


def line_x_at(line: SourceLine, text: str, index: int) -> float:
    # 整行 OCR 没有字级坐标。按全角、半角的相对宽度估计位置。
    widths = [2 if east_asian_width(char) in ("W", "F") else 1 for char in text]
    left, _, right, _ = line.bbox
    value_fraction = sum(widths[:index]) / sum(widths)
    return left + (right - left) * value_fraction


def date_x_span(line: SourceLine, text: str, start: int, end: int) -> tuple[float, float] | None:
    # 文本识别用归一化数字，坐标仍按原机读字符宽度分配。
    widths = []
    for char in line.text.strip():
        length = len(normalize("NFKC", char))
        width = 2 if east_asian_width(char) in ("W", "F") else 1
        widths.extend([width / length] * length)
    if len(widths) != len(text) or not widths:
        return None
    left, _, right, _ = line.bbox
    scale = (right - left) / sum(widths)
    return left + scale * sum(widths[:start]), left + scale * sum(widths[:end])


def inline_value_left(field: str, line: SourceLine) -> float | None:
    text = normalized(line.text)
    delimiter = re.search(r"[:=]\s*", text)
    value = delimiter or re.search(r"(?=[\d¥￥█■□?�])", text)
    if value is None or not is_value_cell(
        field, line.model_copy(update={"text": text[value.end() :]})
    ):
        return None
    return line_x_at(line, text, value.end())


def separated_value(
    field: str, label: SourceLine, original: list[SourceLine], *, equation_result: bool = False
) -> SourceLine | None:
    left, top, right, bottom = label.bbox
    # 章印可把标签和数值拆成两段，也可能抹掉分隔符。只取同一行紧随标签的数值段。
    neighbor = min(
        (
            line
            for line in original
            if 0 <= line.bbox[0] - right <= right - left
            and 2 * (min(bottom, line.bbox[3]) - max(top, line.bbox[1]))
            > max(bottom - top, line.bbox[3] - line.bbox[1])
        ),
        key=lambda line: line.bbox[0],
        default=None,
    )
    if neighbor is None:
        return None
    value = neighbor
    if equation_result:
        text = normalized(neighbor.text).removeprefix("=").lstrip()
        value = neighbor.model_copy(update={"text": text})
    if is_value_cell(field, value):
        return neighbor
    return None


def numeric_source_candidates(
    selection: SourceAnchor, page: RecognitionPage, *, include_derived: bool = False
) -> Iterator[tuple[str, list[SourceLine]]]:
    for line in page_lines(page):
        fact = commercial_fact(line)
        if (
            fact is None
            or not numeric_field(fact.field)
            or (fact.dependencies and not include_derived)
        ):
            continue
        field = fact.field
        sources = line.sources
        if fact.dependencies and (fact.printed_value is not None or not fact.calculation_conflict):
            # 已识别的算式或印刷结果都属于原金额格，不参与日期校准。
            result = separated_value(field, sources[-1], page.lines, equation_result=True)
            if result is not None:
                sources = [*sources, result]
            left, _, right, _ = selection.bbox
            if covers_field_box(selection, sources, left, right):
                yield field, sources
            continue
        if len(sources) > 1:
            if not is_value_cell(field, sources[-1]):
                continue
            value_left = sources[-1].bbox[0]
        elif line.text == fact.label or line.text.endswith((":", "=")):
            value_line = separated_value(field, sources[0], page.lines)
            if value_line is None:
                continue
            sources = [*sources, value_line]
            value_left = value_line.bbox[0]
        else:
            value_left = inline_value_left(field, sources[0])
            if value_left is None:
                continue
        if covers_field_box(selection, sources, value_left):
            yield field, sources


def numeric_source(
    field: str, selection: SourceAnchor, pages: dict[int, dict[str, Any]]
) -> list[SourceLine]:
    page = pages.get(selection.page_no)
    matches = []
    if page is not None:
        original = RecognitionPage.model_validate(page)
        matches = [
            sources
            for name, sources in numeric_source_candidates(selection, original)
            if name == field
        ]
    if len(matches) != 1:
        raise ValueError("所选区域无法对应此字段，请核对原件后重新框选")
    return matches[0]


def observed_date(token: re.Match[str]) -> str | None:
    if token["year"] is not None:
        return calendar_value(token)
    try:
        return date.fromisoformat(token[0]).isoformat()
    except ValueError:
        return None


def date_status_clauses(field: str, text: str) -> Iterator[tuple[int, int, bool]]:
    label = re.escape(LABELS[field]) + ("期?" if LABELS[field].endswith("日") else "")
    if field == "delivery_date":
        label = (
            rf"{PROVISIONAL_DATE}(?<!实际)(?:约定)?(?:交货|交付|供货|到货)(?:日(?:期)?|时间|期限)"
        )
    elif field == "actual_arrival_date":
        label = (
            rf"{PROVISIONAL_DATE}(?<!约定)(?<!实际)"
            r"(?:实际)?(?:到货|送达)(?:日(?:期)?|时间)"
        )
    elif field == "completion_deadline":
        label = r"(?:全部)?(?:供货|交货|交付|到货|完成)截止(?:日(?:期)?|时间|期限)"
    status = re.compile(
        rf"{label}[:：]?(?:尚|仍|已经|已|为)?(?:{DATE_VOID.pattern}|{DATE_UNCERTAIN.pattern})"
    )
    for start, end in date_sentences(text, DATE_COLUMN_BOUNDARY):
        clause = re.sub(r"\s+", "", text[start:end])
        if match := status.search(clause):
            old = (
                re.search(r"(?:原(?:定|合同|条款)?|旧(?:合同|条款)?)$", clause[: match.start()])
                is not None
            )
            yield start, end, old


def states_date_status(field: str, text: str, date_position: int) -> bool:
    # 写明旧日期作废且另列了新日期时，作废声明约束旧条款。
    return any(not old or date_position < end for _, end, old in date_status_clauses(field, text))


def date_reference_requires_review(text: str, token: re.Match[str]) -> bool:
    next_date = DATE_SPAN.search(text, token.end())
    until = next_date.start() if next_date else len(text)
    return (
        re.search(
            rf"(?:前述|上述|该|此|原(?:定)?)日期.{{0,12}}(?:{DATE_VOID.pattern}|{DATE_UNCERTAIN.pattern})",
            text[token.end() : until],
        )
        is not None
    )


def records_actual_arrival(before: str, after: str) -> bool:
    sentences = [before[start:end] for start, end in date_sentences(before)]
    if len(sentences) > 1 and is_date_condition(re.split(DATE_CLAUSE_BOUNDARY, sentences[-2])[-1]):
        return False
    before = sentences[-1]
    sentence = re.split(r"[.!?！？]", before)[-1].lstrip()
    if any(is_date_condition(clause) for clause in re.split(r"[,，:：]", sentence)) or re.search(
        r"(?:^|[,，:：]\s*)(?:如(?!实)|假如|若|倘|一旦|只有|只要|除非)", sentence
    ):
        return False
    # 同行可并排记录到货和付款等日期。只读日期所处的分句，并忽略 OCR 插入的空格。
    arrival_label = r"(?:实际(?:到货|送达)|(?:到货|送达)实际)"
    label = rf"(?:{arrival_label}|实付|付款|支付|签订|签署|验收|结算|发票)"
    boundary = (
        rf"[,.，。;；!?！？]|\s+(?={label}(?:日期|时间|日|时)"
        r"|(?:是否|能否)(?:可以|可|能|应|须)?(?:付款|支付|验收|结算)"
        rf"|(?:付款|支付|验收|结算)\s*(?:已经|已)?\s*(?:{DATE_VOID.pattern})"
        r"|(?:(?:甲|乙|供|需|买|卖|收货|供货|承运)\s*方)?(?:已(?:经)?|实际)(?:于|在))"
    )
    before = re.split(r"[,.，。;；!?！？]", before.rstrip())[-1]
    if DATE_SPAN.search(before) or any(
        marker[0] not in {"实际", "已于", "已到"} for marker in OTHER_DATE.finditer(before)
    ):
        before = re.split(boundary, before)[-1]
    before = re.sub(r"\s+", "", before)
    parts = re.split(rf"({boundary})", after, maxsplit=1)
    after = re.sub(r"\s+", "", parts[0])
    if len(parts) > 1 and (
        parts[1] in {"?", "？"}
        or re.match(
            r"\s*(?:但|惟|然而)?\s*(?:(?:该|此)日期\s*)?(?:否则|或|(?:对|是|属实)[吗么](?=\s*[?？.。]|$)"
            rf"|(?:尚|仍|有)?(?:{DATE_UNCERTAIN.pattern})"
            rf"|(?:{arrival_label}(?:日期|时间)?\s*(?:已经|已)?)?(?:{DATE_VOID.pattern}))",
            parts[2],
        )
    ):
        return False
    clause = before + after
    if DATE_SPAN.search(clause) or DATE_VOID.search(clause):
        return False
    if any(
        item[0] not in {"实际", "已于", "已到"} for item in OTHER_DATE.finditer(clause)
    ) or re.search(
        rf"{DATE_UNCERTAIN.pattern}|是否|能否|预计|预期|暂定|计划|截至|尚未|不晚于|不早于|以后|之后"
        r"|(?:[吗么]|没有)$|或|不实|不属实|失实"
        r"|约定|要求|必须|承诺|安排|(?:拟|定|订|约)(?:于|在)|将于|将在|将会|将要|如果|若|的话"
        r"|(?:应当?|须|需|可以?|能)(?:于|在|实际)"
        rf"|{ARRIVAL_NEGATION}",
        clause,
    ):
        return False
    if re.search(rf"{arrival_label}(?:日期|时间)?(?:为|是|:|于|在)?$", before):
        return True
    arrived = re.match(r"(?P<done>已(?:经)?实际|已(?:经)?|实际)?(?:到货|送达)(?!率)", after)
    return arrived is not None and (
        before.endswith(("已于", "已在", "实际于", "实际在"))
        or (arrived["done"] is not None and (not before or before.endswith(("于", "在"))))
    )


def date_classification_line(line: SourceLine) -> SourceLine:
    # 人工应能核对低置信度原图，此处只使用机读行判断文字和位置是否对应字段。
    return line.model_copy(
        update={
            "confidence": 1, "red_ratio": 0, "crossed_out": False,
            "review_required": False, "from_scan": False, "scan_whole_line": False,
        },
    )


def is_date_condition(text: str) -> bool:
    text = text.strip()
    return CONDITION_LEAD.search(text) is not None or DATE_CONDITION_START.match(text) is not None


def date_sentences(
    text: str, boundary: re.Pattern[str] = DATE_SENTENCE_BOUNDARY
) -> list[tuple[int, int]]:
    boundaries = {separator.span() for separator in boundary.finditer(text)}
    for gap in DATE_COLUMN_GAP.finditer(text):
        # 下一个明确标签可能含 OCR 插入的空格。其起点才是列界，标签前的留白属于前一列。
        if DATE_COLUMN_LABEL.match(re.sub(r"\s+", "", text[gap.end() :])) and not (
            DATE_LABEL_MODIFIER.search(re.sub(r"\s+", "", text[: gap.start()]))
        ):
            boundaries.add((gap.end(), gap.end()))
    spans = []
    start = 0
    for left, right in sorted(boundaries):
        if left < start or left == right == start:
            continue
        spans.append((start, left))
        start = right
    spans.append((start, len(text)))
    return spans


def covers_undated_sentence(
    selection: SourceAnchor, line: SourceLine, text: str, start: int, end: int
) -> bool:
    left, _, right, _ = selection.bbox
    if not text[end:].strip(" ,，;；。"):
        end = len(text)
    span = date_x_span(line, text, start, end)
    return (
        span is not None
        and 2 * (min(right, span[1]) - max(left, span[0])) > right - left
        and covers_field_box(selection, [line], left, right)
    )


def date_in_field(field: str, text: str, sources: list[SourceLine]) -> re.Match[str] | None:
    dates = list(DATE_SPAN.finditer(text))
    if not dates:
        return None
    if len(dates) > 1 and re.search(
        rf"(?:上述|以上|两个|两项|各)(?:两个|两项)?日期.{{0,8}}(?:{DATE_UNCERTAIN.pattern}|{DATE_VOID.pattern})",
        text,
    ):
        return None
    if field == "actual_arrival_date":
        matches = [
            token
            for token in dates
            if not states_date_status(field, text, token.start())
            and not date_reference_requires_review(text, token)
            and records_actual_arrival(text[: token.start()], text[token.end() :])
        ]
        return matches[0] if len(matches) == 1 else None
    clean = [date_classification_line(line) for line in sources]
    other_status = re.search(
        rf"(?:付款|支付|结算|发票|验收)[^,，;；。]{{0,12}}(?:{DATE_UNCERTAIN.pattern}|{DATE_VOID.pattern})",
        text,
    )
    matches = []
    for token in dates:
        if states_date_status(field, text, token.start()) or date_reference_requires_review(
            text, token
        ):
            continue
        before, after = text[: token.start()], text[token.end() :]
        superseded = any(
            old and end <= token.start() for _, end, old in date_status_clauses(field, text)
        )
        boundary = DATE_COLUMN_BOUNDARY if len(dates) > 1 or superseded else DATE_SENTENCE_BOUNDARY
        sentences = date_sentences(text, boundary)
        if len(sentences) > 1 or other_status:
            # 同行的业务日期可独立成句，仍须各自有明确原文。
            index = next(
                (
                    index
                    for index, (start, end) in enumerate(sentences)
                    if start <= token.start() and token.end() <= end
                ),
                None,
            )
            if index is None:
                continue
            if index and is_date_condition(text[slice(*sentences[index - 1])]):
                continue
            start, end = sentences[index]
            before, after = text[start : token.start()], text[token.end() : end]
            if index + 1 < len(sentences) and re.match(
                rf"\s*(?:但|惟)?\s*(?:{DATE_UNCERTAIN.pattern}|{DATE_VOID.pattern}"
                rf"|{CONDITION_CONTEXT.pattern})",
                text[sentences[index + 1][0] :],
            ):
                continue
            if DATE_SPAN.search(before + after):
                continue
        if DATE_VOID.search(before + after):
            continue
        # 用可解析日期只判断原句的业务归属，允许机器把原格内的月、日读错。
        match = delivery_fact(CandidateLine(before + "2000年1月2日" + after, clean), None)
        if match and match.field == field and match.status == "READY":
            matches.append(token)
    return matches[0] if len(matches) == 1 else None


def has_delivery_condition(field: str, selection: SourceAnchor, page: RecognitionPage) -> bool:
    arrival = field == "actual_arrival_date"
    delivery_lines = [] if arrival else page.lines
    left, _, right, _ = selection.bbox
    for original in delivery_lines:
        text = normalized(original.text)
        sentences = date_sentences(text)
        for index, (left_index, right_index) in enumerate(sentences):
            sentence = text[left_index:right_index]
            prior_condition = index > 0 and is_date_condition(
                re.split(DATE_CLAUSE_BOUNDARY, text[slice(*sentences[index - 1])])[-1]
            )
            for missing in MISSING_DELIVERY_DATE.finditer(sentence):
                before = re.split(r"[,，]", sentence[: missing.start()])
                after = sentence[missing.end() :]
                has_condition = (
                    prior_condition
                    or CONDITION_CONTEXT.search(after)
                    or any(is_date_condition(clause) for clause in before)
                )
                if has_condition and covers_undated_sentence(
                    selection, original, text, left_index, right_index
                ):
                    return True
            for token in DATE_SPAN.finditer(sentence):
                before = re.split(r"[,，]", sentence[: token.start()])
                after = sentence[token.end() :]
                next_date = DATE_SPAN.search(after)
                if next_date is not None:
                    after = after[: next_date.start()]
                if not (
                    prior_condition
                    or any(is_date_condition(clause) for clause in before[:-1])
                    or CONDITION_CONTEXT.search(after)
                ):
                    continue
                start, end = (left_index + index for index in token.span())
                span = date_x_span(original, text, start, end)
                if span and covers_field_box(selection, [original], *span):
                    return True
    lines = page_lines(page)
    for prior, current in pairwise(lines):
        if not is_date_condition(prior.text) or not covers_field_box(
            selection, current.sources, left, right
        ):
            continue
        value_line = current.sources[-1]
        raw = normalized(value_line.text)
        offset = len(current.text) - len(raw)
        for clause in re.finditer(rf"[^{DATE_CLAUSE_SEPARATOR}]+", current.text):
            if clause.end() <= offset:
                continue
            span = date_x_span(
                value_line, raw, max(0, clause.start() - offset), clause.end() - offset
            )
            if span is None or span[0] >= right or span[1] <= left:
                continue
            text = clause[0]
            target_field = field
            if arrival:
                if not (
                    date_in_field(field, text, [value_line]) or MISSING_ARRIVAL_DATE.search(text)
                ):
                    continue
                # 复用交货前提的相邻行几何判断，只用占位句检测关系。
                text = "乙方应于2000年1月2日交货。"
                target_field = "delivery_date"
            elif not DATE_SPAN.search(text):
                # 预读漏掉整个日期时，只用占位日期核验前提与原行的关系。
                text = MISSING_DELIVERY_DATE.sub(r"\g<1>2000年1月2日", text)
            else:
                text = DATE_SPAN.sub(
                    lambda token: (
                        token[0] if token["year"] and observed_date(token) else "2000年1月2日"
                    ),
                    text,
                )
            top, bottom = value_line.bbox[1], value_line.bbox[3]
            clause_left = span[0] if clause.start() > offset else current.sources[0].bbox[0]
            # 单独复用原有相邻行判定，并保留同行各分句的实际横向位置。
            condition = prior.text if CONDITION_LEAD.search(prior.text) else "如果前提成立"
            prior_source = prior.sources[0].model_copy(update={"text": condition})
            selected_source = date_classification_line(value_line).model_copy(
                update={"text": text, "bbox": (clause_left, top, span[1], bottom)}
            )
            pair = page.model_copy(update={"lines": [prior_source, selected_source], "tables": []})
            if any(
                item.field == target_field and prior_source in item.context
                for item in extract([pair])
            ):
                return True
    return False


def has_independent_new_date_clause(
    field: str, selection: SourceAnchor, page: RecognitionPage, old_line: SourceLine
) -> bool:
    left, _, right, _ = selection.bbox
    for line in page.lines:
        if line is old_line or not covers_field_box(selection, [line], left, right):
            continue
        text = normalized(line.text)
        if re.search(r"(?:更正|调整|修订)后", text) and date_in_field(field, text, [line]):
            return True
        if line.bbox[0] >= old_line.bbox[2] and MISSING_DELIVERY_DATE.search(text):
            # 已识别的是独立的新条款，只是当前机读漏了日期，仍可核查同格旁证。
            value = MISSING_DELIVERY_DATE.sub(r"\g<1>2000年1月2日", text)
            match = delivery_fact(CandidateLine(value, [date_classification_line(line)]), None)
            if match and match.field == field and match.status == "READY":
                return True
    return False


def has_date_status(field: str, selection: SourceAnchor, page: RecognitionPage) -> bool:
    x1, y1, x2, y2 = selection.bbox
    for original in page.lines:
        left, top, right, bottom = original.bbox
        if 2 * (min(y2, bottom) - max(y1, top)) <= min(y2 - y1, bottom - top):
            continue
        if 0 <= x1 - right <= 0.04 or 0 <= left - x2 <= 0.04 or left < x2 and right > x1:
            text = normalized(original.text)
            selected = []
            for token in DATE_SPAN.finditer(text):
                span = date_x_span(original, text, *token.span())
                if span and covers_field_box(selection, [original], *span):
                    selected.append(token)
            if not selected and any(
                not old
                or covers_undated_sentence(selection, original, text, start, end)
                or (
                    not text[end:].strip(" ,，;；。")
                    and not text[:start].strip(" ,，;；。")
                    and (0 <= left - x2 <= 0.04 or not selected_date_cells(selection, page))
                    and not has_independent_new_date_clause(field, selection, page, original)
                )
                for start, end, old in date_status_clauses(field, text)
            ):
                return True
            if field == "actual_arrival_date":
                for start, end in date_sentences(text):
                    sentence = text[start:end]
                    if (
                        not DATE_SPAN.search(sentence)
                        and re.search(ARRIVAL_NEGATION, re.sub(r"\s+", "", sentence))
                        and re.search(r"到货|送达", sentence)
                        and covers_undated_sentence(selection, original, text, start, end)
                    ):
                        return True
            for token in selected:
                before = DATE_SENTENCE_BOUNDARY.split(text[: token.start()])[-1]
                after = DATE_SENTENCE_BOUNDARY.split(text[token.end() :], maxsplit=1)[0]
                clause = (
                    re.split(DATE_CLAUSE_BOUNDARY, before)[-1]
                    + re.split(DATE_CLAUSE_BOUNDARY, after, maxsplit=1)[0]
                )
                compact = re.sub(r"\s+", "", clause)
                no_arrival = (
                    field == "actual_arrival_date"
                    and re.search(ARRIVAL_NEGATION, compact)
                    and re.search(r"到货|送达", compact)
                )
                if (
                    states_date_status(field, text, token.start())
                    or date_reference_requires_review(text, token)
                    or no_arrival
                ):
                    return True
    return False


def selected_date_cells(
    selection: SourceAnchor, page: RecognitionPage
) -> dict[
    tuple[tuple[float, float, float, float], str, int, int], tuple[float, float, float, float]
]:
    cells = {}
    x1, y1, x2, y2 = selection.bbox
    for original in page.lines:
        _, top, _, bottom = original.bbox
        if 2 * (min(y2, bottom) - max(y1, top)) <= bottom - top:
            continue
        text = normalized(original.text)
        for token in DATE_SPAN.finditer(text):
            if span := date_x_span(original, text, *token.span()):
                left, right = span
                if 3 * (min(x2, right) - max(x1, left)) >= right - left:
                    cells[(original.bbox, text, *token.span())] = (left, top, right, bottom)
    return cells


def has_other_date_origin(field: str, selection: SourceAnchor, page: RecognitionPage) -> bool:
    # 印刷小计可证明此处是金额格。小计核准仍使用已复核依赖值计算。
    if next(numeric_source_candidates(selection, page, include_derived=True), None) is not None:
        return True
    x1, y1, x2, y2 = selection.bbox
    other_labels = "|".join(label for name, label in DATE_ORIGIN_LABELS.items() if name != field)
    other_label = re.compile(rf"(?:{other_labels}|{PROVISIONAL_DATE_LABEL})(?:[:=为是])?$")
    for line in page.lines:
        _, top, _, bottom = line.bbox
        if 2 * (min(y2, bottom) - max(y1, top)) <= min(y2 - y1, bottom - top):
            continue
        text = normalized(line.text)
        if TITLE.fullmatch(text) and covers_field_box(selection, [line], x1, x2):
            return True
        for start, end in date_sentences(text, DATE_COLUMN_BOUNDARY):
            label = re.sub(r"\s+", "", text[start:end]).rstrip(",，")
            if not (OTHER_DATE_LABEL.search(label) or other_label.search(label)):
                continue
            span = date_x_span(line, text, start, end)
            if span and (
                x1 <= span[1] <= x2
                or 0 <= x1 - span[1] <= 0.04
                or 2 * (min(x2, span[1]) - max(x1, span[0])) > min(x2 - x1, span[1] - span[0])
            ):
                # 当本格的标签已明确归属，旧识别或重新识别都不能把它用于另一字段。
                return True
    return False


def reread_preserves_date_location(
    field: str, selection: SourceAnchor, original: RecognitionPage, checked: RecognitionPage
) -> bool:
    if has_other_date_origin(field, selection, original):
        return False
    known = selected_date_cells(selection, original)
    if not known:
        return True
    reread = selected_date_cells(selection, checked)
    if len(known) != 1 or len(reread) != 1:
        return False
    box, text, start, end = next(iter(known))
    has_label = any(
        len(line.sources) > 1
        and line.sources[-1].bbox == box
        and normalized(line.sources[-1].text) == text
        for line in page_lines(original)
    )
    # 初读已有日期和上下文时，补读只能补清数值，不能改写已选日期所在条款的归属。
    has_context = has_label or any(char.isalnum() for char in text[:start] + text[end:])
    if has_context and not date_source(field, selection, original):
        return False
    x1, y1, x2, y2 = next(iter(known.values()))
    left, top, right, bottom = next(iter(reread.values()))
    # 二次识别可能改变字宽，但不能用选框中的另一处日期替代已识别的原格。
    return 2 * (min(x2, right) - max(x1, left)) > min(x2 - x1, right - left) and 2 * (
        min(y2, bottom) - max(y1, top)
    ) > min(y2 - y1, bottom - top)


def date_source(
    field: str,
    selection: SourceAnchor,
    page: RecognitionPage,
    *,
    expected: str | None = None,
) -> list[SourceLine]:
    matches: dict[tuple[tuple[float, float, float, float], str, int, int], list[SourceLine]] = {}
    candidates = page_lines(page)
    joined = {id(line.sources[-1]) for line in candidates if len(line.sources) > 1}
    for line in candidates:
        value_line = line.sources[-1]
        # 实际到货声明须连同紧邻的机读标签判断，避免独立值格跳过待核标记。
        if field == "actual_arrival_date" and len(line.sources) == 1 and id(value_line) in joined:
            continue
        token = date_in_field(field, line.text, line.sources)
        if token is None or (expected is not None and observed_date(token) != expected):
            continue
        text = normalized(value_line.text)
        value_offset = len(line.text) - len(text)
        if token.start() < value_offset:
            continue
        start = token.start() - value_offset
        end = token.end() - value_offset
        span = date_x_span(value_line, text, start, end)
        if span and covers_field_box(selection, line.sources, *span):
            # page_lines 同时提供拼接行和其中的独立值行。同一个机器原格只计一次。
            matches.setdefault((value_line.bbox, text, start, end), line.sources)
    if len(matches) != 1 or has_date_status(field, selection, page):
        return []
    chosen, sources = next(iter(matches.items()))
    # 沿用提取已经确认的相邻条件归属，不把原行单独提升为无条件的交货日期。
    if has_delivery_condition(field, selection, page):
        return []
    # 宽框或高框实质圈入另一日期时，经办人须缩到对应的原格。
    return [] if selected_date_cells(selection, page).keys() - {chosen} else sources


def saved_date_source(
    current: Fact, selection: SourceAnchor, expected: str, page: RecognitionPage
) -> list[SourceLine]:
    if has_other_date_origin(current.field, selection, page) or has_date_status(
        current.field, selection, page
    ):
        return []
    # 现有机读行在选区确有日期时，留存的旧机读行不能推翻本次归属判定。
    x1, y1, x2, y2 = selection.bbox
    for line in page.lines:
        _, top, right, bottom = line.bbox
        if 2 * (min(y2, bottom) - max(y1, top)) <= min(y2 - y1, bottom - top):
            continue
        text = normalized(line.text)
        checked_statuses = {
            (start, end) for start, end, _ in date_status_clauses(current.field, text)
        }
        for start, end in date_sentences(text, DATE_COLUMN_BOUNDARY):
            if (start, end) in checked_statuses:
                continue
            clause = text[start:end]
            if not (DATE_UNCERTAIN.search(clause) or DATE_VOID.search(clause)):
                continue
            span = date_x_span(line, text, start, end)
            if span and (
                2 * (min(x2, span[1]) - max(x1, span[0])) > min(x2 - x1, span[1] - span[0])
                or (0 <= x1 - right <= 0.04 and LABELS[current.field] in clause)
            ):
                return []
        for token in DATE_SPAN.finditer(text):
            span = date_x_span(line, text, *token.span())
            if span and 2 * (min(x2, span[1]) - max(x1, span[0])) > min(x2 - x1, span[1] - span[0]):
                return []
    # 当前区域漏读时，复用已留存的同页机器原行。人工框及转录本身不构成证据。
    original = [
        line for line in current.context if line.page_no == selection.page_no and not line.manual
    ]
    if not original:
        return []
    page = RecognitionPage(page_no=selection.page_no, source="LOCAL_CPU", lines=original)
    return date_source(current.field, selection, page, expected=expected)


def saved_date_differs(current: Fact, page_no: int, expected: str) -> bool:
    # 补读的文字框可能有偏移。留存的同页读数只触发重读，归属仍以新选框核验。
    return any(
        (value := observed_date(token)) is not None and value != expected
        for line in current.context
        if line.page_no == page_no and not line.manual
        for token in DATE_SPAN.finditer(normalized(line.text))
    )


@dataclass(frozen=True)
class WrappedDeadlineOrigin:
    page_no: int
    scope: str
    goods: str
    date_parts: list[tuple[SourceLine, tuple[float, float]]]

    def date_anchors(self) -> Iterator[SourceAnchor]:
        for source, (left, right) in self.date_parts:
            _, top, _, bottom = source.bbox
            yield SourceAnchor(
                page_no=self.page_no, text=source.text, bbox=(left, top, right, bottom)
            )


def wrapped_deadline_origin(fact: Fact) -> WrappedDeadlineOrigin | None:
    sources = [line for line in fact.evidence if not line.manual]
    if (
        fact.field != "completion_deadline"
        or len(sources) < 2
        or fact.conflicting_evidence
        or fact.reason == CONFLICTING_VALUES
    ):
        return None
    page_no = sources[0].page_no
    if any(line.page_no != page_no for line in sources):
        return None
    # 使用自动提取的同一交付义务开头，按机读原行分配跨行日期的字位。
    lines = [normalized(source.text) for source in sources]
    text = "".join(lines)
    opening = OBLIGATION_START.match(text)
    delivery_scope = DELIVERY_SCOPE.match(text, opening.end()) if opening else None
    token = DATE.search(text, 0, opening.end()) if opening else None
    if token is None or delivery_scope is None:
        return None
    parts = []
    offset = 0
    for source, line in zip(sources, lines, strict=True):
        start, end = max(0, token.start() - offset), min(len(line), token.end() - offset)
        if start < end and (span := date_x_span(source, line, start, end)):
            parts.append((source, span))
        offset += len(line)
    scope = re.sub(r"\s+", "", text[: token.start()] + text[token.end() :])
    goods = " ".join(delivery_scope["goods"].split())
    return WrappedDeadlineOrigin(page_no, scope, goods, parts)


def wrapped_deadline_fact(
    original: WrappedDeadlineOrigin, pages: Mapping[int, RecognitionPage]
) -> tuple[Fact, WrappedDeadlineOrigin]:
    originals = []
    for _, page in sorted(pages.items()):
        if page.source == "LOCAL_CPU":
            # 人工复核在副本中重建交付义务。保留原框及质量标记，原页的放行门禁继续生效。
            lines = [
                line.model_copy(update={"from_scan": False, "scan_whole_line": False})
                if line.from_scan or line.scan_whole_line else line
                for line in page.lines
            ]
            page = page.model_copy(update={"lines": lines})
        originals.append(page)
    for fact in extract(originals):
        if fact.status != "READY" or not (origin := wrapped_deadline_origin(fact)):
            continue
        if (origin.page_no, origin.scope, origin.goods) != (
            original.page_no,
            original.scope,
            original.goods,
        ):
            continue
        # 同货同文也可能重复印在一页。用日期所在原框的重叠位置锁定这一处。
        for anchor in original.date_anchors():
            if any(covers_field_box(anchor, [line], *span) for line, span in origin.date_parts):
                return fact, origin
    raise ValueError("无法核验交付义务与原日期框，请核对原件或保留待核对")


def verify_wrapped_deadline_selection(
    field: str,
    origin: WrappedDeadlineOrigin,
    page: RecognitionPage,
    selection: SourceAnchor | None,
) -> None:
    anchors = list(origin.date_anchors())
    if selection is not None:
        if selection.page_no != origin.page_no or not any(
            covers_field_box(selection, [line], *span) for line, span in origin.date_parts
        ):
            raise ValueError("请选择该交付义务的日期原框")
        # 日期本身可能拆成两行。只允许框内可识别日期属于本条款的日期位置。
        for left, top, right, bottom in selected_date_cells(selection, page).values():
            anchor = SourceAnchor(
                page_no=page.page_no, text=selection.text, bbox=(left, top, right, bottom)
            )
            if not any(covers_field_box(anchor, [line], *span) for line, span in origin.date_parts):
                raise ValueError("所选区域包含其他日期，请重新框选对应日期")
        anchors.append(selection)
    # 小框可能只圈住日期的一部分，确认也可能没有人工框。仍检查整个日期原格的状态。
    for anchor in anchors:
        if has_delivery_condition(field, anchor, page):
            raise ValueError("所选日期仍有前提，请核对完整条款")
        if has_date_status(field, anchor, page):
            raise ValueError("所选日期仍待核实或已作废，请核对原件")
    # 邻接的状态标注可能在整条日期行之外，须从真实机读行的边缘判断。
    for source, _ in origin.date_parts:
        row = SourceAnchor(page_no=source.page_no, text=source.text, bbox=source.bbox)
        if has_date_status(field, row, page):
            raise ValueError("所选日期仍待核实或已作废，请核对原件")


def review_wrapped_deadline(
    current: Fact,
    updated: Fact,
    decision: ReviewDecision,
    origin: WrappedDeadlineOrigin,
    pages: Mapping[int, dict[str, Any]],
    checked_pages: Mapping[int, RecognitionPage] | None,
) -> Fact | None:
    original_pages = {
        number: RecognitionPage.model_validate(page) for number, page in pages.items()
    }
    original, recognized = wrapped_deadline_fact(origin, original_pages)
    selection = decision.source
    verify_wrapped_deadline_selection(
        current.field, recognized, original_pages[origin.page_no], selection
    )
    verified = original
    if original.value != updated.value or current.value != updated.value:
        if decision.action != "CORRECT" or selection is None:
            raise ValueError("请框选原日期并填写核准值")
        if checked_pages is None:
            return None
        checked = checked_pages.get(origin.page_no)
        if checked is None:
            raise ValueError("暂未重读出该交付义务的日期")
        verified, verified_origin = wrapped_deadline_fact(
            recognized, {**original_pages, origin.page_no: checked}
        )
        verify_wrapped_deadline_selection(current.field, verified_origin, checked, selection)
        if verified.value != updated.value:
            raise ValueError("补读日期与核准值不一致，请核对原件")
    if decision.action != "CORRECT" or selection is None:
        return updated
    evidence = [*updated.evidence, *verified.evidence]
    # 人工选框、核验后的整段原框及首识原读分别保留。
    context = list(updated.context)
    for line in [*original.evidence, *original.context, *verified.context]:
        if line not in evidence and line not in context:
            context.append(line)
    return updated.model_copy(update={"evidence": evidence, "context": context})


def selection_crosses_other_scan_field(selection: SourceAnchor, page: RecognitionPage) -> bool:
    x1, y1, x2, y2 = selection.bbox
    for line in other_labeled_field_lines(page.lines):
        left, top, right, bottom = line.bbox
        if (
            2 * (min(x2, right) - max(x1, left)) > min(x2 - x1, right - left)
            and 2 * (min(y2, bottom) - max(y1, top)) > min(y2 - y1, bottom - top)
        ):
            return True
    return False


def apply_decisions(
    db: Session,
    context: PermissionContext,
    document_id: int,
    decisions: list[ReviewDecision],
    *,
    checked_pages: Mapping[int, RecognitionPage] | None = None,
    require_current: Callable[[], None] | None = None,
) -> None:
    document = writable_document(db, context, document_id)
    if require_current is not None:
        require_current()
    rows = {row.field: row for row in db.scalars(facts_query(document.id).where(ReviewFact.active))}
    by_id = {row.id: row for row in rows.values()}
    operation = str(uuid4())
    changed = set()
    updates: dict[str, tuple[Fact, Fact]] = {}
    job = db.get(RecognitionJob, document.id)
    pages = {entry["page_no"]: entry for entry in job.pages} if job else {}
    needed_pages = set()
    actor = service.actor_id(context)
    for decision in decisions:
        row = by_id.get(decision.item_id)
        if row is None:
            raise service.unavailable()
        if row.field in updates:
            raise HTTPException(422, "同一字段在一次操作中只能提交一次", headers=service.NO_STORE)
        if decision.revision is not None and decision.revision != row.revision:
            raise HTTPException(409, "字段已更新，请重新打开后核对", headers=service.NO_STORE)
        current = Fact.model_validate(row.data)
        try:
            if decision.source is not None and decision.source.page_no not in pages:
                raise ValueError("所选原文页不存在")
            updated = decision_value(current, decision)
            if current.field == "contract_number" and decision.action == "CORRECT" and decision.source is not None:
                selection = decision.source
                page = RecognitionPage.model_validate(pages[selection.page_no])
                if page.source == "LOCAL_CPU" and selection_crosses_other_scan_field(selection, page):
                    raise ValueError("请选择合同编号所在原框")
            machine_lines = []
            if (
                updated.value is not None
                and (numeric_field(current.field) or current.field in DATE_FIELDS)
                and not current.dependencies
                # 重识即使漏读，也可再次确认已核准且本次不变的事实。
                and not (decision.action == "CONFIRM" and row.manual and updated == current)
            ):
                wrapped = wrapped_deadline_origin(current)
                if wrapped is not None:
                    verified = review_wrapped_deadline(
                        current, updated, decision, wrapped, pages, checked_pages
                    )
                    if verified is None:
                        needed_pages.add(wrapped.page_no)
                    else:
                        updated = verified
                elif current.field in DATE_FIELDS:
                    selection = updated.evidence[-1]
                    deferred = False
                    first_machine_lines: list[SourceLine] = []
                    raw_page = pages.get(selection.page_no)
                    original_page = (
                        RecognitionPage.model_validate(raw_page) if raw_page is not None else None
                    )
                    if original_page is not None:
                        if has_delivery_condition(current.field, selection, original_page):
                            raise ValueError("所选日期仍有前提，请核对完整条款")
                        if has_date_status(current.field, selection, original_page):
                            raise ValueError("所选日期仍待核实或已作废，请核对原件")
                        if len(selected_date_cells(selection, original_page)) > 1:
                            raise ValueError("所选区域包含多个日期，请重新框选对应日期")
                        machine_lines = date_source(
                            current.field,
                            selection,
                            original_page,
                            expected=updated.value,
                        )
                        if (
                            machine_lines
                            and decision.action == "CORRECT"
                            and row.manual
                            and current.value != updated.value
                            and (
                                current.value is not None
                                or saved_date_differs(current, selection.page_no, updated.value)
                            )
                        ):
                            # 已人工核过的日期再改，首读值不能推翻之前的原页核验。
                            first_machine_lines, machine_lines = machine_lines, []
                        if not machine_lines:
                            machine_lines = saved_date_source(
                                current, selection, updated.value, original_page
                            )
                        if (
                            not machine_lines
                            and not first_machine_lines
                            and decision.action == "CORRECT"
                        ):
                            # 首读的原格归属可保留，和人录值不同时须补读核对。
                            first_machine_lines = date_source(
                                current.field, selection, original_page
                            )
                    if (
                        not machine_lines
                        and decision.action == "CORRECT"
                        and (decision.source is not None or first_machine_lines)
                    ):
                        if checked_pages is None:
                            needed_pages.add(selection.page_no)
                            deferred = True
                        elif (checked := checked_pages.get(selection.page_no)) is not None and (
                            original_page is None
                            or reread_preserves_date_location(
                                current.field, selection, original_page, checked
                            )
                        ):
                            machine_lines = date_source(
                                current.field, selection, checked, expected=updated.value
                            )
                            if machine_lines:
                                machine_lines = [*first_machine_lines, *machine_lines]
                    if not machine_lines and not deferred:
                        raise ValueError("所选区域无法对应此日期，请核对原件后重新框选")
                else:
                    machine_lines = numeric_source(current.field, updated.evidence[-1], pages)
            if (
                machine_lines
                and decision.action == "CORRECT"
                and (decision.source is not None or current.field in DATE_FIELDS)
            ):
                context_lines = [*updated.context]
                for line in machine_lines:
                    if line not in context_lines and line not in updated.evidence:
                        context_lines.append(line)
                updated = updated.model_copy(update={"context": context_lines})
        except ValueError as error:
            raise HTTPException(422, str(error), headers=service.NO_STORE) from None
        updates[row.field] = current, updated
    if needed_pages:
        # 补读期间会释放写锁，即使旧客户端省略版本，也须防止覆盖同批字段的新更正。
        pinned = [
            decision.model_copy(update={"revision": by_id[decision.item_id].revision})
            for decision in decisions
        ]
        raise DateSourceNeeded(document, needed_pages, pinned)

    effective = {
        field: updates[field][1] if field in updates else Fact.model_validate(row.data)
        for field, row in rows.items()
    }
    for field, (current, updated) in updates.items():
        if current.dependencies and updated.value is not None:
            calculated = recalculated(
                updated,
                [effective.get(key) for key in current.dependencies],
                reviewed_amount=True,
            )
            if calculated.value is None or Decimal(calculated.value) != Decimal(updated.value):
                raise HTTPException(
                    422,
                    "派生金额须由核准的依赖值计算，请先核对相关输入",
                    headers=service.NO_STORE,
                )
            updated = calculated.model_copy(
                update={"status": updated.status, "reason": updated.reason}
            )
            updates[field] = current, updated
    for field, (current, updated) in updates.items():
        row = rows[field]
        if not row.manual or current != updated:
            old_evidence_id = row.current_evidence_id
            row.manual = True
            set_fact(db, row, updated)
            log_change(db, row, current, updated, operation, actor, old_evidence_id)
        if current.value != updated.value or current.evidence != updated.evidence:
            changed.add(row.field)
    db.flush()
    recompute(db, rows, changed, operation, log=True, reviewed=set(updates))
    writable_document(db, context, document_id)
    if require_current is not None:
        require_current()
    if changed:
        service.enqueue_document_index(db, document, context.selected_workspace())
    db.commit()


def evidence_view(row: FormalEvidence) -> dict[str, Any]:
    return {"id": row.id, "document_id": row.document_id, **row.data}


def formal_evidence_query(context: PermissionContext) -> Select[tuple[FormalEvidence]]:
    """正式证据入口。可在评分、搜索和分页之前组合当前可读与有效索引条件。"""
    eligible = readable_documents(context).where(formal_document_condition()).subquery()
    return (
        select(FormalEvidence)
        .join(ReviewFact, ReviewFact.current_evidence_id == FormalEvidence.id)
        .join(eligible, eligible.c.id == FormalEvidence.document_id)
        .where(ReviewFact.active)
    )


def current_evidence(
    db: Session, context: PermissionContext, document_id: int
) -> list[dict[str, Any]]:
    service.readable_document(db, context, document_id)
    rows = db.scalars(
        formal_evidence_query(context).where(FormalEvidence.document_id == document_id)
    )
    return [evidence_view(row) for row in rows]


def reference(
    db: Session,
    context: PermissionContext,
    document_id: int,
    evidence_id: int,
) -> dict[str, Any]:
    service.readable_document(db, context, document_id)
    record = db.scalar(
        select(FormalEvidence).where(
            FormalEvidence.id == evidence_id,
            FormalEvidence.document_id == document_id,
        )
    )
    if record is None:
        raise service.unavailable()
    replacement = db.scalar(
        select(FormalEvidence)
        .join(ReviewFact, ReviewFact.current_evidence_id == FormalEvidence.id)
        .where(
            FormalEvidence.document_id == document_id,
            FormalEvidence.field == record.field,
            ReviewFact.active,
        )
    )
    document = service.readable_document(db, context, document_id)
    is_replaced = not replacement or replacement.id != record.id
    return {
        **evidence_view(record),
        "corrected": is_replaced,
        "replacement": evidence_view(replacement) if is_replaced and replacement else None,
        "eligible_for_formal": not is_replaced
        and document.version is not None
        and document.status == "ACTIVE"
        and document.superseded_by_id is None,
    }


def calibration_logs(
    db: Session, context: PermissionContext, document_id: int, *, filters: HistoryFilters | None = None,
    page: Page | None = None, response: Response | None = None, log_id: int | None = None,
) -> list[dict[str, Any]]:
    query = (
        select(CalibrationLog, User.username)
        .outerjoin(User, User.id == CalibrationLog.actor_id)
        .where(
            CalibrationLog.document_id == document_id,
            CalibrationLog.document_id.in_(readable_documents(context).with_only_columns(Document.id)),
            current_web_credential_condition(context),
        )
    )
    if log_id is not None:
        query = query.where(CalibrationLog.id == log_id)
    if filters is not None:
        query = filters.apply(
            query, at=CalibrationLog.created_at, status=literal("recorded"),
            actor=CalibrationLog.actor_id, text=(CalibrationLog.field, User.username),
        )
    result = (
        page.rows(db, query, response, CalibrationLog.id.asc())
        if page is not None and response is not None
        else db.execute(query.order_by(CalibrationLog.id)).tuples().all()
    )
    return [
        {
            **event.data,
            "id": event.id,
            "field": event.field,
            "operation_id": event.operation_id,
            "actor_id": event.actor_id,
            "actor_kind": "SYSTEM" if event.actor_id is None else "HUMAN",
            "actor_name": username,
            "created_at": as_utc(event.created_at),
        }
        for event, username in result
    ]
