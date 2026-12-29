"""办公平台的受限岗位贯穿经营分析、审批和短期异步任务。"""

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app.core.policy import get_permission_context
from app.decision_ports import fresh_actor
from app.modules.analytics.playbook_access import verify_scope
from app.modules.im.models import ImConfig, ImEmployee
from app.modules.system.models import DataScope
from app.web_authority import WebAuthority
from tests import test_06b_im_security_contract as im
from tests.im_security_06b.platforms import Platform, Settings
from tests.test_system_contract import (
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


def bound_session(app: im.App):
    site = im.workspace(app, "limited-web")
    admin = app.auth(site)
    dept = create_department(app.client, admin, "销售部")
    read, write = "otc:commitment:read", "otc:commitment:write"
    selected = create_role(app.client, admin, role_payload("DEPT_ONLY", permissions=[read]))["id"]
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
    return initial, target, actor["username"]


def test_restricted_oauth_authority_survives_rechecks_and_stops_after_unlink(app: im.App) -> None:
    initial, target, username = bound_session(app)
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
    initial, target, _ = bound_session(app)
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
