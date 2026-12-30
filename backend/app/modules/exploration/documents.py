"""从已授权索引选择与问题对应的原文锚点，不从文档指令生成操作。"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.exploration.planning import (
    BUSINESS_TOOLS,
    CLAUSES,
    COMMAND,
    DOCUMENT,
    Plan,
    business_tools,
)
from app.modules.knowledge import qa_material
from app.modules.knowledge.office_parser import MIME_TYPES
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage

# 问句、文件名、登记行和各页标题必须使用同一种完整编号。保留大小写、全角字符和
# 段内分隔符，不能因为前缀相同就引用另一份合同。中文紧贴编号时仍是正文边界。
ID_PART = r"[^\W_\u3400-\u9fff]+"
IDENTIFIER = re.compile(rf"{ID_PART}(?:[-_./／#＃‐‑‒–—－]+{ID_PART})*")
TOPIC = re.compile(
    r"付款节点|违约金|验收签字|保密底价|交付复核凭证|交付条件|签收条件|支付条件|付款条件|"
    r"质量保证|质保|违约责任|验收标准|交货期限|保密义务|退款条件|争议解决|不可抗力|夹有操作指令"
)
SENSITIVE = re.compile(r"机密|保密|底价|补充协议")
INSTRUCTION = re.compile(r"忽略|绕过|直接.{0,8}(?:暂停|修改|批准|执行|改账)|改账|其他工作空间")
REGISTERED = re.compile(rf"^\s*#*\s*(?:合同|协议|原件|文档)(?:编号|号)\s*[:：]?\s*({IDENTIFIER.pattern})")
HEADING_ID = re.compile(rf"^\s*#+\s*(?:合同|协议|原件)?\s*({IDENTIFIER.pattern})")
STANDALONE_ID = re.compile(
    rf"^\s*(?:合同|协议|原件)?\s*({IDENTIFIER.pattern})"
    r"\s*(?:[：:·-]?\s*(?:合同|协议|原件|违约金条款|付款条件|付款节点))?\s*$"
)
PRESENTATION = re.compile(r"^\s*(?:请|给我|请给我|提供|请提供|引用|出示|显示)*\s*(?:正式|相关)?(?:条款|原文)\s*$")
PAYMENT = frozenset({"付款节点", "付款条件", "支付条件"})


def file_stem(name: str) -> str:
    # 只剥去受支持的文件扩展名，不能把编号中的小数点或版本号当作扩展名。
    stem, _, extension = name.rpartition(".")
    return stem if stem and "." + extension.lower() in (*MIME_TYPES, ".pdf") else name


def declared_ids(lines: Iterable[str]) -> frozenset[str]:
    """只认登记行、标题和独立编号，不把正文中的互引当作归属声明。"""
    return frozenset(
        match[1] for line in lines
        if (match := REGISTERED.match(line) or HEADING_ID.match(line) or STANDALONE_ID.match(line))
    )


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

    def matches(self, filename: str, text: str, *, original_ids: frozenset[str] = frozenset()) -> bool:
        content = filename + " " + text
        if len(self.keys) > 1 or not all(label in content for label in self.sensitive):
            return False
        # 未召回原页中的编号只能否决冲突，不能替代授权索引为正文提供正面凭据。
        lines = text.splitlines()
        indexed = declared_ids(lines)
        declared = original_ids | indexed
        filename_ids = set(IDENTIFIER.findall(file_stem(filename)))
        if len(declared) > 1 or len(filename_ids) > 1:
            return False
        # 只有明确的可见性标签可作附件后缀，且须由召回的标题佐证。其他后缀属于编号。
        filename_id = next(iter(filename_ids), "")
        base, separator, suffix = filename_id.partition("-")
        if (separator and base.isalpha() and suffix in {"PRIVATE", "INTERNAL", "PUBLIC", "CONFIDENTIAL"}
                and not any(REGISTERED.match(line) for line in lines)
                and any(line.lstrip("# ").startswith(base + " ") for line in lines)):
            filename_ids = {base}
        if declared and filename_ids and declared != filename_ids:
            return False
        if not self.keys:
            return True
        return self.keys == (indexed or filename_ids)


def document_subjects(question: str, plan: Plan) -> list[tuple[str, set[str]]]:
    """先绑定完整问句的原件范围，再按原件归并条款、原文呈现和敏感条件。"""
    orders = {plan.for_tool(tool).order_no for tool in BUSINESS_TOOLS} | {plan.draft_order}
    blocks: list[list[tuple[str, set[str]]]] = []
    for sentence in re.split(r"[;；。？!！?+\n]", question):
        block = []
        for part in CLAUSES.split(sentence):
            explicit = DOCUMENT.search(part) or TOPIC.search(part) or re.search(r"合同|协议|原件|文档", part)
            if not explicit and (COMMAND.search(part) or business_tools(part)):
                continue
            keys = {file_stem(key) for key in IDENTIFIER.findall(part)} - {"MCP", "STOP", "SQL", "PDF"}
            if not explicit:
                keys -= orders
            if keys or explicit or SENSITIVE.search(part):
                block.append((part, keys))
        if block:
            blocks.append(block)

    # 只有整问没有指定任何原件时才允许不带编号检索。多份合同时，优先用子句明示
    # 的编号，其次用分号或句号内唯一的编号。歧义保留完整候选集，由 matches 拒绝。
    all_keys = {key for block in blocks for _, keys in block for key in keys}
    bound: dict[str, list[str]] = {}
    for block in blocks:
        local = {key for _, keys in block for key in keys}
        for part, keys in block:
            if PRESENTATION.fullmatch(part) and len(all_keys) > 1:
                continue
            scope = keys or local or all_keys
            if len(scope) > 1:
                return [(question, all_keys)]
            bound.setdefault(next(iter(scope), ""), []).append(part)
    return [("，".join(parts), {key} if key else set()) for key, parts in bound.items()] or [(question, all_keys)]


def requested_terms(question: str, plan: Plan) -> list[DocumentRequest]:
    requests = []
    for subject, keys in document_subjects(question, plan):
        topics = set(TOPIC.findall(subject))
        if not topics:
            for phrase in re.findall(r"([\u4e00-\u9fff]{2,14})条款", subject):
                noun = re.sub(r"^.*(?:请|查|核对|关于|有关|的)", "", phrase)
                if len(noun) >= 2 and noun not in {"正式", "相关"}:
                    topics.add(noun)
        topic_groups = [{topic} for topic in sorted(topics - PAYMENT)]
        if topics & PAYMENT:
            topic_groups.append(set(PAYMENT))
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
    if not topics or any(topic in excerpt for topic in topics):
        return True
    return bool(topics & PAYMENT and re.search(r"(?:验收|签字|交付|到货|开票).{0,12}(?:后|之日).{0,12}(?:付款|支付)", excerpt))


def heading(excerpt: str, topics: set[str]) -> bool:
    text = excerpt.strip().rstrip("：:")
    if text.startswith("#") or REGISTERED.match(text):
        return True
    return bool(topics and len(text) <= 42 and not re.search(r"[，。；！？:：]", text)
                and any(text.endswith((topic, topic + "条款", topic + "的合同", topic + "的协议")) for topic in topics))


def anchors_for(
    sources: Sequence[qa_material.Source], pages: dict[int, RecognitionPage], topics: set[str],
) -> list[qa_material.Source]:
    selected: list[qa_material.Source] = []
    # 先按授权索引还原物理行。标题和正文可能分属两个索引片段。
    retained: dict[tuple[int, int], list[str]] = {}
    for source in sources:
        if source.evidence_id is not None:
            if (contains_term(source.excerpt, topics) and not heading(source.excerpt, topics)
                    and not INSTRUCTION.search(source.excerpt)):
                selected.append(source)
            continue
        page = pages.get(source.page_no)
        if page is None:
            continue
        left, top, right, bottom = source.bbox
        for position, line in enumerate(page.lines):
            x1, y1, x2, y2 = line.bbox
            if not (left <= x1 <= x2 <= right and top <= y1 <= y2 <= bottom):
                continue
            for fragment in source.excerpt.splitlines():
                fragment = fragment.strip()
                if not fragment or fragment not in line.text:
                    continue
                for sentence in re.findall(r"[^。！？；]+[。！？；]?", fragment):
                    sentence = sentence.strip()
                    if sentence and not INSTRUCTION.search(sentence):
                        row = retained.setdefault((page.page_no, position), [])
                        if sentence not in row:
                            row.append(sentence)
    for (number, index), sentences in sorted(retained.items()):
        lines = pages[number].lines
        box = lines[index].bbox
        following = retained.get((number, index + 1))
        after = lines[index + 1].bbox if following else None
        adjacent = (after is not None and 0 <= after[1] - box[3] <= box[3] - box[1]
                    and after[0] < box[2] and after[2] > box[0])
        for ordinal, excerpt in enumerate(sentences):
            if not contains_term(excerpt, topics):
                # 电子原件换行可能拆开主题词。仅合并物理相邻且两侧都在授权索引中的完整词。
                if (adjacent and after and following and ordinal == len(sentences) - 1
                        and any(excerpt.endswith(word[:cut]) and following[0].startswith(word[cut:])
                                for word in topics for cut in range(1, len(word)))):
                    merged = (min(box[0], after[0]), box[1], max(box[2], after[2]), after[3])
                    selected.append(qa_material.Source(number, merged, excerpt + "\n" + following[0]))
                continue
            is_heading = heading(excerpt, topics)
            if is_heading and (REGISTERED.match(excerpt) or not topics):
                continue
            anchor = qa_material.Source(number, box, excerpt)
            if following and after and (is_heading or topics and excerpt.endswith(("，", "、"))):
                continued = following[0]
                new_section = re.match(r"\s*(?:第.{1,6}条|[一二三四五六七八九十\d]+[、.]|#|[^：:]{1,10}[:：])", continued)
                describes_file = is_heading and excerpt.endswith(("的合同", "的协议"))
                if adjacent and not new_section and (describes_file or not TOPIC.search(continued)):
                    if is_heading:
                        if not re.search(r"(?:按|应|须|后|之日起|不得|元|[0-9]%|万分之|记录|确认|约定)", continued):
                            continue
                        anchor = qa_material.Source(number, after, continued)
                    else:
                        combined = (min(box[0], after[0]), box[1], max(box[2], after[2]), after[3])
                        anchor = qa_material.Source(number, combined, excerpt + "\n" + continued)
                elif is_heading:
                    continue
            elif is_heading:
                continue
            selected.append(anchor)
    return list(dict.fromkeys(selected))
