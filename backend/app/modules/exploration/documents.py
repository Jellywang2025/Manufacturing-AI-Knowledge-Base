"""从已授权索引选择与问题对应的原文锚点，不从文档指令生成操作。"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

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
from app.modules.exploration.source_layout import passages, unresolved_wrap
from app.modules.knowledge import qa_material
from app.modules.knowledge.office_parser import MIME_TYPES
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.review_types import RecognitionPage, is_section_heading
from app.spec07_ports import JsonObject

# 问句、文件名、登记行和各页标题必须使用同一种完整编号。保留大小写、全角字符和
# 段内分隔符，不能因为前缀相同就引用另一份合同。中文紧贴编号时仍是正文边界。
ID_PART = r"[^\W_\u3400-\u9fff]+"
IDENTIFIER = re.compile(rf"{ID_PART}(?:[-_./／#＃‐‑‒–—－]+{ID_PART})*")
TOPIC = re.compile(
    r"付款节点|违约金|验收签字|保密底价|交付复核(?:凭证)?|交付条件|签收条件|支付条件|付款条件|"
    r"质量保证|质保|违约责任|验收标准|交货期限|保密义务|退款条件|争议解决|不可抗力|夹有操作指令"
)
JOIN = r"\s*(?:、|和|与|以及|及)\s*"
FIELD = r"凭证(?:编号|号)\s*[:：]?\s*"
CERTIFICATE = re.compile(rf"{FIELD}({IDENTIFIER.pattern})")
# 只取带值的字段。「按关键词查 …」是查询方式，不能把动词当作第二个值。
KEYWORD = re.compile(r"""关键词(?!\s*(?:查|搜|检索|定位|筛选))\s*[:：]?\s*[“"「]?([^\s，,；。！？“”"「」:：]+)""")
BARE_CERTIFICATE = re.compile(rf"凭证\s*[:：]?\s*({IDENTIFIER.pattern})")
LOOKUP = r"(?:查询?|查找|查证|检索|查看|核对|核验|核实|看)"
EXCLUDE = re.compile(rf"(?:不涉及|不含|不包括|排除|忽略|(?:不(?:用|必|需(?:要)?)?|无[需须]|勿|别)\s*{LOOKUP})\s*$")
DEFER = re.compile(rf"\s*(?:另行|稍后|以后|另案|改日|下次|暂缓)\s*(?:{LOOKUP}|处理)")
FIRST_TERM = re.compile(rf"{TOPIC.pattern}|{CERTIFICATE.pattern}")
NEXT_NUMBER = re.compile(rf"{JOIN}(?:{FIELD})?({IDENTIFIER.pattern})")
NEW_SCOPE = re.compile(rf"\s*(?:的\s*)?(?:合同|协议|文档|原件|{FIELD}|{TOPIC.pattern})")
SCOPE_JOIN = re.compile(rf"{JOIN}(?=(?:请?查\s*)?(?:合同\s*)?{IDENTIFIER.pattern}{NEW_SCOPE.pattern})")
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
class CertificateField:
    start: int
    end: int
    numbers: tuple[str, ...]


def certificate_fields(text: str) -> Iterable[CertificateField]:
    """凭证字段先认领号码。后一个编号若自带新主题，留给原件范围解析。"""
    offset = 0
    while field := CERTIFICATE.search(text, offset):
        numbers = [field[1]]
        offset = field.end()
        while following := NEXT_NUMBER.match(text, offset):
            if NEW_SCOPE.match(text, following.end()):
                break
            numbers.append(following[1])
            offset = following.end()
        yield CertificateField(field.start(), offset, tuple(numbers))


def certificate_numbers(text: str) -> tuple[str, ...]:
    """只抽取字段中完整的编号，不解释凭证与条款的关系。"""
    return tuple(dict.fromkeys(number for field in certificate_fields(text) for number in field.numbers))


def material_numbers(excerpt: str) -> tuple[str, ...]:
    """仅在授权原文中读取明确字段或紧邻凭证名的完整号码，不解释事项归属。"""
    bare = (value for value in BARE_CERTIFICATE.findall(excerpt) if any(c.isdigit() for c in value))
    return tuple(dict.fromkeys((*certificate_numbers(excerpt), *bare)))


def requested_subject(text: str) -> str:
    """在划分原件范围前剔除明确排除、另办的对象，保留相邻的有效请求和限定。"""
    fields = {field.start: field.end for field in certificate_fields(text)}
    start = 0
    parts: list[str] = []
    for noun in re.finditer("凭证", text):
        if noun.start() < start:
            continue
        bare = BARE_CERTIFICATE.match(text, noun.start())
        end = fields.get(noun.start(), bare.end() if bare else noun.end())
        excluded = EXCLUDE.search(text, start, noun.start())
        deferred = DEFER.match(text, end)
        if excluded or deferred:
            parts.append(text[start:excluded.start() if excluded else noun.start()])
            start = deferred.end() if deferred else end
    return " ".join([*parts, text[start:]]).strip()


@dataclass(frozen=True)
class DocumentRequest:
    question: str
    keys: set[str]
    topics: list[set[str]]
    sensitive: set[str]
    certificate: str | None = None

    @property
    def reference_only(self) -> bool:
        # 关键词限制命中的原文，并不改变查阅凭证的目的。
        return self.certificate is not None or "凭证" in KEYWORD.sub("", self.question)

    def matches_evidence(self, excerpt: str, *, numbers: tuple[str, ...] | None = None, title: str = "") -> bool:
        fields = numbers if numbers is not None else material_numbers(excerpt)
        if self.certificate and self.certificate not in fields:
            return False
        for keyword in KEYWORD.findall(self.question):
            if IDENTIFIER.fullmatch(keyword):
                if keyword not in fields and keyword not in IDENTIFIER.findall(excerpt):
                    return False
            elif keyword not in excerpt and keyword not in title:
                return False
        return True

    def within(self, contract: str) -> "DocumentRequest":
        # 用户直接输入两个无标签编号时，原件登记明确一个、凭证字段明确另一个才命中。
        # 不猜测两个合同之间的关系，不扩展明示原件、凭证或条款的检索范围。
        if (len(self.keys) == 2 and contract in self.keys and self.certificate is None
                and self.topics == [set()] and not re.search(r"合同|协议|文档|原件|凭证|条款", self.question)):
            return replace(self, keys={contract}, certificate=next(iter(self.keys - {contract})))
        return self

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
    original = question
    question = requested_subject(original)
    if question != original.strip() and not (DOCUMENT.search(question) or TOPIC.search(question)):
        return []
    for sentence in re.split(r"[;；。？!！?+\n]", question):
        block = []
        # 已有独立查证项才允许切换原件。“A 和 B 的同一主题”仍保留两个候选并拒绝。
        if first := FIRST_TERM.search(sentence):
            sentence = sentence[:first.end()] + SCOPE_JOIN.sub("，", sentence[first.end():])
        for part in CLAUSES.split(sentence):
            explicit = DOCUMENT.search(part) or TOPIC.search(part) or re.search(r"合同|协议|原件|文档", part)
            if not explicit and (COMMAND.search(part) or business_tools(part)):
                continue
            identity = KEYWORD.sub("", part)
            for field in reversed(list(certificate_fields(identity))):
                identity = identity[:field.start] + " " + identity[field.end:]
            keys = {file_stem(key) for key in IDENTIFIER.findall(identity)} - {"MCP", "STOP", "SQL", "PDF"}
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
        by_contract: dict[str, list[str]] = {}
        for part, keys in block:
            if PRESENTATION.fullmatch(part) and len(all_keys) > 1:
                continue
            scope = keys or local or all_keys
            if len(scope) > 1:
                return [(question, all_keys)]
            by_contract.setdefault(next(iter(scope), ""), []).append(part)
        for identity, pieces in by_contract.items():
            bound.setdefault(identity, []).append("，".join(pieces))
    return [("；".join(parts), {key} if key else set()) for key, parts in bound.items()] or [(question, all_keys)]


def requested_terms(question: str, plan: Plan) -> list[DocumentRequest]:
    requests = []
    for subject, keys in document_subjects(question, plan):
        sensitive = set(SENSITIVE.findall(subject))
        numbers = certificate_numbers(subject)
        topics = set(TOPIC.findall(subject))
        if not numbers and "凭证" in subject:
            # 无字段名的检索分开处理合同范围和凭证后的检索词，绝不推断跨文件关系。
            prefix, _, suffix = subject.partition("凭证")
            # 无字段名时只解释本子句的检索词，下一子句可能另有明确的合同号。
            words = set(IDENTIFIER.findall(CLAUSES.split(suffix, maxsplit=1)[0]))
            named = {file_stem(key) for key in IDENTIFIER.findall(prefix)}
            if words and words <= keys and keys - words == named:
                for key in sorted(named) or [""]:
                    for word in sorted(words):
                        requests.append(DocumentRequest(subject, {key} if key else set(), [set()], sensitive, word))
                continue
        for number in numbers:
            requests.append(DocumentRequest(subject, keys, [set()], sensitive, number))
        if numbers:
            # 号码是检索条件。普通条款可以另列，不能因事项词相同就引用其他凭证。
            topics.difference_update({"验收签字", "交付复核", "交付复核凭证"})
        if not topics and not numbers:
            phrases = re.findall(r"([\u4e00-\u9fff]{2,14})条款", subject)
            phrases.extend(re.findall(r"的\s*([\u4e00-\u9fff]{2,24})原文", subject))
            for phrase in phrases:
                noun = re.sub(r"^.*(?:请|查|核对|关于|有关|的)", "", phrase)
                if len(noun) >= 2 and noun not in {"正式", "相关", "合同", "协议", "文档"} and not TOPIC.search(noun):
                    topics.add(noun)
            if "凭证" in subject and not topics:
                topics.add("凭证")
        keywords = {m[1] for m in KEYWORD.finditer(subject)}
        topic_groups = [{topic} for topic in sorted(topics - PAYMENT)]
        if topics & PAYMENT:
            topic_groups.append(set(PAYMENT))
        if keywords and not numbers:
            topic_groups = [{keyword} for keyword in sorted(keywords)]
        if topic_groups or not numbers:
            requests.append(DocumentRequest(subject, keys, topic_groups or [set()], sensitive))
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


def readable_sources(
    db: Session, context: PermissionContext, space: int, documents: set[int],
) -> dict[int, list[qa_material.Source]]:
    # 识别页只用于定位。原文和上下文都必须来自本人的正式材料，不能读回已撤销的事实。
    result: dict[int, list[qa_material.Source]] = {}
    if documents:
        for item in qa_material.materials(db, context, space, documents):
            result.setdefault(item.document_id, []).extend(item.sources)
    return result


def contract_label(filename: str, sources: Sequence[qa_material.Source]) -> str:
    # 原始识别页仅用于排除冲突。页面中已经撤销或被复核替代的编号不得回显。
    labels = declared_ids(line for source in sources for line in source.excerpt.splitlines())
    if len(labels) > 1:
        return ""
    return next(iter(labels), file_stem(filename))


def contains_term(excerpt: str, topics: set[str]) -> bool:
    if not topics or any(topic in excerpt for topic in topics):
        return True
    return bool(topics & PAYMENT and re.search(r"(?:验收|签字|交付|到货|开票).{0,12}(?:后|之日).{0,12}(?:付款|支付)", excerpt))


# 区分独立题头、同行的条款名和正文。对凭证号只做原件字段检索，不据此断言事项归属。
CLAUSE_LABEL = re.compile(r"^[^。；，：:]{0,32}(?:条件|节点|条款|义务|责任|期限|标准|约定)(?:\s*[:：]|$)")
CORRECTION = re.compile(r"^(?:更正|修正|勘误|作废|变更)(?:说明|记录)?\s*[:：]")
REVIEW_LABEL = re.compile(r"^(?:复核|核对)(?:约定|说明|记录)\s*[:：]")
REQUIREMENT = re.compile(r"(?:提交|提供|出具|出示|收到|收齐|取得|交验|附上)[^。；，：:]{0,18}凭证")
PAYMENT_PROOF = re.compile(r"凭证[^。；，：:]{0,12}(?:后|之日|为前提|(?:作为|用作|为)(?:付款|支付|结算)(?:依据|材料|条件))")


def section_title(text: str) -> bool:
    if re.match(r"^#{1,6}\s+", text):
        return True
    if CORRECTION.match(text) or REVIEW_LABEL.match(text):
        return False
    # 题头末尾的括注可以带逗号，参与上下文展示但不参加题头形状判断。
    label = re.sub(r"\s*(?:（[^（）]*）|\([^()]*\))$", "", text).rstrip("：:")
    if re.search(r"[。！？；，]", label):
        return False
    if (text.startswith("#") or is_section_heading(label)) and not CLAUSE_LABEL.match(label):
        return True
    if REQUIREMENT.search(text):
        return False
    if label.endswith(("凭证", "的合同", "的协议")) or CLAUSE_LABEL.fullmatch(label):
        return True
    # 没有 Markdown 标记的独立凭证题头也可以带编号。正文中的带号陈述仍有自己的原页框。
    return any(label.endswith(number) for number in material_numbers(label)) or any(
        match.end() == len(label) for match in TOPIC.finditer(label)
    )


def requires_reference(title: str, text: str, numbers: tuple[str, ...]) -> bool:
    if numbers:
        return True
    # 履约条件中的凭证是所要求的材料。这里只决定查阅提示。
    clause = CLAUSE_LABEL.match(title.lstrip("# ")) or CLAUSE_LABEL.match(text) or re.search(r"付款|支付", text)
    condition = REQUIREMENT.search(text) or PAYMENT_PROOF.search(text)
    return ("凭证" in title or "凭证" in text) and not (clause and condition)


@dataclass(frozen=True)
class Evidence:
    source: qa_material.Source
    title: str
    numbers: tuple[str, ...]
    reference_only: bool
    context: str

    def matches(self, terms: set[str]) -> bool:
        if terms == {"凭证"} and not self.reference_only:
            return False
        if not terms.isdisjoint(self.numbers) or contains_term(self.source.excerpt, terms):
            return True
        if not self.title or not contains_term(self.title, terms):
            return False
        # 标题可限定材料，引用必须仍指向正文。独立主题不能借相邻标题冒充条款。
        return "凭证" in self.title or bool(
            (self.title.endswith(("的合同", "的协议")) or not TOPIC.search(self.source.excerpt))
            and re.search(r"(?:按|应|须|后|之日起|不得|元|[0-9]%|万分之|记录|确认|约定)", self.source.excerpt)
        )


def sections(
    sources: Sequence[qa_material.Source], pages: dict[int, RecognitionPage], *,
    filename: str, terms: set[str],
) -> Iterable[tuple[str, list[qa_material.Source]]]:
    """从授权正文搭建段落。检索词只帮助恢复物理连续的行内断词。"""
    title = ""
    body: list[qa_material.Source] = []
    office = filename.lower().endswith(tuple(MIME_TYPES))
    for passage in passages(sources, pages, office=office, terms=terms):
        source = passage.source
        text = source.excerpt
        omitted = INSTRUCTION.search(text) or REGISTERED.match(text)
        heading = source.evidence_id is None and section_title(text)
        label = CLAUSE_LABEL.match(text)
        starts_clause = (label and not (REVIEW_LABEL.match(text) or CORRECTION.match(text))
                         and label[0].rstrip(" ：:") not in title)
        if not passage.adjacent or omitted or heading or starts_clause or is_section_heading(text):
            if body:
                yield title, body
            title, body = "", []
        if omitted:
            continue
        if heading:
            title = text
        else:
            body.append(source)
    if body:
        yield title, body


def document_evidence(
    sources: Sequence[qa_material.Source], pages: dict[int, RecognitionPage], *, filename: str = "",
    terms: set[str] | None = None,
) -> Iterable[Evidence]:
    """按原件顺序保留每段的出处。只有明确的同号原文才能在不同段之间补充更正上下文。"""
    excerpts: list[str] = []
    entries: list[tuple[int, Evidence]] = []
    surroundings: dict[int, range] = {}
    numbered: dict[str, set[int]] = {}
    for title, body in sections(sources, pages, filename=filename, terms=terms or set()):
        header_numbers = material_numbers(title)
        start = len(excerpts)
        if title:
            excerpts.append(title)
        region = range(start, len(excerpts) + len(body))
        previous: tuple[str, ...] = ()
        for part in body:
            numbers = material_numbers(part.excerpt) or header_numbers
            if not numbers and CORRECTION.match(part.excerpt):
                numbers = previous
            previous = numbers
            pos = len(excerpts)
            excerpts.append(part.excerpt)
            for number in numbers:
                numbered.setdefault(number, set()).add(pos)
            reference = requires_reference(title, part.excerpt, numbers)
            entries.append((pos, Evidence(part, title, numbers, reference, part.excerpt)))
            if reference:
                nearby = range(max(region.start, pos - 1), min(region.stop, pos + 2))
                surroundings[pos] = region if "凭证" in title else nearby

    # 同一段的标题和正文共享上下文，独立记载只附相邻可见行。用下标去重，不能删去异处同文。
    for pos, item in entries:
        if not item.reference_only:
            yield item
            continue
        positions = set(surroundings[pos])
        for number in item.numbers:
            for other in numbered[number]:
                positions.update(surroundings[other])
        yield replace(item, context="\n".join(excerpts[i] for i in sorted(positions)))


def anchors_for(
    sources: Sequence[qa_material.Source], pages: dict[int, RecognitionPage], topics: set[str],
) -> list[qa_material.Source]:
    return [item.source for item in document_evidence(sources, pages, terms=topics) if item.matches(topics)]


def needs_manual_preview(
    sources: Sequence[qa_material.Source], pages: dict[int, RecognitionPage], *, filename: str = "",
    terms: set[str],
) -> bool:
    return unresolved_wrap(sources, pages, office=filename.lower().endswith(tuple(MIME_TYPES)), terms=terms)


def citation(
    space: int, document: int, filename: str, version: str, contract: str, item: Evidence,
) -> JsonObject:
    anchor = item.source
    return {
        "source": "document", "space_id": space, "document_id": document,
        "filename": filename, "evidence_id": anchor.evidence_id, "page_no": anchor.page_no,
        "bbox": list(anchor.bbox), "excerpt": anchor.excerpt, "context": item.context,
        "contract": contract, "document_version": version, "certificates": list(item.numbers),
    }
