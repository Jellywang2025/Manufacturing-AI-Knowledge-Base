"""PostgreSQL 词法索引的发布基线往返和授权问答回归。"""

import json
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import SecretStr
from fastapi import FastAPI

from app.core.config import DatabaseSettings
from app.infra.db import make_engine
from app.modules.knowledge import qa_index
from app.modules.knowledge.qa_models import Embedding
from tests.knowledge_qa_support import qa_database, recognized, upload_original
from tests.test_04b_qa_security_contract import sync_answer
from tests.test_knowledge_audit_migration import (
    TIME,
    assert_current_head,
    migrate,
    revisions,
    seed_document,
)
from tests.test_knowledge_library_contract import (
    document_url,
    library_users,
    provision_library,
    user_access,
)
from tests.test_system_contract import OpenClient, assert_status

RELEASED_HEAD = "0021_worker_queue"


@pytest.mark.slow
def test_postgres_lexemes_survive_rebuild_and_follow_current_terms() -> None:
    with qa_database() as database:
        engine = make_engine(DatabaseSettings(database_url=SecretStr(database)))
        try:
            with engine.begin() as db:
                migrate(db, RELEASED_HEAD)
                seed_document(db)
                legacy = ("seed", "[1,2]")
                db.exec_driver_sql(
                    "INSERT INTO kb_qa_embedding (document_id, digest, dimensions, vector) "
                    "VALUES (1, %s, 2, %s::vector)",
                    legacy,
                )
                migrate(db, "head")
                assert_current_head(db)
                assert db.exec_driver_sql(
                    "SELECT digest, vector::text, terms, terms_fts FROM kb_qa_embedding"
                ).one() == (*legacy, None, None)
                db.exec_driver_sql("UPDATE kb_qa_embedding SET terms = '工单 alpha alpha beta'")
                actual = db.exec_driver_sql("""
                    SELECT terms_fts::text, to_tsvector('simple', terms)::text,
                           ts_rank_cd(terms_fts, to_tsquery('simple', 'alpha <-> beta'))
                    FROM kb_qa_embedding
                """).one()
                assert actual[0] == actual[1] and actual[2] > 0
                db.exec_driver_sql("UPDATE kb_qa_embedding SET terms = ''")
                assert db.exec_driver_sql("SELECT terms_fts::text FROM kb_qa_embedding").scalar_one() == ""
                migrate(db, RELEASED_HEAD, downgrade=True)
                assert revisions(db) == {RELEASED_HEAD}
                assert db.exec_driver_sql("SELECT digest, vector::text FROM kb_qa_embedding").one() == legacy
                migrate(db, "head")
                assert_current_head(db)
                revocation = sa.Table("sys_web_session_revocation", sa.MetaData(), autoload_with=db)
                db.execute(revocation.insert().values(identifier="synthetic", expires_at=TIME))
            with pytest.raises(RuntimeError, match="不能降级丢失状态"), engine.begin() as db:
                migrate(db, RELEASED_HEAD, downgrade=True)
            with engine.begin() as db:
                assert_current_head(db)
                assert db.scalar(sa.select(revocation.c.identifier)) == "synthetic"
        finally:
            engine.dispose()


@pytest.mark.slow
def test_postgres_lexical_answer_excludes_replaced_and_denied_sources(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with qa_database() as database:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("LLM_MOCK_MODE", "true")
        with open_client() as client:
            token, workspace = provision_library(client, isolated_env)
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            original = upload_original(
                client, users.admin, users.space_id, "校准记录.md",
                "EP-7123 校准偏差为 0.77 毫米。".encode(), version="v1", scope_type="COMPANY",
            )
            restricted = upload_original(
                client, users.admin, users.space_id, "EP-7123 校准偏差.md",
                "EP-7123 校准偏差为 9.99 毫米。".encode(), scope_type="USER",
                user_grants=[user_access(users.child)],
            )
            recognized(client, users.child.auth, restricted)
            recognized(client, users.parent.auth, original)
            version = client.post(
                document_url(original, "versions"), headers=users.admin,
                data={"metadata": json.dumps({"version": "v2", "status": "ACTIVE"})},
                files={"file": ("校准记录.md", "EP-7123 校准偏差为 0.25 毫米。".encode())},
            )
            assert_status(version, 201)
            current = version.json()["id"]
            recognized(client, users.parent.auth, current)
            result = sync_answer(client, users.space_id, users.parent.auth, "EP-7123 的校准偏差是多少？")
            assert {row["document_id"] for row in result["citations"]} == {current}
            assert "0.25" in result["answer"]
            assert "0.77" not in result["answer"] and "9.99" not in result["answer"]
            unrelated = sync_answer(client, users.space_id, users.parent.auth, "海上卫星频谱是多少赫兹？")
            assert unrelated["citations"] == []


@pytest.mark.slow
def test_postgres_lexical_ties_keep_distinct_authorized_evidence(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with qa_database() as database:
        monkeypatch.setenv("DATABASE_URL", database)
        monkeypatch.setenv("LLM_MOCK_MODE", "true")
        with open_client() as client:
            token, workspace = provision_library(client, isolated_env)
            users = library_users((client, token, workspace), frozenset({"parent", "child"}))
            first = "ZX-5162 校准偏差为 0.25 毫米。校验完成。"
            second = "校验完成！ZX-5162 校准偏差为 0.25 毫米。"
            hidden = upload_original(
                client, users.admin, users.space_id, "ZX-5162 校准偏差.md",
                "ZX-5162 校准偏差是多少？ZX-5162 校准偏差为 1.77 毫米。".encode(),
                scope_type="USER", user_grants=[user_access(users.child)],
            )
            recognized(client, users.child.auth, hidden)
            documents = []
            for excerpt in (first, second, first):
                document = upload_original(
                    client, users.admin, users.space_id, "校准记录.md",
                    "\f".join([excerpt] * 12).encode(), scope_type="COMPANY",
                )
                recognized(client, users.parent.auth, document)
                documents.append(document)

            observed = {}
            retrieve = qa_index.postgres_candidates

            def record(*args: Any, **kwargs: Any):
                scores, excerpts = retrieve(*args, **kwargs)
                assert args[4] is None
                observed.update({key: (score, excerpts[key].sources) for key, score in scores.items()})
                return scores, excerpts

            monkeypatch.setattr(qa_index, "postgres_candidates", record)
            result = sync_answer(client, users.space_id, users.parent.auth, "ZX-5162 的校准偏差是多少？")
            assert "0.25" in result["answer"] and "1.77" not in result["answer"]
            assert result["citations"] and {
                item["document_id"] for item in result["citations"]
            } <= set(documents)

            assert isinstance(client.app, FastAPI)
            with client.app.state.session_factory() as db:
                eligible = db.execute(
                    sa.select(Embedding.document_id, Embedding.digest, Embedding.terms, Embedding.sources)
                    .where(Embedding.document_id.in_(documents))
                    .order_by(Embedding.document_id, Embedding.digest)
                ).all()
            assert len(eligible) == 36 and len({row.terms for row in eligible}) == 1
            expected = {
                (row.document_id, row.digest): (1.2, row.sources) for row in eligible[:32]
            }
            assert observed == expected
            assert {key[0] for key in observed} == set(documents)
