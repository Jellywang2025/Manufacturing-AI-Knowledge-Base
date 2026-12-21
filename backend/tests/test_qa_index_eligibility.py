"""用真实权限和任务验证一次缺索引选页的数据库往返。"""

import re

import pytest
import test_04b_qa_security_contract as security_contract
from fastapi import FastAPI, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_knowledge_library_contract import Library, library_users

from app.core.policy import get_permission_context
from app.modules.knowledge.qa_index import IndexBatch, schedule_readable
from app.modules.system.service import effective_model

library_04b = security_contract.library_04b
model_04b = security_contract.model_04b


@pytest.mark.parametrize(
    "library_04b",
    ["sqlite", pytest.param("postgresql", marks=pytest.mark.slow, id="postgresql")],
    indirect=True,
)
def test_readable_index_eligibility_selects_one_page(
    library_04b: Library,
) -> None:
    users = library_users(library_04b, frozenset({"parent", "child"}))
    client, reader = users.client, users.parent
    visible = int(security_contract.upload_handover(users, security_contract.ALLOWED))
    excluded = int(security_contract.upload_handover(users, security_contract.RESTRICTED, only_child=True))
    answer = security_contract.sync_answer(client, users.space_id, reader.auth, "请核对设备交接编号。")
    assert answer["citations"]
    assert isinstance(client.app, FastAPI)
    state = client.app.state
    request = Request({
        "type": "http",
        "app": client.app,
        "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in reader.auth.items()],
    })
    credential = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=reader.auth["Authorization"].split(" ", 1)[1]
    )
    with state.session_factory() as db:
        assert isinstance(db, Session)
        context = get_permission_context(request, db, credential)
        workspace, space = int(users.workspace_id), int(users.space_id)
        config, *_ = effective_model(db, workspace, state.credential_cipher, state.model_gateway)
        revision = state.model_gateway.embedding_revision(config)
        statements: list[str] = []

        def record(_conn, _cursor, statement: str, *_args) -> None:
            if statement.lstrip().upper().startswith(("SELECT ", "WITH ")) and re.search(
                r"\b(?:FROM|JOIN)\s+kb_qa_indexed_document\b", statement, re.IGNORECASE,
            ):
                statements.append(statement)

        connection = db.connection()
        event.listen(connection, "before_cursor_execute", record)

        def schedule(model: str, documents: set[int] | None) -> tuple[IndexBatch, int]:
            previous = len(statements)
            batch = schedule_readable(db, context, space, model, documents)
            return batch, len(statements) - previous

        try:
            ready, ready_count = schedule(revision, None)
            hidden, hidden_count = schedule(revision, {excluded})
            # 新的模型索引代次需要新任务。事务未提交，真实 Worker 无法提前消费这条任务。
            new, new_count = schedule("eligibility-next-model", {visible, excluded})
            pending, pending_count = schedule("eligibility-next-model", {visible})
            hidden_again, hidden_again_count = schedule("eligibility-next-model", {excluded})
        finally:
            event.remove(connection, "before_cursor_execute", record)

    assert ready == IndexBatch({}, 0, 0, {}, False, True)
    assert hidden == hidden_again == IndexBatch({}, 0, 0, {}, False, False)
    assert new.has_eligible and pending.has_eligible
    assert not new.more and not pending.more
    assert new.sources == pending.sources and set(new.sources) == {visible}
    assert (new.existing, new.enqueued) == (0, 1)
    assert (pending.existing, pending.enqueued) == (1, 0)
    assert new.tasks == pending.tasks and set(new.tasks) == {visible}
    # 旧 SQLite 会先探测资格，再读取缺索引页。
    dialect = connection.dialect
    uses_legacy_probe = dialect.name == "sqlite" and (dialect.server_version_info or ()) < (3, 35)
    missing_count = 2 if uses_legacy_probe else 1
    assert (ready_count, hidden_count, new_count, pending_count, hidden_again_count) == (
        1, 1, missing_count, missing_count, 1,
    )
