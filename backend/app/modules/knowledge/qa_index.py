"""问答索引的新鲜度、异步补索引与授权混合查询。"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache, lru_cache
from json import dumps, loads
from math import ceil, fsum
from threading import Condition
from time import perf_counter
from typing import Any, NamedTuple

from sqlalchemy import (
    ARRAY,
    Boolean,
    Float,
    Integer,
    Select,
    String,
    and_,
    any_,
    bindparam,
    case,
    cast,
    delete,
    desc,
    func,
    literal,
    literal_column,
    or_,
    select,
    true,
    tuple_,
    union_all,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.engine import Row
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations

from app.core.policy import PermissionContext
from app.infra.embed_client import EMBEDDING_DIMENSIONS
from app.infra.pgvector import Vector, quoted_schema, search_schemas
from app.infra.worker_queue import Task, enqueue, ticks, utc_now
from app.modules.knowledge.models import Document, Space
from app.modules.knowledge.permissions import formal_document_condition, formal_reader_query
from app.modules.knowledge.qa_material import (
    Material,
    Source,
    index_has_readers,
    store_vectors,
)
from app.modules.knowledge.qa_models import Embedding, IndexedDocument
from app.modules.knowledge.review_models import RecognitionJob, ReviewFact
from app.modules.system.models import AuditLog

MIN_SIMILARITY = 0.55
RESULT_LIMIT = 10
POOL_LIMIT = 32
_READABLE_INDEX_LIMIT = 12
WORD = re.compile(r"[a-z0-9]+(?:[-./][a-z0-9]+)*|[\u3400-\u9fff]+")
CHINESE = re.compile(r"[\u3400-\u9fff]")
GENERAL_TERMS = frozenset(
    [
        "请问",
        "请按",
        "请核",
        "请确",
        "请查",
        "说明",
        "一下",
        "多少",
        "是什",
        "什么",
        "何处",
        "如何",
        "哪些",
        "这个",
        "这份",
        "这些",
        "相关",
        "信息",
        "可以",
        "能否",
        "告诉",
        "刚才",
        "提到",
        "再次",
        "确认",
        "复核",
    ]
)


class Stamp(NamedTuple):
    recognition_id: int
    document_version: str
    fact_revision: int


@dataclass(frozen=True)
class Match:
    item: Material
    stamp: Stamp


def search_terms(value: str) -> set[str]:
    terms: set[str] = set()
    for word in WORD.findall(unicodedata.normalize("NFKC", value).casefold()):
        if CHINESE.match(word):
            terms.update(word[index : index + 2] for index in range(len(word) - 1))
        else:
            clean = re.sub(r"[^a-z0-9]", "", word)
            if len(clean) > 1:
                terms.add(clean[:120])
    return terms - GENERAL_TERMS


# 只复用查询结构，空间和可读资料条件每次现取。
_CURRENT_FACT_REVISION = (
    select(func.coalesce(func.sum(ReviewFact.revision), 0))
    .where(ReviewFact.document_id == Document.id)
    .correlate(Document)
    .scalar_subquery()
)
_CURRENT_SOURCE_ROWS = (
    select(
        Document.id.label("document_id"),
        func.coalesce(RecognitionJob.worker_task_id, 0).label("recognition_id"),
        Document.version.label("document_version"),
        _CURRENT_FACT_REVISION.label("fact_revision"),
    )
    .join(RecognitionJob, RecognitionJob.document_id == Document.id)
    .join(Space, Space.id == Document.space_id)
    .where(RecognitionJob.status == "READY", formal_document_condition())
)
_SOURCE_STAMPS = _CURRENT_SOURCE_ROWS.where(
    Space.workspace_id == bindparam("stamp_workspace"),
    Document.id.in_(bindparam("stamp_documents", expanding=True)),
)


def current_sources(workspace_id: int) -> Select:
    # 识别代次覆盖重扫。复核事实修订覆盖更正与撤回。
    return _CURRENT_SOURCE_ROWS.where(Space.workspace_id == workspace_id)


def source_versions() -> Select:
    """供业务依据关联的版本键。正文和可读范围仍须由实际查询者逐次核权。"""
    return _CURRENT_SOURCE_ROWS.add_columns(Space.workspace_id)


@cache
def _readable_stamps(readable: Select[tuple[int]]) -> Select:
    return _SOURCE_STAMPS.where(Document.id.in_(readable))


def source_stamps(
    db: Session,
    workspace: int,
    documents: set[int],
    context: PermissionContext | None = None,
    space: int | None = None,
) -> dict[int, Stamp]:
    if not documents:
        return {}
    query = _SOURCE_STAMPS
    params = {}
    if context is not None:
        assert space is not None
        readable, params = formal_reader_query(context, space)
        query = _readable_stamps(readable)
    params.update(stamp_workspace=workspace, stamp_documents=tuple(documents))
    return {
        doc: Stamp(recognition_id, version, revision)
        for doc, recognition_id, version, revision in db.execute(query, params)
    }


def matches_index(columns, model_revision: str | SQLCoreOperations[str]):
    return (
        (IndexedDocument.document_id == columns.document_id)
        & (IndexedDocument.recognition_id == columns.recognition_id)
        & (IndexedDocument.document_version == columns.document_version)
        & (IndexedDocument.fact_revision == columns.fact_revision)
        & (IndexedDocument.model_revision == model_revision)
    )


class InlineIndexChanges:
    def __init__(self) -> None:
        self._condition = Condition()
        self._generation = 0

    def current(self) -> int:
        with self._condition:
            return self._generation

    def publish(self) -> None:
        with self._condition:
            self._generation += 1
            self._condition.notify_all()

    def wait(self, previous: int, timeout: float) -> int:
        with self._condition:
            self._condition.wait_for(lambda: self._generation != previous, timeout=timeout)
            return self._generation


@dataclass(frozen=True)
class IndexBatch:
    sources: dict[int, Stamp]
    existing: int
    enqueued: int
    tasks: dict[int, int]
    more: bool
    has_eligible: bool


def queue_missing(
    db: Session,
    workspace: int,
    model_revision: str,
    *,
    allowed: Select | None = None,
    limit: int = 12,
) -> bool:
    return bool(
        schedule_missing(db, workspace, model_revision, allowed=allowed, limit=limit).sources
    )


def schedule_missing(
    db: Session,
    workspace: int,
    model_revision: str,
    *,
    allowed: Select | None = None,
    limit: int = 12,
) -> IndexBatch:
    current = current_sources(workspace)
    if allowed is not None:
        current = current.where(Document.id.in_(allowed))
    else:
        current = current.where(index_has_readers())
    probe = _index_probe(current, model_revision, db.get_bind().dialect.name == "postgresql")
    return _schedule_missing(
        db, workspace, model_revision, current, probe, {}, limit,
    )


def _index_probe(
    current: Select, model_revision: str | SQLCoreOperations[str], postgres: bool,
) -> Select:
    # 两个 EXISTS 在同一语句核验。PG 只编译一次授权来源，允许优化器内联并提前停止。
    if postgres:
        sources = current.cte("qa_eligible").prefix_with("NOT MATERIALIZED", dialect="postgresql")
        eligible = select(sources.c.document_id)
        indexed = (
            select(IndexedDocument.document_id)
            .where(matches_index(sources.c, model_revision))
            .correlate(sources)
            .exists()
        )
    else:
        eligible = current.with_only_columns(Document.id)
        indexed = (
            select(IndexedDocument.document_id)
            .where(matches_index(current.selected_columns, model_revision))
            .correlate(Document, RecognitionJob)
            .exists()
        )
    return select(eligible.exists(), eligible.where(~indexed).exists())


@cache
def _readable_index_probe(
    readable: Select[tuple[int]], restricted: bool,
) -> tuple[Select, Select]:
    current = _readable_sources(readable, restricted)
    return current, _index_probe(current, bindparam("qa_index_revision"), False)


def _missing_index_page(source, model_revision: str | SQLCoreOperations[str]) -> Select:
    return (
        select(source)
        .outerjoin(IndexedDocument, matches_index(source.c, model_revision))
        .where(IndexedDocument.document_id.is_(None))
        .order_by(source.c.document_id)
    )


@cache
def _readable_index_page(
    readable: Select[tuple[int]], restricted: bool,
) -> tuple[Select, Select, Select]:
    # 缺索引页和空页的资格检查共享实时来源，允许优化器内联以便使用索引。
    source = _readable_sources(readable, restricted).cte("qa_index_sources")
    source = source.prefix_with("NOT MATERIALIZED")
    revision = bindparam("qa_index_revision")
    workspace = bindparam("qa_scope_workspace")
    credential = _index_credential_revision(workspace)
    cooldown = bindparam("qa_index_cooldown")
    page = _missing_index_page(source, revision).limit(_READABLE_INDEX_LIMIT + 1).subquery()
    task = _index_task(page, workspace, revision, credential, cooldown)
    present = page.c.document_id.is_not(None)
    # 仅处理有界页中的任务。空页仍返回一行以区分没有可读来源和全部已就绪。
    sentinel = select(literal(1)).subquery()
    statement = (
        select(
            page,
            case((present, task)).label("task"),
            case((present, true()), else_=select(source.c.document_id).exists())
            .label("has_eligible"),
        )
        .select_from(sentinel.outerjoin(page, true()))
        .order_by(page.c.document_id)
    )
    current_task = _index_task(source, workspace, revision, credential, cooldown)
    recheck = select(current_task).select_from(source).where(
        source.c.document_id == bindparam("qa_index_document")
    )
    return statement, recheck, select(credential)


def schedule_readable(
    db: Session,
    context: PermissionContext,
    space: int,
    model_revision: str,
    documents: set[int] | None,
    *,
    deadline: float | None = None,
) -> IndexBatch:
    readable, parameters = _read_scope(context, space, model_revision, documents)
    workspace = context.selected_workspace()
    dialect = db.get_bind().dialect
    if dialect.name == "postgresql" or (
        dialect.name == "sqlite" and (dialect.server_version_info or ()) >= (3, 35)
    ):
        statement, recheck, credential_revision = _readable_index_page(readable, documents is not None)
        parameters["qa_index_cooldown"] = ticks(utc_now()) - 300_000
        cap_statement(db, deadline)
        rows = db.execute(statement, parameters).all()
        if rows[0].document_id is None:
            return IndexBatch({}, 0, 0, {}, False, bool(rows[0].has_eligible))
        return _enqueue_index_page(
            db, workspace, model_revision, rows, True, recheck,
            credential_revision, parameters, _READABLE_INDEX_LIMIT, deadline=deadline,
        )

    # 旧版 SQLite 不支持 NOT MATERIALIZED，继续使用提前返回的资格探测。
    current, probe = _readable_index_probe(readable, documents is not None)
    return _schedule_missing(
        db, workspace, model_revision, current, probe, parameters, _READABLE_INDEX_LIMIT,
        deadline=deadline,
    )


def _index_credential_revision(workspace: int | SQLCoreOperations[int]) -> ColumnElement:
    # 只用设置审计序号隔离凭据失败冷却。换钥不影响已经完成的向量索引。
    return (
        select(func.coalesce(func.max(AuditLog.id), 0))
        .where(
            AuditLog.workspace_id == workspace,
            AuditLog.action == "model.update",
            AuditLog.diff["after"]["kind"].as_string().in_(("embedding", "chat")),
            AuditLog.diff["after"]["credential_changed"].as_boolean().is_(True),
        )
        .scalar_subquery()
    )


def _index_task(
    source,
    workspace: int | SQLCoreOperations[int],
    model_revision: str | SQLCoreOperations[str],
    credential_revision: ColumnElement,
    cooldown: int | SQLCoreOperations[int],
) -> ColumnElement:
    running = Task.state.in_(("QUEUED", "RUNNING"))
    task_revision = Task.payload["model_revision"].as_string()
    task_credential = Task.payload["credential_revision"].as_string()
    same_credential = task_credential == cast(credential_revision, String)
    same_generation = (
        (Task.payload["document_version"].as_string() == source.c.document_version)
        & (Task.payload["fact_revision"].as_string() == cast(source.c.fact_revision, String))
        & (task_revision == model_revision)
    )
    # 相邻资料模块的旧任务可以接手当前资料，但无完整代次的失败不能挡住新索引。
    running_task = and_(running, or_(task_revision.is_(None), same_generation))
    failed_task = and_(
        same_generation,
        same_credential,
        Task.state.in_(("FAILED", "DEAD_LETTER")),
        Task.available_at > cooldown,
    )
    return (
        select(Task.id)
        .where(
            Task.workspace_id == workspace,
            Task.kind == "index_recognition",
            Task.payload["document_id"].as_integer() == source.c.document_id,
            func.coalesce(Task.payload["recognition_id"].as_integer(), 0)
            == source.c.recognition_id,
            or_(running_task, failed_task),
        )
        .correlate(source)
        .order_by(case((running, 0), else_=1), Task.id.desc())
        .limit(1)
        .scalar_subquery()
    )


def _schedule_missing(
    db: Session,
    workspace: int,
    model_revision: str,
    current: Select,
    probe: Select,
    parameters: dict[str, object],
    limit: int,
    *,
    deadline: float | None = None,
) -> IndexBatch:
    cap_statement(db, deadline)
    has_eligible, has_missing = db.execute(probe, parameters).one()
    if not has_missing:
        return IndexBatch(
            sources={}, existing=0, enqueued=0, tasks={}, more=False, has_eligible=bool(has_eligible)
        )
    source = current.subquery()
    credential = _index_credential_revision(workspace)
    task = _index_task(source, workspace, model_revision, credential, ticks(utc_now()) - 300_000)
    missing = _missing_index_page(source, model_revision).add_columns(task.label("task")).limit(limit + 1)
    cap_statement(db, deadline)
    candidates = db.execute(missing, parameters).all()
    recheck = select(task).select_from(source).where(
        source.c.document_id == bindparam("qa_index_document")
    )
    return _enqueue_index_page(
        db, workspace, model_revision, candidates, bool(has_eligible), recheck,
        select(credential), parameters, limit, deadline=deadline,
    )


def _enqueue_index_page(
    db: Session,
    workspace: int,
    model_revision: str,
    candidates: Sequence[Row],
    has_eligible: bool,
    recheck: Select,
    credential_revision: Select,
    parameters: dict[str, object],
    limit: int,
    *,
    deadline: float | None = None,
) -> IndexBatch:
    sources, tasks = {}, {}
    existing = enqueued = 0
    for row in candidates[:limit]:
        document_id, recognition_id, version, facts, active = row[:5]
        sources[document_id] = Stamp(recognition_id, version, facts)
        if active is None:
            lock = select(Document.id).where(Document.id == document_id)
            cap_statement(db, deadline)
            if db.scalar(lock.with_for_update(skip_locked=True)) is None:
                continue
            cap_statement(db, deadline)
            active = db.scalar(
                recheck,
                parameters | {"qa_index_document": document_id},
            )
            if active is None:
                cap_statement(db, deadline)
                credential = str(db.scalar(credential_revision, parameters))
                cap_statement(db, deadline)
                active = enqueue(
                    db,
                    workspace,
                    "index_recognition",
                    {
                        "document_id": document_id,
                        "recognition_id": recognition_id,
                        "document_version": version,
                        "fact_revision": str(facts),
                        "model_revision": model_revision,
                        "credential_revision": credential,
                    },
                )
                enqueued += 1
                tasks[document_id] = active
                continue
        existing += 1
        tasks[document_id] = active
    return IndexBatch(sources, existing, enqueued, tasks, len(candidates) > limit, has_eligible)


def index_batch_status(
    db: Session,
    revision: str,
    batch: IndexBatch,
) -> tuple[bool, bool]:
    ready = (
        select(IndexedDocument.document_id).where(
            IndexedDocument.model_revision == revision,
            tuple_(
                IndexedDocument.document_id,
                IndexedDocument.recognition_id,
                IndexedDocument.document_version,
                IndexedDocument.fact_revision,
            ).in_([(document, *stamp) for document, stamp in batch.sources.items()]),
        )
    ).cte()
    completed = select(func.count()).select_from(ready).scalar_subquery()
    failed: ColumnElement[bool] = literal(False)
    if batch.tasks:
        missing_tasks = [
            and_(Task.id == task, literal(document).not_in(select(ready.c.document_id)))
            for document, task in batch.tasks.items()
        ]
        failed = select(Task.id).where(
            Task.state.in_(("DEAD_LETTER", "FAILED")), or_(*missing_tasks)
        ).exists()
    ready_count, failed_task = db.execute(select(completed, failed)).one()
    return ready_count == len(batch.sources), bool(failed_task)


def expire_ineligible_indexes(db: Session, workspace: int) -> None:
    obsolete = (
        select(Document.id)
        .join(Space, Space.id == Document.space_id)
        .join(IndexedDocument, IndexedDocument.document_id == Document.id)
        .where(Space.workspace_id == workspace, ~formal_document_condition())
        .order_by(Document.id)
        .limit(24)
        .with_for_update(of=Document, skip_locked=True)
    )
    keys = db.scalars(obsolete).all()
    if keys:
        db.execute(delete(Embedding).where(Embedding.document_id.in_(keys)))
        db.execute(delete(IndexedDocument).where(IndexedDocument.document_id.in_(keys)))


def _shared_inline_spans(previous: Source, current: Source) -> Source:
    if previous.inline_spans == current.inline_spans:
        return current
    if previous.inline_spans is None or current.inline_spans is None:
        return current._replace(inline_spans=None)
    verified = set(previous.inline_spans)
    return current._replace(inline_spans=tuple(span for span in current.inline_spans if span in verified))


def index_rows(
    entries: Iterable[tuple[Material, list[float]]],
    model_revision: str,
) -> list[dict[str, Any]]:
    # 分词、摘要及向量序列化无需持有数据库连接。
    items: dict[str, tuple[Material, list[float]]] = {}
    for item, vector in entries:
        key = item.digest(model_revision)
        if (previous := items.get(key)) is not None and previous[0].sources != item.sources:
            # 同一原文、页及框可能来自完整行或截断片段。仅共同确认的位置可以引用。
            sources = tuple(
                _shared_inline_spans(before, after)
                for before, after in zip(previous[0].sources, item.sources, strict=True)
            )
            item = Material(item.document_id, item.filename, sources)
        items[key] = item, vector
    return [
        {
            "document_id": item.document_id,
            "digest": key,
            "dimensions": len(vector),
            "vector": dumps(vector, separators=(",", ":")),
            "terms": " ".join(sorted(search_terms(f"{item.filename} {item.text}"))),
            "sources": [list(source.index_fields()) for source in item.sources],
        }
        for key, (item, vector) in items.items()
    ]


def replace_index(
    db: Session,
    document_id: int,
    stamp: Stamp,
    model_revision: str,
    rows: list[dict[str, Any]],
) -> None:
    db.execute(delete(Embedding).where(Embedding.document_id == document_id))
    store_vectors(db, rows)
    db.merge(
        IndexedDocument(
            document_id=document_id,
            recognition_id=stamp.recognition_id,
            document_version=stamp.document_version,
            fact_revision=stamp.fact_revision,
            model_revision=model_revision,
        )
    )


def _read_scope(
    context: PermissionContext, space: int, model_revision: str, documents: set[int] | None,
) -> tuple[Select[tuple[int]], dict[str, object]]:
    readable, parameters = formal_reader_query(context, space)
    parameters.update(qa_scope_workspace=context.selected_workspace(), qa_index_revision=model_revision)
    if documents is not None:
        parameters["qa_document_filter"] = tuple(documents)
    return readable, parameters


@cache
def _readable_sources(
    readable: Select[tuple[int]],
    restricted: bool,
) -> Select:
    if restricted:
        readable = readable.where(Document.id.in_(bindparam("qa_document_filter", expanding=True)))
    return _CURRENT_SOURCE_ROWS.where(
        Space.workspace_id == bindparam("qa_scope_workspace"), Document.id.in_(readable)
    )


class RetrievalTimeout(Exception):
    pass


_SET_STATEMENT_TIMEOUT = func.set_config("statement_timeout", bindparam("timeout_ms"), True)
_SET_ITERATIVE_HNSW = func.set_config("hnsw.iterative_scan", "strict_order", True)
_POSTGRES_LIMITS = {
    (True, False): select(_SET_STATEMENT_TIMEOUT),
    (False, True): select(_SET_ITERATIVE_HNSW),
    (True, True): select(_SET_STATEMENT_TIMEOUT, _SET_ITERATIVE_HNSW),
}


def cap_statement(db: Session, deadline: float | None, *, hnsw: bool = False) -> None:
    if deadline is None and not hnsw:
        return
    if deadline is not None and perf_counter() >= deadline:
        raise RetrievalTimeout
    postgres = db.get_bind().dialect.name == "postgresql"
    connection = db.connection()
    parameters = {}
    if deadline is not None:
        remaining = deadline - perf_counter()
        if remaining <= 0:
            raise RetrievalTimeout
        parameters["timeout_ms"] = str(ceil(remaining * 1000))
    if postgres:
        connection.execute(_POSTGRES_LIMITS[deadline is not None, hnsw], parameters)
        if deadline is not None and perf_counter() >= deadline:
            raise RetrievalTimeout


@lru_cache(maxsize=48)
def _postgres_candidate_query(
    base: Select,
    allowed_ids,
    vector_namespace: str,
    trgm_namespace: str,
    *,
    dense_search: bool,
    lexical_search: bool,
    use_hnsw: bool,
) -> Select:
    columns = (Embedding.document_id, Embedding.digest)
    branches: list[Select] = []
    if dense_search:
        if use_hnsw:
            expression = cast(Embedding.vector, Vector(vector_namespace, EMBEDDING_DIMENSIONS))
            # HNSW 排序直接读取部分表达式索引，按授权和代次先过滤，再计入 LIMIT。
            dense = select(*columns).where(
                Embedding.document_id == any_(cast(allowed_ids, ARRAY(Integer))),
                Embedding.terms.is_not(None),
                Embedding.dimensions == literal_column("512"),
            )
        else:
            expression = Embedding.vector
            dense = base.where(Embedding.dimensions == bindparam("qa_vector_dimensions"))
        vector = cast(bindparam("qa_query_vector"), Vector(vector_namespace))
        distance = expression.op(
            f"OPERATOR({quoted_schema(vector_namespace)}.<=>)", return_type=None
        )(vector)
        branches.append(
            dense.with_only_columns(
                *columns,
                literal(True).label("dense"),
                distance.label("metric"),
                literal(None, type_=Embedding.terms.type).label("doc_terms"),
            )
            .order_by(distance)
            .limit(POOL_LIMIT)
        )

    if lexical_search:
        # PG 生成列在索引写入时分词，匹配和排名共用原位置与词元。
        lexemes = literal_column("kb_qa_embedding.terms_fts", TSVECTOR())
        expression = func.to_tsquery(literal_column("'simple'"), bindparam("qa_tsquery"))
        phrase = bindparam("qa_phrase")
        similarity = getattr(func, trgm_namespace).similarity(Embedding.terms, phrase)
        metric = cast(similarity, Float).label("metric")
        branches.append(
            base.with_only_columns(
                *columns,
                literal(False).label("dense"),
                metric,
                Embedding.terms.label("doc_terms"),
            )
            .where(
                or_(
                    lexemes.bool_op("@@")(expression),
                    Embedding.terms.bool_op(f"OPERATOR({quoted_schema(trgm_namespace)}.%)")(phrase),
                )
            )
            .order_by(
                func.ts_rank_cd(lexemes, expression).desc(),
                desc("metric"),
                Embedding.document_id,
                Embedding.digest,
            )
            .limit(POOL_LIMIT)
        )

    candidates = (union_all(*branches) if len(branches) > 1 else branches[0]).subquery()
    # 两路各自限制候选数。只在同一条授权查询中读取这些候选的引文数据。
    return base.join(
        candidates,
        and_(Embedding.document_id == candidates.c.document_id, Embedding.digest == candidates.c.digest),
    ).add_columns(candidates.c.dense, candidates.c.metric, candidates.c.doc_terms)


def postgres_candidates(
    db: Session,
    base: Select,
    allowed_ids,
    terms: set[str],
    query: Sequence[float] | None,
    deadline: float | None,
    *,
    parameters: dict[str, object],
) -> tuple[dict[tuple[int, str], float], dict[tuple[int, str], Row]]:
    if query is None and not terms:
        return {}, {}
    vector_namespace, trgm_namespace = search_schemas(db.connection())
    use_hnsw = query is not None and len(query) == EMBEDDING_DIMENSIONS
    statement = _postgres_candidate_query(
        base, allowed_ids, vector_namespace, trgm_namespace,
        dense_search=query is not None, lexical_search=bool(terms), use_hnsw=use_hnsw,
    )
    parameters = parameters.copy()
    if query is not None:
        parameters.update(qa_query_vector=dumps(query, separators=(",", ":")), qa_vector_dimensions=len(query))
    if terms:
        words = sorted(terms)
        parameters.update(qa_tsquery=" | ".join(words), qa_phrase=" ".join(words))
    cap_statement(db, deadline, hnsw=use_hnsw)
    scores: dict[tuple[int, str], float] = {}
    excerpts: dict[tuple[int, str], Row] = {}
    for row in db.execute(statement, parameters):
        if row.dense:
            weight = 1 - float(row.metric)
            if weight < MIN_SIMILARITY:
                continue
        else:
            weight = max(lexical_weight(terms, row.doc_terms), row.metric if row.metric >= 0.4 else 0.0)
        if weight:
            key = row.document_id, row.digest
            scores[key] = scores.get(key, 0.0) + weight
            excerpts[key] = row
    return scores, excerpts


def lexical_weight(query: set[str], lexemes: str) -> float:
    common = query.intersection(lexemes.split())
    numbers = {term for term in common if any(char.isdigit() for char in term)}
    if numbers:
        return 1.2
    if len(common) >= min(2, len(query)) and common:
        return 0.5 + len(common) / len(query)
    return 0.0


@cache
def _rank_queries(
    readable: Select[tuple[int]], restricted: bool, postgres: bool
):
    if postgres:
        # 只在发送时展开布尔门闩，让 PG 的通用计划也能消去无效分支。
        unrestricted = bindparam("qa_rank_unrestricted", type_=Boolean, literal_execute=True)
        readable = readable.where(or_(
            unrestricted, Document.id.in_(bindparam("qa_document_filter", expanding=True)),
        ))
    current = _readable_sources(readable, restricted).subquery()
    source_query = select(current).join(
        IndexedDocument, matches_index(current.c, bindparam("qa_index_revision"))
    )
    source = source_query.cte("qa_current_sources") if postgres else source_query.subquery()
    base = (
        select(
            Embedding.document_id,
            Embedding.digest,
            Embedding.sources,
            Document.filename,
            source.c.recognition_id,
            source.c.document_version,
            source.c.fact_revision,
        )
        .select_from(Embedding)
        .join(source, source.c.document_id == Embedding.document_id)
        .join(Document, Document.id == Embedding.document_id)
        .where(Embedding.terms.is_not(None))
    )
    if postgres:
        return base, select(func.array_agg(source.c.document_id)).scalar_subquery()
    return base.add_columns(Embedding.terms, Embedding.dimensions, Embedding.vector), None


def _decode_source(row: list[Any]) -> Source:
    page, box, text, evidence, *metadata = row
    spans = None
    if len(metadata) == 1 and isinstance(raw := metadata[0], list) and all(
        isinstance(pair, list) and len(pair) == 2
        and all(type(index) is int for index in pair)
        and 0 <= pair[0] < pair[1] <= len(text)
        and (pair[0] == 0 or text[pair[0] - 1] == "\n")
        and (pair[1] == len(text) or text[pair[1]] == "\n")
        and "\n" not in text[pair[0]:pair[1]]
        for pair in raw
    ):
        spans = tuple((start, end) for start, end in raw)
    return Source(page, tuple(box), text, evidence, spans)


def rank(
    db: Session,
    context: PermissionContext,
    space: int,
    model_revision: str,
    question: str,
    query: Sequence[float] | None,
    *,
    documents: set[int] | None = None,
    deadline: float | None = None,
) -> list[Match]:
    postgres = db.get_bind().dialect.name == "postgresql"
    sqlite_documents = None if postgres else documents
    readable, parameters = _read_scope(context, space, model_revision, sqlite_documents)
    base, allowed_ids = _rank_queries(readable, sqlite_documents is not None, postgres)
    terms = search_terms(question)
    if allowed_ids is not None:
        parameters.update(
            qa_rank_unrestricted=documents is None,
            qa_document_filter=tuple(documents) if documents is not None else (),
        )
        scores, excerpts = postgres_candidates(
            db, base, allowed_ids, terms, query, deadline, parameters=parameters,
        )
    else:
        cap_statement(db, deadline)
        sqlite_rows = db.execute(base, parameters)
        scores = {}
        excerpts = {}
        for row in sqlite_rows:
            if deadline is not None and perf_counter() >= deadline:
                raise RetrievalTimeout
            score = lexical_weight(terms, row.terms)
            if query is not None and row.dimensions == len(query):
                similarity = fsum(
                    left * right for left, right in zip(query, loads(row.vector), strict=True)
                )
                if similarity >= MIN_SIMILARITY:
                    score += similarity
            if score:
                key = row.document_id, row.digest
                scores[key] = score
                excerpts[key] = row
    matches = []
    for key in sorted(scores, key=lambda item: (-scores[item], item))[:RESULT_LIMIT]:
        row = excerpts[key]
        sources = tuple(_decode_source(source) for source in row.sources)
        matches.append(Match(
            Material(row.document_id, row.filename, sources),
            Stamp(row.recognition_id, row.document_version, row.fact_revision),
        ))
    return matches
