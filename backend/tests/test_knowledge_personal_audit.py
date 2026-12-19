"""AC-09 个人授权配置和实际权限分别留痕。"""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from queue import Queue
from threading import Event
from time import monotonic

import pytest
import test_knowledge_library_contract as contract
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from test_knowledge_department_audit import permission_logs
from test_knowledge_library_contract import (
    Library,
    LibraryUsers,
    assert_filename_only,
    assert_readable,
    assert_unavailable,
    dept_access,
    document_url,
    library_users,
    upload,
    user_access,
)
from test_system_contract import API, EMPLOYEE_PASSWORD, assert_status, headers, login

from app.modules.knowledge import service
from app.modules.knowledge.models import Document
from app.modules.knowledge.schemas import AccessInput
from app.modules.system import service as system_service
from tests.raw_warehouse_support import backend_pid

library = contract.library
users = contract.library_permission_case


@pytest.mark.case_account_logins("parent", "child")
def test_ac09_personal_changes_are_audited_while_department_keeps_read_access(
    users: LibraryUsers,
) -> None:
    departments = [dept_access(users, include_children=True)]
    document_id = upload(users, "COMBINED", department_grants=departments)
    acl_url = document_url(document_id, "acl")
    log_url = document_url(document_id, "permission-logs")
    form = {"scope_type": "COMBINED", "department_grants": departments}
    assert_readable(users, users.child, document_id)
    start = datetime.now(UTC)

    direct = {**form, "user_grants": [user_access(users.child)]}
    assert_status(users.client.put(acl_url, headers=users.admin, json=direct), 204)
    saved = users.client.get(acl_url, headers=users.admin)
    assert_status(saved, 200)
    assert saved.json()["user_grants"] == direct["user_grants"]
    reader_logs = users.client.get(log_url, headers=users.child.auth)
    assert_status(reader_logs, 200)
    [entry] = reader_logs.json()
    assert (entry["field"], entry["subject_user_id"]) == ("personal", users.child.id)
    assert entry["subject_name"] == "acl_child"
    assert entry["actor_id"] == users.admin_id
    assert entry["actor_name"]
    assert start <= datetime.fromisoformat(entry["created_at"]) <= datetime.now(UTC)
    assert (entry["old_personal_access"], entry["new_personal_access"]) == ("UNSET", "READ")
    assert (entry["old_access"], entry["new_access"]) == (None, None)

    assert_status(
        users.client.put(acl_url, headers=users.admin, json={**direct, "department_grants": []}),
        204,
    )
    assert_readable(users, users.child, document_id)
    assert_status(users.client.put(acl_url, headers=users.admin, json=direct), 204)
    assert_status(users.client.put(acl_url, headers=users.admin, json=form), 204)
    assert_readable(users, users.child, document_id)
    restored = permission_logs(users, document_id)[0]
    assert (restored["field"], restored["subject_user_id"]) == ("personal", users.child.id)
    assert (restored["old_personal_access"], restored["new_personal_access"]) == ("READ", "UNSET")
    assert (restored["old_access"], restored["new_access"]) == (None, None)

    assert_status(
        users.client.put(acl_url, headers=users.admin, json={**form, "department_grants": []}), 204
    )
    assert_unavailable(users, users.child, document_id)
    latest = permission_logs(users, document_id)
    assert entry in latest and restored in latest
    effective = next(row for row in latest if row["subject_user_id"] == users.child.id)
    assert (effective["old_access"], effective["new_access"]) == ("READ", "DENY")
    assert (effective["old_personal_access"], effective["new_personal_access"]) == (None, None)


@pytest.mark.case_account_logins("parent", "outside_space")
def test_ac09_batch_personal_changes_include_same_company_users_outside_space(
    users: LibraryUsers,
) -> None:
    document_id = upload(users, "USER", user_grants=[user_access(users.parent)])
    acl_url = document_url(document_id, "acl")
    old = users.client.get(acl_url, headers=users.admin).json()
    form = {
        "scope_type": "USER",
        "user_grants": [user_access(users.parent, "DISCOVER"), user_access(users.outside_space)],
    }
    assert_status(users.client.put(acl_url, headers=users.admin, json=form), 204)
    saved = users.client.get(acl_url, headers=users.admin).json()
    assert saved["user_grants"] == form["user_grants"]
    by_subject = {row["subject_user_id"]: row for row in permission_logs(users, document_id)}
    assert set(by_subject) == {users.parent.id, users.outside_space.id}
    for member, field, explicit, effective in (
        (users.parent, "access", ("READ", "DISCOVER"), ("READ", "DISCOVER")),
        (users.outside_space, "personal", ("UNSET", "READ"), (None, None)),
    ):
        row = by_subject[member.id]
        assert row["field"] == field
        assert (row["old_personal_access"], row["new_personal_access"]) == explicit
        assert (row["old_access"], row["new_access"]) == effective
    assert len(permission_logs(users, document_id)) == 2
    assert_filename_only(users, users.parent, document_id)
    assert_unavailable(users, users.outside_space, document_id)

    assert_status(users.client.put(acl_url, headers=users.admin, json=old), 409)
    reordered = {**saved, "user_grants": list(reversed(saved["user_grants"]))}
    assert_status(users.client.put(acl_url, headers=users.admin, json=reordered), 204)
    assert len(permission_logs(users, document_id)) == 2
    form["user_grants"] = [
        user_access(users.parent, "DISCOVER"),
        user_access(users.outside_space, "DENY"),
    ]
    assert_status(users.client.put(acl_url, headers=users.admin, json=form), 204)
    form["user_grants"].pop()
    assert_status(users.client.put(acl_url, headers=users.admin, json=form), 204)
    outsider = [row for row in permission_logs(users, document_id) if row["field"] == "personal"]
    assert [(row["old_personal_access"], row["new_personal_access"]) for row in outsider] == [
        ("DENY", "UNSET"),
        ("READ", "DENY"),
        ("UNSET", "READ"),
    ]
    assert all(row["subject_user_id"] == users.outside_space.id for row in outsider)


@pytest.mark.case_account_logins("parent")
def test_ac09_failed_commit_rolls_back_personal_configuration_and_history(
    users: LibraryUsers,
) -> None:
    document_id = upload(users, "USER", user_grants=[user_access(users.parent)])
    acl_url = document_url(document_id, "acl")
    old = users.client.get(acl_url, headers=users.admin).json()

    def fail_commit(db: Session) -> None:
        db.flush()
        raise RuntimeError("test audit transaction")

    event.listen(Session, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="test audit transaction"):
            users.client.put(
                acl_url,
                headers=users.admin,
                json={**old, "user_grants": [user_access(users.parent, "DENY")]},
            )
    finally:
        event.remove(Session, "before_commit", fail_commit)
    assert users.client.get(acl_url, headers=users.admin).json() == old
    assert permission_logs(users, document_id) == []


@pytest.mark.case_account_logins("no_operation")
def test_ac09_without_read_operation_only_personal_configuration_changes(
    users: LibraryUsers,
) -> None:
    document_id = upload(users, "USER", user_grants=[user_access(users.no_operation)])
    assert_unavailable(users, users.no_operation, document_id)

    response = users.client.put(
        document_url(document_id, "acl"),
        headers=users.admin,
        json={"scope_type": "USER", "user_grants": [user_access(users.no_operation, "DISCOVER")]},
    )
    assert_status(response, 204)
    assert_unavailable(users, users.no_operation, document_id)
    [entry] = permission_logs(users, document_id)
    assert (entry["field"], entry["subject_user_id"]) == ("personal", users.no_operation.id)
    assert (entry["old_personal_access"], entry["new_personal_access"]) == ("READ", "DISCOVER")
    assert (entry["old_access"], entry["new_access"]) == (None, None)


def wait_for_role_to_block_on_acl(engine: Engine, role_pid: int, acl_pid: int) -> str:
    waiting = text("""
        SELECT wait_event FROM pg_stat_activity
        WHERE datname = current_database() AND pid = :role_pid
          AND wait_event_type = 'Lock' AND :acl_pid = ANY(pg_blocking_pids(pid))
    """)
    deadline = monotonic() + 10
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while monotonic() < deadline:
            wait_event = observer.scalar(waiting, {"role_pid": role_pid, "acl_pid": acl_pid})
            if isinstance(wait_event, str):
                return wait_event
    pytest.fail(f"角色事务 {role_pid} 未等待资料 ACL 事务 {acl_pid} 的 PostgreSQL 锁")


@pytest.mark.slow
def test_ac09_concurrent_role_change_is_not_attributed_to_file_save(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not os.environ.get("MAKB_ACL_TEST_POSTGRES_URL"):
        pytest.skip("需 PostgreSQL 上两个可并发写入的事务")
    users = library_users(library)
    document_id = upload(users, "USER", user_grants=[user_access(users.parent)])
    assert_readable(users, users.parent, document_id)
    people = users.client.get(f"{API}/system/users", headers=users.admin)
    assert_status(people, 200)
    role_id = next(row["role_ids"][0] for row in people.json() if row["id"] == users.parent.id)
    roles = users.client.get(f"{API}/system/roles", headers=users.admin)
    assert_status(roles, 200)
    role = next(row for row in roles.json() if row["id"] == role_id)
    role_form = {name: role[name] for name in ("code", "name", "data_scope")}
    role_form["permissions"] = ["knowledge:upload", "knowledge:download"]
    save = service.save_grants
    invalidate = system_service.invalidate_users
    acl_backends: Queue[int] = Queue()
    role_backends: Queue[int] = Queue()
    release_acl = Event()

    def pause_between_snapshots(db: Session, document: Document, form: AccessInput) -> None:
        acl_backends.put_nowait(backend_pid(db))
        assert release_acl.wait(30), "未在前后权限快照之间放行 ACL 保存"
        save(db, document, form)

    def capture_revocation_session(db: Session, user_ids: set[int]) -> None:
        assert int(users.parent.id) in user_ids
        role_backends.put_nowait(backend_pid(db))
        invalidate(db, user_ids)

    monkeypatch.setattr(service, "save_grants", pause_between_snapshots)
    monkeypatch.setattr(system_service, "invalidate_users", capture_revocation_session)
    acl_url = document_url(document_id, "acl")
    old = users.client.get(acl_url, headers=users.admin)
    assert_status(old, 200)

    app = users.client.app
    assert isinstance(app, FastAPI)
    engine: Engine = app.state.session_factory.kw["bind"]
    with ThreadPoolExecutor(max_workers=2) as requests:
        saving = requests.submit(users.client.put, acl_url, headers=users.admin, json=old.json())
        try:
            acl_pid = acl_backends.get(timeout=10)
            changing = requests.submit(
                users.client.put, f"{API}/system/roles/{role_id}", headers=users.admin, json=role_form
            )
            role_pid = role_backends.get(timeout=10)
            assert role_pid != acl_pid
            lock_event = wait_for_role_to_block_on_acl(engine, role_pid, acl_pid)
            assert not saving.done() and not changing.done()
            print(f"PostgreSQL {lock_event}: role_pid={role_pid} blocked_by_acl_pid={acl_pid}")
        finally:
            release_acl.set()
        assert_status(saving.result(timeout=10), 204)
        updated = changing.result(timeout=10)
        assert_status(updated, 200)
        assert set(updated.json()["permissions"]) == set(role_form["permissions"])

    saved = users.client.get(acl_url, headers=users.admin)
    assert_status(saved, 200)
    assert saved.json() == old.json()
    assert permission_logs(users, document_id) == []

    revoked = users.client.get(
        document_url(document_id), headers=users.parent.auth, follow_redirects=False
    )
    assert_status(revoked, 401)
    assert "location" not in revoked.headers
    reopened = headers(
        login(users.client, users.parent.username, EMPLOYEE_PASSWORD)["access_token"],
        users.workspace_id,
    )
    profile = users.client.get(f"{API}/auth/me", headers=reopened)
    assert_status(profile, 200)
    identity = profile.json()
    assert (identity["user_id"], identity["workspace_id"]) == (
        users.parent.id, users.workspace_id,
    )
    assert_unavailable(users, replace(users.parent, _auth=reopened), document_id)
