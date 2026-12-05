from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads
from math import dist, sqrt
from typing import NamedTuple

from sqlalchemy import Select, cast, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext
from app.modules.knowledge.models import Access, Document, SpaceMember
from app.modules.knowledge.permissions import formal_document_condition, readable_document_ids
from app.modules.knowledge.qa_models import Embedding, Vector
from app.modules.knowledge.review_extraction import quality_issue
from app.modules.knowledge.review_models import FormalEvidence, RecognitionJob, ReviewFact
from app.modules.knowledge.review_service import formal_evidence_query
from app.modules.knowledge.review_types import RecognitionPage
from app.modules.knowledge.service import member_access, read_eligible_user_ids
from app.modules.system.models import User

CHUNK_CHARS = 1200
RESULT_LIMIT = 8
MODEL_BATCH = 16


class Source(NamedTuple):
    page_no: int
    bbox: tuple[float, float, float, float]
    excerpt: str
    evidence_id: int | None = None


@dataclass(frozen=True)
class Material:
    document_id: int
    filename: str
    sources: tuple[Source, ...]

    @property
    def text(self) -> str:
        return "\n".join(source.excerpt for source in self.sources)

    def digest(self, model: str) -> str:
        identity = dumps([model, self.document_id, self.filename, self.sources], ensure_ascii=False)
        return sha256(identity.encode()).hexdigest()


def recognized_material(
    document_id: int, filename: str, pages: Iterable[RecognitionPage]
) -> Iterable[Material]:
    for page in pages:
        excerpts = []
        boxes = []
        size = 0
        for line in page.lines:
            if quality_issue([line]):
                continue
            excerpt = line.text.strip()[:CHUNK_CHARS]
            if not excerpt:
                continue
            if excerpts and size + len(excerpt) > CHUNK_CHARS:
                yield Material(document_id, filename, (page_source(page.page_no, excerpts, boxes),))
                excerpts, boxes, size = [], [], 0
            excerpts.append(excerpt)
            boxes.append(line.bbox)
            size += len(excerpt) + 1
        if excerpts:
            yield Material(document_id, filename, (page_source(page.page_no, excerpts, boxes),))


def page_source(
    page: int, text: list[str], boxes: list[tuple[float, float, float, float]]
) -> Source:
    left, top, right, bottom = zip(*boxes, strict=True)
    return Source(page, (min(left), min(top), max(right), max(bottom)), "\n".join(text))


def formal_source(row: FormalEvidence) -> Source | None:
    # 旧原文框只用作定位。模型正文取 #14 的当前核准值。
    if not row.data["evidence"] or row.data["value"] is None:
        return None
    anchor = row.data["evidence"][0]
    value = row.data["value"]
    if row.field in {"contract_total", "advance_payment"}:
        value = f"{value}元"
    elif row.field == "advance_rate":
        value = f"{Decimal(value) * 100:g}%"
    excerpt = f"{row.data['label']} {value}"
    if row.data.get("goods_owner"):
        excerpt += f"（适用货物 {row.data['goods_owner']}）"
    return Source(anchor["page_no"], tuple(anchor["bbox"]), excerpt, row.id)


def eligible_documents(context: PermissionContext, space_id: int) -> Select[tuple[int]]:
    return (
        readable_document_ids(context, space_id)
        .join(RecognitionJob, RecognitionJob.document_id == Document.id)
        .where(formal_document_condition(), RecognitionJob.status == "READY")
    )


def materials(
    db: Session, context: PermissionContext, space_id: int, ids: set[int] | None = None
) -> list[Material]:
    eligible = eligible_documents(context, space_id)
    if ids is not None:
        eligible = eligible.where(Document.id.in_(ids))
    has_review = select(ReviewFact.id).where(ReviewFact.document_id == Document.id).exists()
    documents = db.execute(
        select(Document.id, Document.filename, RecognitionJob.pages, has_review)
        .join(RecognitionJob, RecognitionJob.document_id == Document.id)
        .where(Document.id.in_(eligible))
        .order_by(Document.id)
    ).all()
    reviewed = {document_id for document_id, _, _, review in documents if review}
    facts: dict[int, list[Source]] = defaultdict(list)
    if reviewed:
        for row in db.scalars(
            formal_evidence_query(context)
            .where(
                FormalEvidence.document_id.in_(eligible), FormalEvidence.document_id.in_(reviewed)
            )
            .order_by(FormalEvidence.id)
        ):
            if source := formal_source(row):
                facts[row.document_id].append(source)
    result = []
    for document_id, filename, pages, review in documents:
        if review:
            # 复核文档由正式出口统一提供，原扫描和疑难字段不作为问答正文。
            for group in groups(facts[document_id]):
                result.append(Material(document_id, filename, group))
        else:
            result.extend(
                recognized_material(
                    document_id, filename, (RecognitionPage.model_validate(page) for page in pages)
                )
            )
    return result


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


def eligible_for_index(db: Session, document: Document, workspace_id: int) -> bool:
    if (
        db.scalar(
            select(Document.id).where(Document.id == document.id, formal_document_condition())
        )
        is None
    ):
        return False
    members = (
        select(SpaceMember.user_id)
        .join(User, User.id == SpaceMember.user_id)
        .where(SpaceMember.space_id == document.space_id, ~User.must_change_password)
    )
    readers = read_eligible_user_ids(db, workspace_id, members)
    access = member_access(db, document.space_id, document_id=document.id, user_ids=readers)
    return Access.READ in access.values()


def cached_digests(db: Session, items: dict[str, Material], dimensions: int) -> set[str]:
    return set(
        db.scalars(
            select(Embedding.digest).where(
                Embedding.digest.in_(items), Embedding.dimensions == dimensions
            )
        )
    )


def store_vectors(db: Session, items: Iterable[tuple[str, Material, list[float]]]) -> None:
    postgres = db.get_bind().dialect.name == "postgresql"
    insert = pg_insert(Embedding) if postgres else sqlite_insert(Embedding)
    rows = []
    for digest, item, vector in items:
        serialized = dumps(vector, separators=(",", ":"))
        rows.append(
            {
                "document_id": item.document_id,
                "digest": digest,
                "dimensions": len(vector),
                "vector": cast(literal(serialized), Vector()) if postgres else serialized,
            }
        )
    if rows:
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
        # 固定排序的输入集合，避免向量算子从不合格资料计算距离或提前截断。
        eligible = vectors.cte("authorized_material").prefix_with("MATERIALIZED")
        vector = cast(literal(dumps(query, separators=(",", ":"))), Vector())
        distance = eligible.c.vector.op("<=>")(vector)
        keys = db.scalars(
            select(eligible.c.digest).order_by(distance, eligible.c.digest).limit(RESULT_LIMIT)
        )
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
