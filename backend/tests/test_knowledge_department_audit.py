"""企业资料库的部门授权配置日志回归。"""

from datetime import UTC, datetime

import pytest
import test_knowledge_library_contract as contract
from test_knowledge_library_contract import (
    LibraryUsers,
    assert_unavailable,
    dept_access,
    document_url,
    upload,
    user_access,
)
from test_system_contract import JsonObject, ObjectId, assert_status, create_department

users = contract.library_permission_case


def permission_logs(users: LibraryUsers, document_id: ObjectId) -> list[JsonObject]:
    response = users.client.get(document_url(document_id, "permission-logs"), headers=users.admin)
    assert_status(response, 200)
    return response.json()


@pytest.mark.case_account_logins()
@pytest.mark.parametrize(
    "before,after,previous,current",
    [
        (None, True, "UNGRANTED", "DEPT_AND_CHILD"),
        (True, None, "DEPT_AND_CHILD", "UNGRANTED"),
        (False, True, "DEPT_ONLY", "DEPT_AND_CHILD"),
        (True, False, "DEPT_AND_CHILD", "DEPT_ONLY"),
    ],
    ids=["新增部门", "移除部门", "开启含下级", "关闭含下级"],
)
def test_ac09_records_department_grant_without_space_members(
    users: LibraryUsers, before: bool | None, after: bool | None, previous: str, current: str
) -> None:
    department = create_department(users.client, users.admin, "尚未排班组", users.department_id)
    unchanged = dept_access(users, include_children=False)
    old = [unchanged]
    new = [unchanged]
    if before is not None:
        old.append({"dept_id": department["id"], "include_children": before})
    if after is not None:
        new.append({"dept_id": department["id"], "include_children": after})
    document_id = upload(users, "DEPT", department_grants=old)
    acl_url = document_url(document_id, "acl")
    assert permission_logs(users, document_id) == []

    started = datetime.now(UTC)
    form = {"scope_type": "DEPT", "department_grants": new}
    assert_status(users.client.put(acl_url, headers=users.admin, json=form), 204)
    saved = users.client.get(acl_url, headers=users.admin)
    assert_status(saved, 200)
    assert saved.json()["department_grants"] == new

    entries = permission_logs(users, document_id)
    assert len(entries) == 1
    [entry] = entries
    assert entry["field"] == "department"
    assert entry["subject_dept_id"] == department["id"]
    assert entry["subject_name"] == "尚未排班组"
    assert entry["actor_id"] == users.admin_id
    assert entry["actor_name"]
    assert (entry["old_access"], entry["new_access"]) == (previous, current)
    assert started <= datetime.fromisoformat(entry["created_at"]) <= datetime.now(UTC)

    # 授权排列调整或过期表单都不能生成额外的配置日志。
    assert_status(
        users.client.put(
            acl_url, headers=users.admin, json={**form, "department_grants": list(reversed(new))}
        ),
        204,
    )
    assert_status(
        users.client.put(
            acl_url,
            headers=users.admin,
            json={**form, "department_grants": old, "revision": "0" * 64},
        ),
        409,
    )
    assert permission_logs(users, document_id) == [entry]


@pytest.mark.case_account_logins("parent", "child", "no_operation")
def test_ac09_batch_department_changes_and_legacy_entries_follow_current_rights(
    users: LibraryUsers,
) -> None:
    department = create_department(users.client, users.admin, "仓储筹备组")
    another = create_department(users.client, users.admin, "质检筹备组")
    personal_grants = [user_access(users.parent), user_access(users.no_operation, "DENY")]
    document_id = upload(
        users,
        "COMBINED",
        user_grants=personal_grants,
        department_grants=[dept_access(users, include_children=True)],
    )
    log_url = document_url(document_id, "permission-logs")
    assert_status(users.client.get(log_url, headers=users.child.auth), 200)
    assert_status(
        users.client.put(
            document_url(document_id, "acl"),
            headers=users.admin,
            json={
                "scope_type": "COMBINED",
                "user_grants": personal_grants,
                "department_grants": [
                    {"dept_id": department["id"], "include_children": False},
                    {"dept_id": another["id"], "include_children": True},
                ],
                "allow_download": False,
            },
        ),
        204,
    )
    reader_logs = users.client.get(log_url, headers=users.parent.auth)
    assert_status(reader_logs, 200)
    entries = reader_logs.json()
    assert len(entries) == 5
    assert {
        row["subject_dept_id"]: (row["subject_name"], row["old_access"], row["new_access"])
        for row in entries
        if row["field"] == "department"
    } == {
        users.department_id: ("生产部", "DEPT_AND_CHILD", "UNGRANTED"),
        department["id"]: ("仓储筹备组", "UNGRANTED", "DEPT_ONLY"),
        another["id"]: ("质检筹备组", "UNGRANTED", "DEPT_AND_CHILD"),
    }
    assert {
        (row["field"], row["subject_user_id"], row["old_access"], row["new_access"])
        for row in entries
        if row["field"] != "department"
    } == {
        ("access", users.child.id, "READ", "DENY"),
        ("download", None, "ALLOW", "BLOCK"),
    }
    assert_unavailable(users, users.child, document_id)
