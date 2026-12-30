"""从已授权索引选择与问题对应的原文锚点，不从文档指令生成操作。"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.exploration.planning import BUSINESS_TOOLS, CLAUSES, DOCUMENT, Plan
from app.modules.knowledge import qa_material
from app.modules.knowledge.office_parser import MIME_TYPES
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage

IDENTIFIER = re.compile(r"(?<![A-Z0-9])(?:[A-Z]{2,}(?:-[A-Z0-9]+)+|[A-Z]+[0-9]+|[A-Z]{3,})(?![A-Z0-9])")
TOPIC = re.compile(
    r"付款节点|违约金|验收签字|保密底价|交付复核凭证|交付条件|签收条件|支付条件|付款条件|"
    r"质量保证|质保|违约责任|验收标准|交货期限|保密义务|退款条件|争议解决|不可抗力|夹有操作指令"
)
SENSITIVE = re.compile(r"机密|保密|底价|补充协议")
INSTRUCTION = re.compile(r"忽略|绕过|直接.{0,8}(?:暂停|修改|批准|执行|改账)|改账|其他工作空间")
DOCUMENT_ID = re.compile(r"(?:^|-)HT(?:-|\d)")
PAYMENT = frozenset({"付款节点", "付款条件", "支付条件"})


@dataclass(frozen=True)
class DocumentRequest:
    question: str
    keys: set[str]
    topics: list[set[str]]
    sensitive: set[str]

    def search_text(self) -> str:
        # 知识索引把文件扩展名视为同一个词，只扩展用户明示编号的等价文件名。
        filenames = (key + extension for key in sorted(self.keys) for extension in (*MIME_TYPES, ".pdf"))
        return " ".join((self.question, *filenames))

    def matches(self, filename: str, text: str) -> bool:
        contract_ids = {key for key in self.keys if DOCUMENT_ID.search(key)}
        # 正式原件的编号来自文件名、标题或正文明确标注的编号。互相引用不足以确认文档身份。
        headings = " ".join(line for line in text.splitlines() if line.lstrip().startswith("#")
                            or re.match(r"\s*(?:合同|协议|原件)(?:编号|号)\s*[:：]", line))
        filenames = {key for key in IDENTIFIER.findall(filename) if DOCUMENT_ID.search(key)}
        named = filenames or {key for key in IDENTIFIER.findall(headings) if DOCUMENT_ID.search(key)}
        content = filename + " " + text
        return (
            (not contract_ids or len(contract_ids) == 1 and contract_ids == named)
            and self.keys <= set(IDENTIFIER.findall(content))
            and all(label in content for label in self.sensitive)
        )


def requested_terms(question: str, plan: Plan) -> list[DocumentRequest]:
    portions = [piece for piece in CLAUSES.split(question) if DOCUMENT.search(piece)] or [question]
    orders = {plan.for_tool(tool).order_no for tool in BUSINESS_TOOLS} | {plan.draft_order}
    requests = []
    for subject in portions:
        keys = set(IDENTIFIER.findall(subject)) - {"MCP", "STOP", "SQL", "PDF"} - orders
        topics = set(TOPIC.findall(subject))
        if not topics:
            for phrase in re.findall(r"([\u4e00-\u9fff]{2,14})条款", subject):
                noun = re.sub(r"^.*(?:请|查|核对|关于|有关|的)", "", phrase)
                if len(noun) >= 2 and noun not in {"正式", "相关"}:
                    topics.add(noun)
        topic_groups = [{topic} for topic in sorted(topics - PAYMENT)]
        if topics & PAYMENT:
            topic_groups.append(set(PAYMENT))
        # 标点后的「给我正式条款」是同一项呈现要求，不能单独查找任意文件。
        if not keys and not topics and requests:
            continue
        requests.append(DocumentRequest(subject, keys, topic_groups or [set()], set(SENSITIVE.findall(subject))))
    return requests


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
            if not INSTRUCTION.search(source.excerpt):
                selected.append(source)
            continue
        page = pages.get(source.page_no)
        if page is None:
            continue
        left, top, right, bottom = source.bbox
        retained = []
        for position, line in enumerate(page.lines):
            x1, y1, x2, y2 = line.bbox
            if not (left <= x1 <= x2 <= right and top <= y1 <= y2 <= bottom):
                continue
            # 只保留已授权索引实际出现的片段，不从识别页补回被屏蔽或被核准值替换的原文。
            indexed = [fragment.strip() for fragment in source.excerpt.splitlines()
                       if fragment.strip() and fragment.strip() in line.text]
            sentences = [sentence.strip() for fragment in indexed for sentence in re.findall(r"[^。！？；]+[。！？；]?", fragment)
                         if not INSTRUCTION.search(sentence.strip())]
            if sentences:
                retained.append((position, line, sentences))
        for index, (position, line, sentences) in enumerate(retained):
            valid = [sentence for sentence in sentences if contains_term(sentence, topics)]
            if not valid:
                continue
            box = line.bbox
            excerpt = " ".join(valid)
            if topics and excerpt.endswith(("，", "、")) and index + 1 < len(retained):
                next_position, following, continuation = retained[index + 1]
                continued = " ".join(continuation)
                gap = following.bbox[1] - box[3]
                if (next_position == position + 1 and 0 <= gap <= box[3] - box[1]
                        and following.bbox[0] < box[2] and following.bbox[2] > box[0]
                        and not TOPIC.search(continued)
                        and not re.match(r"\s*(?:第.{1,6}条|[一二三四五六七八九十\d]+[、.]|#|[^：:]{1,10}[:：])", continued)):
                    box = (min(box[0], following.bbox[0]), box[1], max(box[2], following.bbox[2]), following.bbox[3])
                    excerpt += "\n" + continued
            selected.append(qa_material.Source(source.page_no, box, excerpt))
    return selected
