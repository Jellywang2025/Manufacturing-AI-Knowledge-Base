"""真实 PostgreSQL 问答的受限排序查询回归。"""

from json import dumps

import pytest
import test_04b_qa_security_contract as security
from fastapi import FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import event, update
from test_knowledge_library_contract import (
    Library,
    create_space,
    document_url,
    library_users,
    user_access,
)
from test_system_contract import create_workspace

from app.core.policy import get_permission_context
from app.modules.knowledge.models import Document, Space
from app.modules.knowledge.qa_index import rank
from app.modules.knowledge.qa_models import Embedding, IndexedDocument
from app.modules.knowledge.review_models import RecognitionJob

library_04b = security.library_04b
model_04b = security.model_04b


@pytest.mark.slow
@pytest.mark.parametrize("library_04b", ["postgresql"], indirect=True)
def test_postgres_followup_reuses_hybrid_ranking_compilation(library_04b: Library) -> None:
    users = library_users(library_04b, frozenset({"parent"}))
    client, space, reader = users.client, users.space_id, users.parent
    document = security.upload_handover(users, security.ALLOWED)
    assert isinstance(client.app, FastAPI)
    engine = client.app.state.database_engine
    assert engine.dialect.name == "postgresql"
    observations: list[str] = []

    def observe(_conn, _cursor, statement, _parameters, context, _many) -> None:
        if "qa_current_sources" in statement and "<=>" in statement and "to_tsquery" in statement:
            observations.append(context.cache_hit.name)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        parent = security.sync_answer(client, space, reader.auth, "请核对设备交接单。")
        security.assert_citation(users, space, parent, document, security.ALLOWED)
        for question in ("刚才提到的编号再确认一下。", "请核对完整设备交接编号。"):
            reply = security.stream_answer(client.post(
                security.questions(space, True),
                headers=reader.auth,
                json={"question": question, "parent_question_id": parent["id"]},
            ))
            security.assert_citation(users, space, reply, document, security.ALLOWED)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert observations == ["CACHE_MISS", "CACHE_HIT", "CACHE_HIT"]


@pytest.mark.slow
@pytest.mark.parametrize("library_04b", ["postgresql"], indirect=True)
def test_postgres_rank_applies_each_scope_before_selecting_candidates(library_04b: Library) -> None:
    users = library_users(library_04b, frozenset({"parent", "child"}))
    client, space = users.client, int(users.space_id)
    other_space = int(create_space(client, users.admin, "另一业务空间", [users.parent]))
    empty_space = int(create_space(client, users.admin, "暂无资料空间", [users.parent]))
    foreign_workspace = int(create_workspace(client, library_04b[1], "qa-rank-other", "另一工厂")["id"])
    assert isinstance(client.app, FastAPI)
    factory = client.app.state.session_factory
    revision = "rankscope-fixture"
    vector = [1.0, *([0.0] * 511)]
    with factory.begin() as db:
        def add_document(location: int, name: str, scope: str = "COMPANY") -> int:
            media_type = "text/markdown" if name.endswith(".md") else "application/pdf"
            document = Document(
                space_id=location, filename=name, object_key=name, media_type=media_type,
                uploaded_by=int(users.admin_id), version="v1", status="ACTIVE", scope_type=scope,
                allow_download=True,
            )
            db.add(document)
            db.flush()
            db.add(RecognitionJob(document_id=document.id, status="READY"))
            db.add(IndexedDocument(
                document_id=document.id, recognition_id=0, document_version="v1",
                fact_revision=0, model_revision=revision,
            ))
            return document.id

        denied = add_document(space, "私有签收单.pdf", "USER")
        first = add_document(space, "交接签收单.pdf")
        second = add_document(space, "设备登记.md")
        stale = add_document(space, "过期索引.md")
        elsewhere = add_document(other_space, "外空间签收单.pdf")
        foreign = Space(workspace_id=foreign_workspace, name="异租户资料")
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
        foreign_document = add_document(foreign_id, "异租户签收单.pdf")
        db.flush()
        db.execute(update(IndexedDocument).where(IndexedDocument.document_id == stale)
                   .values(model_revision="old"))
        # 私有材料有足够多相同高分条目。若授权放在 LIMIT 后，可读候选会被挤掉。
        for document, label, count in (
            (denied, "私有", 40), (first, "签收", 6), (second, "台账", 6),
            (stale, "旧版", 1), (elsewhere, "外部", 1), (foreign_document, "异租户", 1),
        ):
            db.add_all(Embedding(
                document_id=document, digest=f"{i:03d}", dimensions=512, vector=dumps(vector),
                terms="rankscope2410", sources=[[1, [0.0, 0.0, 0.5, 0.5], f"{label}-{i}", None]],
            ) for i in range(count))

    headers = users.parent.auth
    request = Request({
        "type": "http", "app": client.app, "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
    })
    credential = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=headers["Authorization"].split(" ", 1)[1],
    )

    def retrieve(
        documents: set[int] | None, *, location: int = space,
        search: tuple[list[float] | None, str] = (vector, "rankscope2410"),
    ) -> list[str]:
        query, question = search
        with factory() as db:
            context = get_permission_context(request, db, credential)
            matches = rank(db, context, location, revision, question, query, documents=documents)
        return [match.item.text for match in matches]

    signing = [f"签收-{i}" for i in range(6)]
    registry = [f"台账-{i}" for i in range(6)]
    excluded = {denied, stale, elsewhere, foreign_document}
    for search in ((None, "rankscope2410"), (vector, "rankscope2410"), (vector, "")):
        assert retrieve({second}, search=search) == registry
        assert retrieve(None, search=search) == [*signing, *registry[:4]]
        assert retrieve(set(), search=search) == []
        assert retrieve(excluded, search=search) == []
        assert retrieve({first, second} | excluded, search=search) == [*signing, *registry[:4]]
        assert retrieve({first, elsewhere}, location=other_space, search=search) == ["外部-0"]
        assert retrieve(None, location=empty_space, search=search) == []
        assert retrieve({first, foreign_document}, location=foreign_id, search=search) == []

    response = client.put(document_url(second, "acl"), headers=users.admin, json={
        "scope_type": "USER", "user_grants": [user_access(users.child)],
    })
    security.assert_status(response, 204)
    assert retrieve({first, second}) == signing
    assert retrieve({second}) == []
    assert retrieve(None) == signing
