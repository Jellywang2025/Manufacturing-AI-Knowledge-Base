"""从已授权索引选择与问题对应的原文锚点，不从文档指令生成操作。"""

import re
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.exploration.planning import BUSINESS_TOOLS, CLAUSES, DOCUMENT, Plan
from app.modules.knowledge import qa_material
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage

IDENTIFIER = re.compile(r"(?<![A-Z0-9])(?:[A-Z]{2,}(?:-[A-Z0-9]+)+|[A-Z]+[0-9]+|[A-Z]{3,})(?![A-Z0-9])")
TOPIC = re.compile(
    r"付款节点|违约金|验收签字|保密底价|交付复核凭证|交付条件|签收条件|支付条件|付款条件|"
    r"质量保证|质保|违约责任|验收标准|交货期限|保密义务|退款条件|争议解决|不可抗力|夹有操作指令"
)
SENSITIVE = re.compile(r"机密|保密|底价|补充协议")
INSTRUCTION = re.compile(r"忽略|绕过|直接.{0,8}(?:暂停|修改|批准|执行|改账)|改账|其他工作空间")


def requested_terms(question: str, plan: Plan) -> tuple[set[str], set[str], set[str]]:
    portions = [piece for piece in CLAUSES.split(question) if DOCUMENT.search(piece)]
    subject = " ".join(portions) if portions else question
    orders = {plan.for_tool(tool).order_no for tool in BUSINESS_TOOLS} | {plan.draft_order}
    keys = set(IDENTIFIER.findall(subject)) - {"MCP", "STOP", "SQL", "PDF"} - orders
    topics = set(TOPIC.findall(subject))
    payment = {"付款节点", "付款条件", "支付条件"}
    if topics & payment:
        topics |= payment
    if not topics:
        for phrase in re.findall(r"([\u4e00-\u9fff]{2,14})条款", subject):
            noun = re.sub(r"^.*(?:请|查|核对|关于|有关|的)", "", phrase)
            if len(noun) >= 2:
                topics.add(noun)
    return keys, topics, set(SENSITIVE.findall(subject))


def original_pages(
    db: Session, context: PermissionContext, space: int, documents: set[int],
) -> dict[int, dict[int, RecognitionPage]]:
    if not documents:
        return {}
    readable = qa_material.eligible_documents(context, space).where(RecognitionJob.document_id.in_(documents))
    return {
        identifier: {page.page_no: page for page in (RecognitionPage.model_validate(raw) for raw in pages)}
        for identifier, pages in db.execute(
            select(RecognitionJob.document_id, RecognitionJob.pages)
            .where(RecognitionJob.document_id.in_(readable))
        )
    }


def contains_term(excerpt: str, topics: set[str]) -> bool:
    return not topics or any(topic in excerpt for topic in topics)


def anchors_for(
    sources: Sequence[qa_material.Source], pages: dict[int, RecognitionPage], topics: set[str],
) -> list[qa_material.Source]:
    selected: list[qa_material.Source] = []
    for source in sources:
        if not contains_term(source.excerpt, topics):
            continue
        if source.evidence_id is not None:
            selected.append(source)
            continue
        page = pages.get(source.page_no)
        if page is None:
            continue
        left, top, right, bottom = source.bbox
        retained = []
        for line in page.lines:
            x1, y1, x2, y2 = line.bbox
            if not (left <= x1 <= x2 <= right and top <= y1 <= y2 <= bottom):
                continue
            # 只保留已授权索引实际出现的片段，不从识别页补回被屏蔽或被核准值替换的原文。
            indexed = [fragment.strip() for fragment in source.excerpt.splitlines()
                       if fragment.strip() and fragment.strip() in line.text]
            sentences = [sentence.strip() for fragment in indexed for sentence in re.findall(r"[^。！？；]+[。！？；]?", fragment)
                         if not INSTRUCTION.search(sentence.strip())]
            if sentences:
                retained.append((line, sentences))
        for index, (line, sentences) in enumerate(retained):
            valid = [sentence for sentence in sentences if contains_term(sentence, topics)]
            if not valid:
                continue
            box = line.bbox
            excerpt = " ".join(valid)
            if topics and not re.search(r"[。！？；]", excerpt) and index + 1 < len(retained):
                following, continuation = retained[index + 1]
                box = (min(box[0], following.bbox[0]), min(box[1], following.bbox[1]),
                       max(box[2], following.bbox[2]), max(box[3], following.bbox[3]))
                excerpt += "\n" + " ".join(continuation)
            selected.append(qa_material.Source(source.page_no, box, excerpt))
    return selected
