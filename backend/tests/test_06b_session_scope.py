"""办公平台的受限岗位贯穿经营分析、审批和短期异步任务。"""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.policy import get_permission_context
from app.decision_ports import fresh_actor
from app.infra.worker_queue import Task
from app.modules.analytics.models import OverviewPreference
from app.modules.analytics.playbook_access import verify_scope
from app.modules.harness.models import Outbox
from app.modules.im.models import ImConfig, ImEmployee
from app.modules.im.organization import revoke_binding
from app.modules.knowledge.models import Document, Space, SpaceMember
from app.modules.knowledge.review_models import CalibrationLog, RecognitionJob, ReviewFact
from app.modules.system.models import DataScope, User, Workspace
from app.web_authority import WebAuthority
from tests import test_06b_im_security_contract as im
from tests.im_security_06b.platforms import Platform, Settings
from tests.test_system_contract import (
    API,
    assert_status,
    create_department,
    create_employee,
    create_role,
    employee_payload,
    headers,
    login,
    role_payload,
)

app = im.app


def bound_session(app: im.App, *, grants: tuple[str, ...] = ()):
    site = im.workspace(app, "limited-web")
    admin = app.auth(site)
    dept = create_department(app.client, admin, "销售部")
    read, write = "otc:commitment:read", "otc:commitment:write"
    selected = create_role(app.client, admin, role_payload("DEPT_ONLY", permissions=[read, *grants]))["id"]
    local = create_role(app.client, admin, role_payload("ALL", permissions=[write]))["id"]
    actor = create_employee(app.client, admin, {
        **employee_payload("scope-check", dept["id"], selected), "role_ids": [selected, local],
    })
    provider = Platform(Settings.example("feishu"))
    im.configure(app, site, provider)
    target = im.sync(app, site, provider)[provider.active.external_id]["id"]
    assert_status(im.activate(app, site, target, actor["id"], [selected], "DEPT_ONLY"), 200, 201, 204)
    state = im.start_oauth(app, "feishu", site)
    response = im.oauth_callback(app, "feishu", state, provider.code(provider.active))
    assert_status(response, 200)
    request = Request({
        "type": "http", "app": app.app, "query_string": b"",
        "headers": [(b"x-workspace-id", str(site).encode())],
    })
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=response.json()["access_token"])
    with app.sessions() as db:
        initial = get_permission_context(request, db, credentials)
        assert initial.im_binding is not None and initial.im_binding[0] == target
        assert initial.web_session_id
    return initial, target, actor["username"], headers(credentials.credentials, site)


def test_restricted_oauth_authority_survives_rechecks_and_stops_after_unlink(app: im.App) -> None:
    initial, target, username, _ = bound_session(app)
    site = initial.selected_workspace()
    admin = app.auth(site)
    read = "otc:commitment:read"
    with app.sessions() as db:
        approval = fresh_actor(db, initial, read, enterprise_only=True)
        analysis = verify_scope(db, approval)
        captured = WebAuthority.capture(analysis)
        cipher = app.app.state.credential_cipher
        queued = cipher.encrypt(captured.model_dump_json())
        resumed = WebAuthority.model_validate_json(cipher.decrypt(queued))
        for step in (initial, approval, analysis, resumed.recheck(db)):
            assert bool(step.web_session_id)
            assert step.web_session_id == initial.web_session_id
            assert step.im_binding == initial.im_binding
            assert step.role_ids == initial.role_ids
            assert step.permissions == {read}
            assert step.data_scope == DataScope.DEPT_ONLY
            assert step.allowed_dept_ids == {initial.dept_id}
    assert_status(app.client.post(f"{im.IM}/employees/{target}/disable", headers=admin), 200, 204)
    with app.sessions() as db:
        with pytest.raises(HTTPException) as stopped:
            resumed.recheck(db)
        assert stopped.value.status_code == 401
        with pytest.raises(HTTPException) as disconnected:
            verify_scope(db, analysis)
        assert disconnected.value.status_code == 401
    local = login(app.client, username, im.EMPLOYEE_PASSWORD)
    assert im.profile(app, headers(local["access_token"], site))["data_scope"] == "ALL"


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("change", ["employee", "config"])
def test_report_recheck_fences_unlink_until_transaction_end(app: im.App, change: str) -> None:
    im.postgres_only(app)
    initial, target, _, _ = bound_session(app)
    member = select(ImEmployee.id).where(ImEmployee.id == target)
    config = select(ImConfig.id).where(ImConfig.workspace_id == initial.selected_workspace())
    write_lock = (member if change == "employee" else config).with_for_update()
    with app.sessions.begin() as holder:
        verify_scope(holder, initial, lock=False)
        with app.sessions.begin() as writer:
            assert writer.scalar(write_lock.with_for_update(nowait=True)) is not None
        verify_scope(holder, initial)
        with pytest.raises(OperationalError) as blocked, app.sessions.begin() as writer:
            writer.execute(text("SET LOCAL lock_timeout = '300ms'"))
            writer.scalar(write_lock)
        assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"
    with app.sessions.begin() as writer:
        assert writer.scalar(write_lock.with_for_update(nowait=True)) is not None


@pytest.mark.slow
@pytest.mark.system_postgres
@pytest.mark.parametrize("operation", ["recognition", "review", "preference", "scan"])
@pytest.mark.parametrize("unlink_first", [True, False])
def test_formal_writes_serialize_with_im_unlink(app: im.App, operation: str, unlink_first: bool) -> None:
    im.postgres_only(app)
    grants = ("knowledge:read", "knowledge:manage", "analytics:overview:read", "harness:decide")
    actor, target, _, auth = bound_session(app, grants=grants)
    site = actor.selected_workspace()
    with app.sessions.begin() as db:
        space = Space(workspace_id=site, name="华兴资料")
        db.add(space)
        db.flush()
        db.add(SpaceMember(space_id=space.id, user_id=actor.user_id))
        document = Document(
            space_id=space.id, filename="验收.pdf", object_key="acceptance",
            media_type="application/pdf", uploaded_by=actor.user_id,
            status="ACTIVE", scope_type="COMPANY", allow_download=False,
        )
        db.add(document)
        db.flush()
        space_id, document_id = space.id, document.id
        fact = ReviewFact(
            document_id=document_id, field="contract_number",
            data={"field": "contract_number", "label": "合同编号", "reason": "待核对"},
        )
        db.add(fact)
        db.flush()
        item_id = fact.id

    def submit():
        if operation == "scan":
            return app.client.post(f"{API}/harness/scan", headers=auth)
        if operation == "review":
            return app.client.post(
                f"{API}/knowledge/documents/{document_id}/review-decisions", headers=auth,
                json={"items": [{"item_id": item_id, "action": "KEEP_PENDING"}]},
            )
        if operation == "recognition":
            return app.client.post(f"{API}/knowledge/documents/{document_id}/recognition", headers=auth, json={})
        return app.client.put(
            f"{API}/analysis/overview/preference", headers=auth, json={"priority": "receivables_first"},
        )

    if unlink_first:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with app.sessions.begin() as holder:
                if operation in {"recognition", "review"}:
                    holder.get_one(Space, space_id, with_for_update=True)
                elif operation == "scan":
                    holder.get_one(User, actor.user_id, with_for_update=True)
                else:
                    holder.get_one(Workspace, site, with_for_update=True)
                blocker = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
                pending = pool.submit(submit)
                im.wait_for_contenders(app, blocker, 1)
                revoke_binding(holder.get_one(ImEmployee, target, with_for_update=True))
            assert_status(pending.result(timeout=10), 401)
        with app.sessions() as db:
            assert db.get(RecognitionJob, document_id) is None
            assert db.get(OverviewPreference, (site, actor.user_id)) is None
            assert not db.get_one(ReviewFact, item_id).manual
            assert db.scalar(select(CalibrationLog.id).where(CalibrationLog.document_id == document_id)) is None
            assert db.scalar(select(Outbox.id).where(
                Outbox.workspace_id == site, Outbox.event_type == "source.manual",
            )) is None
        return

    observed = []
    record = {
        "scan": Task, "preference": OverviewPreference, "recognition": RecognitionJob, "review": CalibrationLog,
    }[operation]

    def observe_flush(db: Session, _flush_context: object, _instances: object) -> None:
        if not any(isinstance(row, record) for row in db.new):
            return
        try:
            with app.sessions.begin() as writer:
                writer.get_one(ImEmployee, target, with_for_update={"nowait": True})
        except OperationalError as blocked:
            observed.append(getattr(blocked.orig, "sqlstate", None))
        else:
            observed.append("unlocked")

    event.listen(app.sessions, "before_flush", observe_flush)
    try:
        assert_status(submit(), 202 if operation in {"recognition", "scan"} else 204)
    finally:
        event.remove(app.sessions, "before_flush", observe_flush)
    assert observed == ["55P03"]
    assert_status(app.client.post(f"{im.IM}/employees/{target}/disable", headers=app.auth(site)), 200, 204)
    assert_status(submit(), 401)
