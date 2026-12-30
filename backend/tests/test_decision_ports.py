"""三种处置入口必须遵守同一动作约束。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.core.policy import background_web_context, current_web_operation_condition
from app.decision_ports import DecisionCommand, fresh_actor
from app.modules.analytics.playbook_access import verify_scope
from app.modules.system.models import DataScope, WebSessionRevocation
from app.web_authority import WebAuthority
from tests.test_system_contract import (
    OpenClient,
    admin_token,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    role_payload,
)


@pytest.mark.parametrize("fields", [
    {"action": "approve"},
    {"action": "reject", "reason": "回款已登记"},
    {"action": "exception", "expires_on": "2027-03-17", "propose_rule": True},
    {"action": "transfer", "target_user_id": 9},
    {"action": "snooze", "remind_at": "2027-03-01T08:00:00+08:00"},
])
def test_decision_actions(fields):
    command = DecisionCommand.model_validate({"version": 1, "fact_version": "r1", **fields})
    assert command.model_dump(mode="json", exclude_unset=True) == {
        "version": 1, "fact_version": "r1", **fields,
    }


@pytest.mark.parametrize("fields", [
    {"action": "approve", "user_id": 8},
    {"action": "approve", "target_user_id": 8},
    {"action": "approve", "propose_rule": True},
    {"action": "reject", "reason": "   "},
    {"action": "exception"},
    {"action": "exception", "expires_on": "2027-03-17", "propose_rule": "true"},
    {"action": "transfer"},
    {"action": "snooze", "remind_at": "2027-03-01T08:00:00"},
    {"action": "approve", "fact_version": " "},
])
def test_invalid_decision_parameters(fields):
    with pytest.raises(ValidationError):
        DecisionCommand.model_validate({"version": 1, "fact_version": "r1", **fields})


def test_locked_recheck_preserves_selected_roles(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        admin = admin_token(client, isolated_env)
        workspace_id = create_workspace(client, admin, "split", "双轨工厂")["id"]
        auth = headers(admin, workspace_id)
        dept = create_department(client, auth, "销售部")
        read, edit = "otc:commitment:read", "otc:commitment:write"
        local = create_role(client, auth, role_payload("ALL", permissions=[edit]))["id"]
        selected = create_role(client, auth, role_payload("DEPT_ONLY", permissions=[read]))["id"]
        employee = employee_payload("limited-sales", dept["id"], selected)
        actor = create_employee(client, auth, {**employee, "role_ids": [local, selected]})
        with cast(FastAPI, client.app).state.session_factory() as db:
            full = background_web_context(db, workspace_id, actor["id"])
            limited = background_web_context(
                db, workspace_id, actor["id"], role_limit=(selected,),
            )
            assert not background_web_context(db, workspace_id, actor["id"], role_limit=()).role_ids
            checked = fresh_actor(db, limited, read, enterprise_only=True)
            assert checked.role_ids == (selected,)
            assert checked.data_scope == DataScope.DEPT_ONLY
            assert checked.allowed_dept_ids == {dept["id"]}
            assert checked.permissions == {read}
            # 经营分析重读同一授权时，不得混入仅供本地登录使用的岗位。
            for locked in (False, True):
                analysis = verify_scope(db, replace(checked, web_session_id="limited"), lock=locked)
                assert analysis.permissions == {read}
                assert analysis.role_ids == (selected,)
                assert analysis.data_scope == DataScope.DEPT_ONLY
                assert analysis.web_session_id == "limited"
            assert not db.scalar(select(current_web_operation_condition(
                limited, read, all_company=True,
            )))
            with pytest.raises(HTTPException) as denied:
                fresh_actor(db, limited, edit)
            assert denied.value.status_code == 403
            assert fresh_actor(db, full, edit).data_scope == DataScope.ALL
            session = replace(limited, web_session_id="short-review")
            snapshot = WebAuthority.capture(session)
            restored = WebAuthority.model_validate_json(snapshot.model_dump_json())
            assert restored.recheck(db).permissions == {read}
            assert fresh_actor(db, session, read).web_session_id == session.web_session_id
            db.add(WebSessionRevocation(identifier="short-review", expires_at=datetime.now(UTC) + timedelta(hours=1)))
            db.flush()
            with pytest.raises(HTTPException) as revoked:
                restored.recheck(db)
            assert revoked.value.status_code == 401
