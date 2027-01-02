"""AC-02 STOP 草稿。真实 SQLite 争用与业务终态冲突应产生不同回执。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from shutil import copyfile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.engine import Connection, ExceptionContext
from sqlalchemy.orm import Session, sessionmaker

from app.core.audit_actions import audit_request
from app.modules.harness.models import HistoryEntry
from app.modules.system.models import AuditLog
from tests.test_spec07_exploration_protected import (
    DRAFTS,
    Site,
    assert_pending,
    draft_intent,
    get,
    sandbox,
)
from tests.test_spec07_write_audit import (
    DENIED,
    DRAFT_CREATED,
    assert_audit,
    audit_checkpoint,
    business_state,
    observer,
)
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
)

__all__ = ["observer"]

pytestmark = pytest.mark.slow
READ_PROBE = "SELECT revision FROM test_draft_concurrency"
WRITE_PROBE = "UPDATE test_draft_concurrency SET revision = revision + 1"


@pytest.fixture
def audit_site(
    open_client: OpenClient, isolated_env: dict[str, str], empty_sqlite_schema: Path,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Site]:
    database = tmp_path / "test.db"
    copyfile(empty_sqlite_schema, database)
    with closing(sqlite3.connect(database, autocommit=True)) as setup:
        assert setup.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        setup.execute("CREATE TABLE test_draft_concurrency (revision INTEGER NOT NULL)")
        setup.execute("INSERT INTO test_draft_concurrency VALUES (0)")
    monkeypatch.setenv("SQLITE_INLINE_WORKER", "false")
    with open_client() as client:
        client.base_url = "https://testserver"
        yield sandbox(client, admin_token(client, isolated_env), "hx-e1300-stop")


@contextmanager
def contend(
    site: Site, database: Path, stale_snapshot: bool,
) -> Iterator[list[JsonObject]]:
    engine = site.app.state.database_engine
    assert Path(engine.url.database).samefile(database)
    timeline: list[JsonObject] = []
    # 连接由夹具创建，只在当前请求的数据库线程中按顺序使用。
    with closing(sqlite3.connect(
        database, autocommit=True, timeout=0, check_same_thread=False,
    )) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)

        def before_write(
            _connection: Connection, cursor: sqlite3.Cursor, statement: str, *_args: object,
        ) -> None:
            words = statement.strip().lower().split(maxsplit=3)
            if timeline or not words or words[0] not in {"update", "insert", "delete"}:
                return
            trace = audit_request.get()
            app = cursor.connection
            assert trace is not None and app.in_transaction
            app.execute("PRAGMA busy_timeout = 0").close()
            timeline.append({
                "step": "app_write", "request_id": trace.request_id,
                "statement": " ".join(words[:2]), "app_in_transaction": app.in_transaction,
            })
            if stale_snapshot:
                old = app.execute(READ_PROBE).fetchone()
                assert old == (0,)
                timeline.append({"step": "app_snapshot", "revision": old[0]})
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(WRITE_PROBE)
            timeline.append({"step": "independent_write", "in_transaction": writer.in_transaction})
            if stale_snapshot:
                writer.execute("COMMIT")
                committed = writer.execute(READ_PROBE).fetchone()
                app_view = app.execute(READ_PROBE).fetchone()
                assert committed == (1,) and app_view == (0,)
                timeline.append({
                    "step": "independent_commit", "committed_revision": committed[0],
                    "app_stale_revision": app_view[0],
                })

        def driver_error(context: ExceptionContext) -> None:
            error = context.original_exception
            if not timeline or not isinstance(error, sqlite3.Error):
                return
            timeline.append({
                "step": "sqlite_error", "code": error.sqlite_errorcode,
                "name": error.sqlite_errorname, "independent_writer_active": writer.in_transaction,
            })
            if writer.in_transaction:
                writer.execute("ROLLBACK")
            # 仍在草稿请求的异常路径。真实写探针通过后回滚，不改变哨兵的已提交值。
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(WRITE_PROBE)
            writer.execute("ROLLBACK")
            timeline.append({"step": "audit_writable", "in_transaction": writer.in_transaction})

        def record_rollback(_connection: Connection) -> None:
            if timeline:
                timeline.append({"step": "app_rollback"})

        def record_audit(
            _connection: Connection, _cursor: sqlite3.Cursor, statement: str, *_args: object,
        ) -> None:
            if timeline and statement.lstrip().lower().startswith("insert into sys_audit_log "):
                timeline.append({"step": "app_audit_insert"})

        hooks = (
            ("before_cursor_execute", before_write), ("handle_error", driver_error),
            ("rollback", record_rollback), ("after_cursor_execute", record_audit),
        )
        for name, listener in hooks:
            event.listen(engine, name, listener)
        try:
            yield timeline
        finally:
            for name, listener in hooks:
                event.remove(engine, name, listener)
            if writer.in_transaction:
                writer.execute("ROLLBACK")


def terminal_history(
    site: Site, auth: dict[str, str], observer: sessionmaker[Session], receipt: JsonObject,
) -> dict[str, str]:
    proposal = f"{API}/harness/proposals/{receipt['proposal_id']}"
    decided = site.client.post(f"{proposal}/decisions", headers=auth, json={
        "version": receipt["version"], "fact_version": receipt["fact_version"],
        "action": "reject", "reason": "合成演练，维持原单",
    })
    assert decided.status_code == 200
    with observer() as db:
        history = db.scalars(select(HistoryEntry.id).where(
            HistoryEntry.proposal_id == receipt["proposal_id"], HistoryEntry.status == "rejected",
        )).one()
    return {"proposal": proposal, "history": f"{proposal}/history/{history}"}


def public_history(site: Site, auth: dict[str, str], paths: dict[str, str]) -> JsonObject:
    return {name: get(site, auth, path) for name, path in paths.items()}


def audit_evidence(site: Site, observer: sessionmaker[Session], since: int) -> JsonObject:
    with observer() as db:
        rows = db.scalars(select(AuditLog).where(
            AuditLog.id > since, AuditLog.action.startswith("exploration."),
        ).order_by(AuditLog.id)).all()
    visible = site.client.get(AUDIT_LOGS, headers=site.admin, params={"limit": 200})
    assert visible.status_code == 200
    page = visible.json()
    assert len(page) == int(visible.headers["X-Total-Count"])
    return {
        "database": [{
            "id": row.id, "action": row.action, "workspace_id": row.workspace_id,
            "user_id": row.user_id, "request_id": row.request_id, "resource_id": row.resource_id,
            "has_diff": row.diff is not None,
            "has_token": row.mcp_token_id is not None or row.fde_mcp_token_id is not None,
        } for row in rows],
        "public": [{
            "id": row["id"], "action": row["action"], "request_id": row["request_id"],
        } for row in page if row["id"] > since and row["action"].startswith("exploration.")],
    }


def response_evidence(response: PublicResponse) -> JsonObject:
    return {
        "method": response.request.method, "path": response.request.url.path,
        "code": response.status_code, "request_id": response.headers.get("X-Request-ID"),
        "body": response.json() if response.headers["content-type"].startswith("application/json")
        else response.text,
    }


def save_evidence(tmp_path: Path, evidence: JsonObject) -> None:
    text = json.dumps(evidence, ensure_ascii=False, indent=2, default=str)
    (tmp_path / "evidence.json").write_text(text + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("stale_snapshot", "expected_code"),
    [(False, sqlite3.SQLITE_BUSY), (True, sqlite3.SQLITE_BUSY_SNAPSHOT)],
    ids=["busy", "busy-snapshot"],
)
def test_draft_storage_contention_rolls_back_without_business_denial(
    audit_site: Site, observer: sessionmaker[Session], tmp_path: Path,
    stale_snapshot: bool, expected_code: int,
) -> None:
    site = audit_site
    chair = site.sign_in("老板")
    existing = site.client.post(DRAFTS, headers=chair, json=draft_intent(
        site, chair, action="mark_high_risk",
    ))
    assert existing.status_code == 201
    paths = terminal_history(site, chair, observer, existing.json())
    prior = public_history(site, chair, paths)
    assert prior["proposal"]["status"] == prior["history"]["status"] == "rejected"
    intent = draft_intent(site, chair)
    before = business_state(observer)
    since = audit_checkpoint(observer)

    with (
        contend(site, tmp_path / "test.db", stale_snapshot) as timeline,
        closing(TestClient(
            site.app, base_url=str(site.client.base_url), raise_server_exceptions=False,
        )) as client,
    ):
        response = client.post(DRAFTS, headers=chair, json=intent)

    after = business_state(observer)
    history_after = public_history(site, chair, paths)
    audits = audit_evidence(site, observer, since)
    changed = [name for name in before if before[name] != after[name]]
    save_evidence(tmp_path, {
        "sqlite_version": sqlite3.sqlite_version, "journal_mode": "wal",
        "request": intent, "response": response_evidence(response), "transactions": timeline,
        "audit": audits, "changed_business_tables": changed,
        "business_counts_before": {name: len(rows) for name, rows in before.items()},
        "business_counts_after": {name: len(rows) for name, rows in after.items()},
        "existing_proposal_and_history_before": prior,
        "existing_proposal_and_history_after": history_after,
    })

    codes = [entry["code"] for entry in timeline if entry["step"] == "sqlite_error"]
    assert codes == [expected_code], "请求必须得到真实且精确的 SQLite 错误码"
    steps = [entry["step"] for entry in timeline]
    assert steps.index("sqlite_error") < steps.index("audit_writable") < steps.index("app_rollback")
    assert not changed
    assert history_after == prior
    assert all(marker not in response.text.lower() for marker in (
        "sqlite", "test_draft_concurrency", "sys_workspace", intent["idempotency_key"].lower(),
    ))
    assert response.status_code in (500, 503) and audits == {"database": [], "public": []}, (
        f"存储争用应走 5xx 且不产生业务审计，实际 HTTP {response.status_code}，审计 {audits}"
    )


def test_draft_success_and_real_terminal_conflict_have_distinct_audits(
    audit_site: Site, observer: sessionmaker[Session], tmp_path: Path,
) -> None:
    site = audit_site
    chair = site.sign_in("老板")
    intent = draft_intent(site, chair)
    since = audit_checkpoint(observer)
    created = site.client.post(DRAFTS, headers=chair, json=intent)
    assert created.status_code == 201
    receipt = created.json()
    assert_pending(site, chair, receipt, intent)
    creation_audit = audit_evidence(site, observer, since)
    assert_audit(site, observer, since, created, (DRAFT_CREATED,), role="老板")

    paths = terminal_history(site, chair, observer, receipt)
    prior = public_history(site, chair, paths)
    assert prior["proposal"]["status"] == prior["history"]["status"] == "rejected"
    assert prior["proposal"]["version"] == receipt["version"] + 1
    before = business_state(observer)
    since = audit_checkpoint(observer)

    conflict = site.client.post(DRAFTS, headers=chair, json=intent)
    changed = [name for name, rows in business_state(observer).items() if rows != before[name]]
    history_after = public_history(site, chair, paths)
    save_evidence(tmp_path, {
        "request": intent, "created": response_evidence(created), "creation_audit": creation_audit,
        "conflict": response_evidence(conflict), "audit": audit_evidence(site, observer, since),
        "changed_business_tables": changed, "proposal_and_history_before": prior,
        "proposal_and_history_after": history_after,
    })

    assert conflict.status_code == 409
    assert history_after == prior
    assert not changed
    assert_audit(site, observer, since, conflict, (DENIED,), role="老板")
