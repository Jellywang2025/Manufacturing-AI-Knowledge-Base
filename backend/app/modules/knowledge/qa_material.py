import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache
from hashlib import sha256
from json import dumps, loads
from math import dist, sqrt
from pathlib import PurePath
from typing import Any, NamedTuple
from unicodedata import east_asian_width

from sqlalchemy import Select, bindparam, cast, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    active_user_condition,
    current_web_credential_condition,
)
from app.infra.pgvector import Vector, quoted_schema, vector_schema
from app.modules.knowledge._qa_boundaries import has_ascii_word_neighbors, outer_positions
from app.modules.knowledge.models import Access, Document, Scope, Space, SpaceMember, UserGrant
from app.modules.knowledge.ocr_release import scan_material_text
from app.modules.knowledge.permissions import (
    READ,
    document_access,
    formal_document_condition,
    readable_document_ids,
)
from app.modules.knowledge.qa_models import Embedding
from app.modules.knowledge.review_extraction import (
    AMOUNT_FIELDS,
    NUMBER,
    UPPER_DIGITS,
    normalized,
    quality_issue,
    upper_yuan,
)
from app.modules.knowledge.review_models import FormalEvidence, RecognitionJob, ReviewFact
from app.modules.knowledge.review_service import formal_evidence_query
from app.modules.knowledge.review_types import RecognitionPage, SourceAnchor
from app.modules.system.models import Role, RolePermission, User, UserRole, Workspace

CHUNK_CHARS = 1200
RESULT_LIMIT = 8
MODEL_BATCH = 16
FINANCIAL_FIELDS = {
    "contract_total": re.compile(r"合同(?:\s|的)*(?:总?金额|总价|总额|价款|汇总)|价税合计"),
    "advance_payment": re.compile(r"预付(?:款|金额)|首付款|首笔(?:打款|支付|货款)"),
    "advance_rate": re.compile(r"(?:预付|首付)(?:款)?(?:比例|比率|比重|占比)"),
}
REVIEW_CLAUSES = {
    **FINANCIAL_FIELDS,
    "delivery_date": re.compile(r"交货|交付|供货"),
    "completion_deadline": re.compile(r"交货|交付|供货"),
    "delivery_batches": re.compile(r"分批|批次"),
    "delivery_place": re.compile(r"地点|地址|卸货|仓库"),
    "actual_arrival_date": re.compile(r"实际到货|已到货|实际收货"),
}
CLAUSE_BREAK = re.compile(r"([；。;！!？?]|(?<!\d)[,，]|[,，](?!\d{3}(?!\d)))")
OTHER_CONTRACT = re.compile(
    r"(?:另一|上一|下一)(?:份|笔|宗).{0,12}?合同|(?:其他|别的)合同|"
    r"(?:19|20)\d{2}年(?:度)?(?:的)?旧合同"
)
THIS_CONTRACT = re.compile(r"本合同|当前合同")
AMOUNT_PREFIX = re.compile(
    r"^(?:暂(?:按|以|为|计|列|定)|折合|折算(?:后)?|即(?:为)?|"
    r"合计|计为|含税(?:为)?|不含税(?:为)?|按|约(?:为)?|为)\s*"
)
AMOUNT_ACTION = re.compile(
    r"(?:计列|计取|计算|结算|支付|计入|为准|暂估|暂定|暂列|执行)"
    r"(?:(?:本|该)(?:合同|协议|期|批|笔|月)(?:的)?)?"
    r"(?:(?:预估|应付|应结)(?:账款|款项|金额|款)|(?:合同)?(?:价款|总金额)|往来账款)?"
    r"(?:入账|处理|办理|待核|中|内)?"
)
MONEY_QUALIFIER = re.compile(r"\(\s*(?:含税|不含税|暂估)\s*\)")
NUMBER_TOKEN = re.compile(
    rf"(?<![0-9A-Za-z])(?P<value>{NUMBER})\s*"
    r"(?P<unit>百万元|十万元|万元|千元|百元|元|万|%)?(?![0-9A-Za-z])"
)
UPPER_MONEY = re.compile(rf"(?P<upper>[{UPPER_DIGITS}拾佰仟万]+)元(?:整|正)?")
AMOUNT_SCALE = {
    None: 0,
    "元": 0,
    "百元": 2,
    "千元": 3,
    "万": 4,
    "万元": 4,
    "十万元": 5,
    "百万元": 6,
}


class Source(NamedTuple):
    page_no: int
    bbox: tuple[float, float, float, float]
    excerpt: str
    evidence_id: int | None = None
    inline_spans: tuple[tuple[int, int], ...] | None = None

    def index_fields(self) -> tuple[Any, ...]:
        return self[:4] if self.inline_spans is None else tuple(self)


class ReviewedRegion(NamedTuple):
    anchor: SourceAnchor
    separate_clauses: bool


def continues_amount(text: str) -> bool:
    value = AMOUNT_PREFIX.sub("", text, count=1).removeprefix("人民币").lstrip(" ￥¥")
    token = NUMBER_TOKEN.match(value) or UPPER_MONEY.match(value)
    if token is None:
        return False
    remainder = MONEY_QUALIFIER.sub("", value[token.end() :]).strip()
    # 动作后出现完整的另一个业务宾语时，仍保留该条款。
    return remainder in {"", "整", "正"} or bool(AMOUNT_ACTION.fullmatch(remainder))


@dataclass(frozen=True)
class Material:
    document_id: int
    filename: str
    sources: tuple[Source, ...]

    @property
    def text(self) -> str:
        return "\n".join(source.excerpt for source in self.sources)

    def digest(self, model: str) -> str:
        # 原摘要还用于召回同分排序，行归属信息不进入排序键。
        sources = [source[:4] for source in self.sources]
        identity = dumps([model, self.document_id, self.filename, sources], ensure_ascii=False)
        return sha256(identity.encode()).hexdigest()


@dataclass
class ReviewExclusions:
    anchors: dict[int, list[ReviewedRegion]] = field(default_factory=lambda: defaultdict(list))
    phrases: set[str] = field(default_factory=set)
    short_phrases: set[str] = field(default_factory=set)
    values: dict[str, set[Decimal]] = field(default_factory=lambda: defaultdict(set))
    labels: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def refers_to_field(self, field_name: str, text: str) -> bool:
        label = REVIEW_CLAUSES.get(field_name)
        return bool(label and label.search(text)) or any(
            value in text for value in self.labels[field_name]
        )

    def refers_to_other_contract(self, text: str) -> bool:
        other = OTHER_CONTRACT.search(text)
        if other is None or THIS_CONTRACT.search(text):
            return False
        # 只有金额标签前的对象限定生效。金额后的款项说明不能改变字段归属。
        positions = [
            match.start()
            for pattern in FINANCIAL_FIELDS.values()
            if (match := pattern.search(text))
        ]
        positions.extend(
            position
            for labels in self.labels.values()
            for label in labels
            if (position := text.find(label)) >= 0
        )
        return bool(positions) and other.start() <= min(positions)

    def add(self, fact_field: str, record: dict[str, Any]) -> None:
        if label := record.get("label"):
            self.labels[fact_field].add(normalized(label))
        monetary = fact_field in AMOUNT_FIELDS or fact_field.endswith(
            ("_unit_price", "_subtotal", "_amount")
        )
        if monetary:
            for key in ("value", "printed_value"):
                text = str(record.get(key, ""))
                if re.fullmatch(NUMBER, text):
                    self.values[fact_field].add(Decimal(text.replace(",", "")))
        for key in ("evidence", "context", "calculation_source"):
            for source in record.get(key, ()):
                anchor = SourceAnchor.model_validate(source)
                clauses = [
                    part
                    for value in CLAUSE_BREAK.split(anchor.text)[::2]
                    if (part := normalized(value))
                ]
                related = []
                following_value = False
                for part in clauses:
                    following_value = self.refers_to_field(fact_field, part) or bool(
                        monetary and following_value and continues_amount(part)
                    )
                    if following_value:
                        related.append(part)
                separate = bool(related and len(related) < len(clauses))
                self.anchors[anchor.page_no].append(ReviewedRegion(anchor, separate))
                for part in related if separate else (anchor.text,):
                    text = "".join(normalized(part).split())
                    (self.phrases if len(text) >= 6 else self.short_phrases).add(text)

    def clear_text(self, line: SourceAnchor) -> str:
        x1, y1, x2, y2 = line.bbox
        compact_line = "".join(normalized(line.text).split())
        if any(
            max(x1, left) < min(x2, right)
            and max(y1, top) < min(y2, bottom)
            and not (separate and compact_line == "".join(normalized(anchor.text).split()))
            for anchor, separate in self.anchors.get(line.page_no, ())
            for left, top, right, bottom in (anchor.bbox,)
        ):
            return ""
        text = line.text.strip()
        parts = CLAUSE_BREAK.split(text)
        clear = []
        for index in range(0, len(parts), 2):
            part = normalized(parts[index])
            compact = "".join(part.split())
            # 同一页可能并列说明另外一份合同。仅有明确对象区分时保留该条款。
            if self.refers_to_other_contract(part):
                clear.append("".join(parts[index : index + 2]))
                continue
            if (
                not compact
                or compact in self.short_phrases
                or any(phrase in compact for phrase in self.phrases)
            ):
                continue
            if self.values and self.repeats_reviewed_value(part):
                continue
            clear.append("".join(parts[index : index + 2]))
        return "".join(clear).strip()

    def repeats_reviewed_value(self, text: str) -> bool:
        # 仅匹配对应业务字段或无标签的数值单元。独立条款可使用相同的金额。
        unlabelled = text.removeprefix("人民币").lstrip(" ￥¥")
        bare_value = NUMBER_TOKEN.fullmatch(unlabelled) or UPPER_MONEY.fullmatch(unlabelled)
        for field_name, values in self.values.items():
            if not bare_value and not self.refers_to_field(field_name, text):
                continue
            # 预付款比例属于单独字段。避免把百分比中的数字识别成预付款金额。
            if field_name == "advance_payment" and FINANCIAL_FIELDS["advance_rate"].search(text):
                continue
            for token in NUMBER_TOKEN.finditer(text):
                unit = token["unit"]
                if field_name == "advance_rate":
                    scale = -2 if unit == "%" else 0 if unit is None else None
                else:
                    scale = AMOUNT_SCALE.get(unit)
                if (
                    scale is not None
                    and Decimal(f"{token['value'].replace(',', '')}e{scale}") in values
                ):
                    return True
            if field_name != "advance_rate" and any(
                upper_yuan(token["upper"]) in values for token in UPPER_MONEY.finditer(text)
            ):
                return True
        return False


def _office_break_in_apostrophe(previous: str, current: str) -> bool:
    seam = previous + current[:2]
    return any(
        seam[index] in "'’＇" and has_ascii_word_neighbors(seam, index)
        for index in (len(previous) - 1, len(previous))
    )


def recognized_material(
    document_id: int,
    filename: str,
    pages: Iterable[RecognitionPage],
    excluded: ReviewExclusions | None = None,
) -> Iterable[Material]:
    from app.modules.knowledge.office_parser import MIME_TYPES, ROW_CAPACITY

    office_rows = PurePath(filename).suffix.casefold() in MIME_TYPES
    endings: list[str] = []
    previous_tail = ""
    certain = True
    for page in pages:
        excerpts = []
        boxes = []
        inline_spans = []
        size = 0
        for line in page.lines:
            raw = line.text
            original = raw.strip()
            # 即使正文会过滤，也要先经过原文边界扫描。这里不会保存被过滤的文字。
            fully_visible = sum(1 for _ in outer_positions(raw, endings)) == len(raw)
            # Office 行可能是渲染换行。满宽行及其紧接的行没有完整原始行证明。
            full = office_rows and sum(
                2 if east_asian_width(char) in {"W", "F", "A"} else 1 for char in raw
            ) >= ROW_CAPACITY - 1
            if previous_tail and _office_break_in_apostrophe(previous_tail, raw):
                # 无法确认这条渲染边是换行还是词内撇号，后文不能据此证明已退出引语。
                certain = False
            complete = certain and fully_visible and not (full or previous_tail)
            previous_tail = raw[-2:] if full else ""
            if quality_issue([line]):
                continue
            text = excluded.clear_text(line) if excluded is not None else original
            if page.source == "LOCAL_CPU":
                text = scan_material_text(text)
            inline = (
                complete and text == original and len(text) <= CHUNK_CHARS
                and (":" in text or "：" in text) and "\n" not in text and "\r" not in text
            )
            for start in range(0, len(text), CHUNK_CHARS):
                excerpt = text[start : start + CHUNK_CHARS]
                if excerpts and size + len(excerpt) > CHUNK_CHARS:
                    yield Material(
                        document_id, filename, (page_source(page.page_no, excerpts, boxes, inline_spans),)
                    )
                    excerpts, boxes, inline_spans, size = [], [], [], 0
                if inline:
                    inline_spans.append((size, size + len(excerpt)))
                excerpts.append(excerpt)
                boxes.append(line.bbox)
                size += len(excerpt) + 1
        if excerpts:
            yield Material(document_id, filename, (page_source(page.page_no, excerpts, boxes, inline_spans),))


def page_source(
    page: int, text: list[str], boxes: list[tuple[float, float, float, float]],
    inline_spans: list[tuple[int, int]],
) -> Source:
    left, top, right, bottom = zip(*boxes, strict=True)
    return Source(
        page, (min(left), min(top), max(right), max(bottom)), "\n".join(text),
        inline_spans=tuple(inline_spans),
    )


def formal_source(row: FormalEvidence) -> Source | None:
    # 旧原文框只用作定位。模型正文取 #14 的当前核准值。
    if not row.data["evidence"] or row.data["value"] is None:
        return None
    anchor = row.data["evidence"][0]
    value = row.data["value"]
    if row.field in {"contract_total", "advance_payment"} or row.field.endswith(
        ("_unit_price", "_subtotal", "_amount")
    ):
        value = f"{value}元"
    elif row.field == "advance_rate":
        value = f"{Decimal(value) * 100:g}%"
    excerpt = f"{row.data['label']} {value}"
    if row.data.get("goods_owner"):
        excerpt += f"（适用货物 {row.data['goods_owner']}）"
    return Source(anchor["page_no"], tuple(anchor["bbox"]), excerpt, row.id)


def readable_formal_document_ids(context: PermissionContext, space_id: int) -> Select[tuple[int]]:
    return readable_document_ids(context, space_id).where(
        formal_document_condition(), current_web_credential_condition(context),
    )


def eligible_documents(context: PermissionContext, space_id: int) -> Select[tuple[int]]:
    return (
        readable_formal_document_ids(context, space_id)
        .join(RecognitionJob, RecognitionJob.document_id == Document.id)
        .where(RecognitionJob.status == "READY")
    )


def materials(
    db: Session, context: PermissionContext, space_id: int, ids: set[int] | None = None
) -> list[Material]:
    eligible = eligible_documents(context, space_id)
    if ids is not None:
        eligible = eligible.where(Document.id.in_(ids))
    return material_for_documents(db, eligible, formal_evidence_query(context))


def load_worker_materials(db: Session, document_id: int) -> Callable[[], list[Material]]:
    # 调用者已验证真实读者资格。工作进程只载入指定原件当前的正式事实。
    eligible = select(Document.id).where(Document.id == document_id, formal_document_condition())
    formal = (
        select(FormalEvidence)
        .join(ReviewFact, ReviewFact.current_evidence_id == FormalEvidence.id)
        .where(ReviewFact.active)
    )
    return load_material_rows(db, eligible, formal)


def material_for_documents(
    db: Session, eligible: Select[tuple[int]], formal: Select[tuple[FormalEvidence]],
) -> list[Material]:
    return load_material_rows(db, eligible, formal)()


def load_material_rows(
    db: Session, eligible: Select[tuple[int]], formal: Select[tuple[FormalEvidence]],
) -> Callable[[], list[Material]]:
    documents = db.execute(
        select(Document.id, Document.filename, RecognitionJob.pages)
        .join(RecognitionJob, RecognitionJob.document_id == Document.id)
        .where(Document.id.in_(eligible))
        .order_by(Document.id)
    ).all()
    review_rows = db.scalars(select(ReviewFact).where(ReviewFact.document_id.in_(eligible))).all()
    old_rows: Sequence[FormalEvidence] = ()
    formal_rows: Sequence[FormalEvidence] = ()
    if review_rows:
        # 包含旧证据框。更正可移动原文定位，旧框和重复旧表述仍不得回到正文。
        old_rows = db.scalars(
            select(FormalEvidence).where(FormalEvidence.document_id.in_(eligible))
        ).all()
        formal_rows = db.scalars(
            formal.where(FormalEvidence.document_id.in_(eligible)).order_by(FormalEvidence.id)
        ).all()

    def assemble() -> list[Material]:
        # 这里只读已载入的行，工作进程可以在释放连接后再校验页面和切块。
        exclusions: dict[int, ReviewExclusions] = defaultdict(ReviewExclusions)
        facts: dict[int, list[Source]] = defaultdict(list)
        for row in review_rows:
            exclusions[row.document_id].add(row.field, row.data)
        for row in old_rows:
            exclusions[row.document_id].add(row.field, row.data)
        for row in formal_rows:
            if source := formal_source(row):
                facts[row.document_id].append(source)
        result = []
        for document_id, filename, pages in documents:
            for group in groups(facts[document_id]):
                result.append(Material(document_id, filename, group))
            result.extend(
                recognized_material(
                    document_id,
                    filename,
                    (RecognitionPage.model_validate(page) for page in pages),
                    exclusions.get(document_id),
                )
            )
        return result

    return assemble


def groups(sources: list[Source]) -> Iterable[tuple[Source, ...]]:
    group: list[Source] = []
    size = 0
    for source in sources:
        if group and size + len(source.excerpt) > CHUNK_CHARS:
            yield tuple(group)
            group, size = [], 0
        group.append(source)
        size += len(source.excerpt) + 1
    if group:
        yield tuple(group)


def lock_material(db: Session, workspace_id: int, space_id: int, document_ids: set[int]) -> None:
    """与模型配置、空间授权及识别/复核的写入使用同一组行锁。"""
    if db.get_bind().dialect.name != "postgresql":
        return
    db.scalar(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(read=True))
    db.scalar(select(Space.id).where(Space.id == space_id).with_for_update(read=True))
    db.scalars(
        select(Document.id)
        .where(Document.space_id == space_id, Document.id.in_(document_ids))
        .order_by(Document.id)
        .with_for_update(read=True)
    ).all()


def lock_readers(db: Session, workspace_id: int, user_ids: set[int] | Select[tuple[int]]) -> None:
    if db.get_bind().dialect.name != "postgresql":
        return
    db.scalars(
        select(Role.id)
        .where(Role.workspace_id == workspace_id)
        .order_by(Role.id)
        .with_for_update(read=True)
    ).all()
    db.scalars(
        select(User.id).where(User.id.in_(user_ids)).order_by(User.id).with_for_update(read=True)
    ).all()


@cache
def index_has_readers():
    company_readers = (
        select(User.id).select_from(User)
        .join(SpaceMember, SpaceMember.user_id == User.id)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .join(RolePermission, RolePermission.role_id == Role.id)
        .where(
            SpaceMember.space_id == Space.id, User.workspace_id == Space.workspace_id,
            ~User.is_fde_admin, active_user_condition(),
            Role.workspace_id == Space.workspace_id, Role.is_active, Role.deleted_at.is_(None),
            RolePermission.permission_code == READ,
            document_access(User.id, User.dept_id) == Access.READ,
        )
        .correlate(Document, Space).exists()
    )
    explicitly_authorized_admin = (
        select(UserGrant.user_id).join(User, User.id == UserGrant.user_id)
        .where(
            UserGrant.document_id == Document.id, UserGrant.access == Access.READ,
            User.is_fde_admin, active_user_condition(), Document.scope_type != Scope.UNSET,
        )
        .correlate(Document).exists()
    )
    return or_(company_readers, explicitly_authorized_admin)


_INDEXABLE_DOCUMENT = (
    select(Document.id).join(Space, Space.id == Document.space_id).where(
        Document.id == bindparam("index_document"),
        Space.workspace_id == bindparam("index_workspace"),
        formal_document_condition(),
        index_has_readers(),
    )
)


def eligible_for_index(db: Session, document: Document, workspace_id: int) -> bool:
    return db.scalar(
        _INDEXABLE_DOCUMENT, {"index_document": document.id, "index_workspace": workspace_id},
    ) is not None


def cached_digests(db: Session, items: dict[str, Material], dimensions: int) -> set[str]:
    return set(
        db.scalars(
            select(Embedding.digest).where(
                Embedding.digest.in_(items), Embedding.dimensions == dimensions
            )
        )
    )


def store_vectors(db: Session, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    postgres = db.get_bind().dialect.name == "postgresql"
    insert = pg_insert(Embedding) if postgres else sqlite_insert(Embedding)
    if postgres:
        vector_type = Vector(vector_schema(db.connection()))
        rows = [{**row, "vector": cast(literal(row["vector"]), vector_type)} for row in rows]
    db.execute(
        insert.values(rows).on_conflict_do_update(
            index_elements=[Embedding.document_id, Embedding.digest],
            set_={"dimensions": insert.excluded.dimensions, "vector": insert.excluded.vector},
            where=Embedding.dimensions != insert.excluded.dimensions,
        )
    )


def rank(
    db: Session,
    context: PermissionContext,
    space_id: int,
    items: dict[str, Material],
    query: Sequence[float],
) -> list[Material]:
    current = eligible_documents(context, space_id).subquery()
    vectors = (
        select(Embedding.digest, Embedding.vector)
        .join(current, current.c.id == Embedding.document_id)
        .where(Embedding.digest.in_(items), Embedding.dimensions == len(query))
    )
    if db.get_bind().dialect.name == "postgresql":
        schema = vector_schema(db.connection())
        vector = cast(literal(dumps(query, separators=(",", ":"))), Vector(schema))
        distance = Embedding.vector.op(f"OPERATOR({quoted_schema(schema)}.<=>)")(vector)
        keys = db.scalars(vectors.with_only_columns(
            Embedding.digest,
        ).order_by(distance, Embedding.digest).limit(RESULT_LIMIT))
        return [items[key] for key in keys]
    # SQLite 的本地入口也只使用当前正式可读的向量。
    normalized_query = normalized_vector(query)
    matches = [
        (dist(normalized_query, normalized_vector(loads(value))), digest)
        for digest, value in db.execute(vectors)
    ]
    return [items[key] for _, key in sorted(matches)[:RESULT_LIMIT]]


def normalized_vector(vector: Sequence[float]) -> list[float]:
    norm = sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector]
