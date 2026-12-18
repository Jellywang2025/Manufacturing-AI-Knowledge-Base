from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_system_contract import (
    API,
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    DEPT_CREATE_PERMISSION,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_no_plaintext,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    mcp_token_payload,
    role_payload,
)

CHECKLISTS = f"{API}/fde/checklists"
ITEMS = f"{CHECKLISTS}/items"
NOTES = f"{CHECKLISTS}/notes"
ATTACHMENTS = f"{CHECKLISTS}/attachments"
ARCHIVE = f"{API}/fde/archive"
STAGE_NAMES = ["借势定靶", "降本取数", "体检与缺口处置", "映射与口径拍板", "验收交付与防烂尾"]
ITEM_FIELDS = {
    "id",
    "workspace_id",
    "stage_code",
    "stage_name",
    "title",
    "guide",
    "tool_path",
    "status",
    "completed_by",
    "completed_at",
    "sort_order",
    "note_count",
    "attachment_count",
}
NOTE = {"content": "生产经办人确认合产分配单由计划员维护。"}
FILENAME = "process-evidence.bin"
CONTENT_TYPE = "application/octet-stream"
EVIDENCE = b"\x00\xffFDE process evidence\r\n\x80"


def factory_auth(client: TestClient, token: str, code: str = "factory-a") -> dict[str, str]:
    workspace = create_workspace(client, token, code, f"验收用工厂 {code[-1].upper()}")
    return headers(token, workspace["id"])


def sign_in_again(
    client: TestClient, environment: dict[str, str], workspace_id: str
) -> dict[str, str]:
    session = login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
    return headers(session["access_token"], workspace_id)


def get_json(client: TestClient, auth: dict[str, str], path: str) -> Any:
    response = client.get(path, headers=auth)
    assert_status(response, 200)
    return response.json()


def item_payload(stage_code: str, *, title: str = "核对本厂合产分配单") -> JsonObject:
    return {
        "stage_code": stage_code,
        "title": title,
        "guide": "向计划员抽取三张合产工单，与各销售订单的实际分配数量核对。",
        "sort_order": 90,
    }


def create_item(client: TestClient, auth: dict[str, str], payload: JsonObject) -> JsonObject:
    response = client.post(ITEMS, headers=auth, json=payload)
    assert_status(response, 200, 201)
    return response.json()


def patch_item(client: TestClient, auth: dict[str, str], item_id: ObjectId, **changes: Any) -> None:
    assert_status(client.patch(f"{ITEMS}/{item_id}", headers=auth, json=changes), 200, 204)


def create_note(
    client: TestClient, auth: dict[str, str], item_id: ObjectId, *, content: str = NOTE["content"]
) -> JsonObject:
    response = client.post(f"{ITEMS}/{item_id}/notes", headers=auth, json={"content": content})
    assert_status(response, 200, 201)
    note = response.json()
    assert note["content"] == content
    return note


def upload_attachment(client: TestClient, auth: dict[str, str], item_id: ObjectId) -> JsonObject:
    response = client.post(
        f"{ITEMS}/{item_id}/attachments",
        headers=auth,
        files={"file": (FILENAME, EVIDENCE, CONTENT_TYPE)},
    )
    assert_status(response, 200, 201)
    return response.json()


def assert_summary(
    summary: JsonObject, *, total: int, completed: int, skipped: int, progress: int
) -> None:
    assert summary["total"] == total
    assert summary["completed"] == completed
    assert summary["skipped"] == skipped
    assert summary["progress"] == progress


def test_ac01_private_workbench_diff_and_audit_visibility(
    open_client: OpenClient,
    isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        auth = factory_auth(client, token)
        other = factory_auth(client, token, "factory-b")
        seeded = get_json(client, auth, CHECKLISTS)["items"][0]
        title, revised, private_note = "封存标题甲", "封存标题乙", "仅保留变更字段的备注内容"
        item = create_item(client, auth, item_payload(seeded["stage_code"], title=title))
        patch_item(client, auth, item["id"], title=revised, sort_order=81, status="COMPLETED")
        patch_item(client, auth, item["id"], title=revised, sort_order=81, status="COMPLETED")
        note = create_note(client, auth, item["id"], content=private_note)
        note_url = f"{NOTES}/{note['id']}"
        assert_status(
            client.patch(note_url, headers=auth, json={"content": private_note + "更新"}), 200, 204
        )
        attachment = upload_attachment(client, auth, item["id"])
        assert_status(client.get(f"{ATTACHMENTS}/{attachment['id']}/download", headers=auth), 200)
        assert_status(client.delete(f"{ITEMS}/{item['id']}", headers=auth), 204)
        emitted = client.get(AUDIT_LOGS, headers=auth)
        assert_status(emitted, 200)
        entries = {row["action"]: row for row in emitted.json() if row["action"].startswith("fde.")}
        expected_changes = {
            "fde.item.create",
            "fde.item.update",
            "fde.item.delete_pending",
            "fde.item.delete",
            "fde.note.create",
            "fde.note.update",
            "fde.note.delete",
            "fde.attachment.upload",
            "fde.attachment.delete",
            "fde.attachment.download",
        }
        assert entries.keys() == expected_changes
        assert sum(row["action"] == "fde.item.update" for row in emitted.json()) == 1
        change = entries["fde.item.update"]["diff"]
        assert change["before"]["status"] == "PENDING" and change["after"]["status"] == "COMPLETED"
        assert (
            change["after"]["changed_fields"] == ["title"] and change["after"]["sort_order"] == 81
        )
        note_diff = entries["fde.note.update"]["diff"]
        assert note_diff["before"]["updated_at"] is None and note_diff["after"]["updated_at"]
        assert entries["fde.attachment.upload"]["diff"]["after"]["size_bytes"] == len(EVIDENCE)
        assert entries["fde.attachment.download"]["diff"] is None
        assert_no_plaintext(
            emitted.text, title, revised, private_note, FILENAME, attachment["storage_key"]
        )

        dept = create_department(client, auth, "企业审计组")["id"]
        role = create_role(client, auth, role_payload("ALL", permissions=["system:audit:read"]))[
            "id"
        ]
        create_employee(client, auth, employee_payload("enterprise-auditor", dept, role))
        actor = login(client, "enterprise-auditor", EMPLOYEE_PASSWORD)
        auditor = headers(actor["access_token"], auth["X-Workspace-Id"])
        event = entries["fde.item.update"]
        for scope in (auditor, other):
            assert (
                client.get(AUDIT_LOGS, headers=scope, params={"action": event["action"]}).json()
                == []
            )
            assert_status(client.get(f"{AUDIT_LOGS}/{event['id']}", headers=scope), 404)
            export = client.get(f"{AUDIT_LOGS}/export", headers=scope)
            assert_status(export, 200)
            assert event["request_id"] not in export.text


def test_ac03_workspace_creation_clones_five_otc_stages(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        auth_a = factory_auth(client, token)
        checklist_a = get_json(client, auth_a, CHECKLISTS)
        auth_b = factory_auth(client, token, "factory-b")
        checklist_b = get_json(client, auth_b, CHECKLISTS)

        for auth, checklist in ((auth_a, checklist_a), (auth_b, checklist_b)):
            items = checklist["items"]
            summary = checklist["summary"]
            stages = summary["stages"]
            assert [stage["stage_name"] for stage in stages] == STAGE_NAMES
            stage_names = {stage["stage_code"]: stage["stage_name"] for stage in stages}
            assert len(stage_names) == len(STAGE_NAMES)
            stage_counts = Counter(item["stage_code"] for item in items)
            assert stage_counts.keys() == stage_names.keys()
            assert len({item["id"] for item in items}) == len(items)
            assert any(item["tool_path"] for item in items)
            for item in items:
                assert ITEM_FIELDS <= item.keys()
                assert str(item["workspace_id"]) == auth["X-Workspace-Id"]
                assert item["stage_code"].strip()
                assert item["stage_name"] == stage_names[item["stage_code"]]
                assert item["title"].strip()
                assert item["guide"].strip()
                assert isinstance(item["sort_order"], int)
                assert item["status"] == "PENDING"
                assert item["completed_by"] is None
                assert item["completed_at"] is None
                assert item["note_count"] == item["attachment_count"] == 0
            assert_summary(summary, total=len(items), completed=0, skipped=0, progress=0)
            for stage in stages:
                assert_summary(
                    stage,
                    total=stage_counts[stage["stage_code"]],
                    completed=0,
                    skipped=0,
                    progress=0,
                )

        assert {item["id"] for item in checklist_a["items"]}.isdisjoint(
            item["id"] for item in checklist_b["items"]
        )
        clone_fields = ("stage_code", "stage_name", "title", "guide", "sort_order")
        assert Counter(
            tuple(item[field] for field in clone_fields) for item in checklist_a["items"]
        ) == (
            Counter(tuple(item[field] for field in clone_fields) for item in checklist_b["items"])
        )


def test_ac03_custom_item_create_edit_read_and_delete(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        auth = factory_auth(client, admin_token(client, isolated_env))
        seeded = get_json(client, auth, CHECKLISTS)["items"]
        payload = item_payload(seeded[0]["stage_code"])
        item = create_item(client, auth, payload)
        item_id = item["id"]
        path = f"{ITEMS}/{item_id}"
        assert item_id not in {record["id"] for record in seeded}
        assert {key: item[key] for key in payload} == payload
        assert str(item["workspace_id"]) == auth["X-Workspace-Id"]
        assert item["status"] == "PENDING"

        changes = {
            "title": "核对代工合产分配记录",
            "guide": "复核计划与财务确认单。",
            "sort_order": 110,
        }
        patch_item(client, auth, item_id, **changes)
        detail = get_json(client, auth, path)
        assert detail["id"] == item_id
        assert {key: detail[key] for key in changes} == changes
        listed = next(
            record
            for record in get_json(client, auth, CHECKLISTS)["items"]
            if record["id"] == item_id
        )
        assert {key: listed[key] for key in changes} == changes

        assert_status(client.delete(path, headers=auth), 200, 204)
        assert_status(client.get(path, headers=auth), 404)
        assert item_id not in {
            record["id"] for record in get_json(client, auth, CHECKLISTS)["items"]
        }


def test_ac03_completion_marks_actor_and_timestamp_and_pending_clears_both(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        auth = factory_auth(client, admin_token(client, isolated_env))
        actor_id = get_json(client, auth, f"{API}/auth/me")["user_id"]
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        path = f"{ITEMS}/{item_id}"

        before = datetime.now(UTC).replace(microsecond=0)
        patch_item(client, auth, item_id, status="COMPLETED")
        completed = get_json(client, auth, path)
        assert completed["status"] == "COMPLETED"
        assert actor_id is not None and completed["completed_by"] == actor_id
        timestamp = completed["completed_at"]
        assert isinstance(timestamp, str) and len(timestamp) > 10
        marked = datetime.fromisoformat(timestamp)
        assert before <= marked.replace(tzinfo=marked.tzinfo or UTC) <= datetime.now(UTC)

        patch_item(client, auth, item_id, status="PENDING")
        pending = get_json(client, auth, path)
        assert pending["status"] == "PENDING"
        assert pending["completed_by"] is None
        assert pending["completed_at"] is None


def test_ac03_progress_excludes_skipped_and_handles_all_skipped_and_empty(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        auth = factory_auth(client, admin_token(client, isolated_env))
        original = get_json(client, auth, CHECKLISTS)["items"]
        stage_code = original[0]["stage_code"]
        completed = create_item(client, auth, item_payload(stage_code))
        pending = create_item(client, auth, item_payload(stage_code, title="核对尾批签收"))
        stage_counts = Counter(item["stage_code"] for item in original)
        stage_counts[stage_code] += 2
        for item in original:
            patch_item(client, auth, item["id"], status="SKIPPED")
        patch_item(client, auth, completed["id"], status="COMPLETED")

        mixed = get_json(client, auth, CHECKLISTS)
        assert {item["id"] for item in mixed["items"] if item["status"] == "SKIPPED"} == {
            item["id"] for item in original
        }
        summary = mixed["summary"]
        total = len(original) + 2
        assert_summary(summary, total=total, completed=1, skipped=len(original), progress=50)
        stage = next(stage for stage in summary["stages"] if stage["stage_code"] == stage_code)
        assert_summary(
            stage,
            total=stage_counts[stage_code],
            completed=1,
            skipped=stage_counts[stage_code] - 2,
            progress=50,
        )

        for item in (completed, pending):
            patch_item(client, auth, item["id"], status="SKIPPED")
        all_skipped = get_json(client, auth, CHECKLISTS)["summary"]
        assert_summary(all_skipped, total=total, completed=0, skipped=total, progress=100)
        assert len(all_skipped["stages"]) == len(STAGE_NAMES)
        for stage in all_skipped["stages"]:
            expected_count = stage_counts[stage["stage_code"]]
            assert_summary(
                stage, total=expected_count, completed=0, skipped=expected_count, progress=100
            )

        for item in [*original, completed, pending]:
            assert_status(client.delete(f"{ITEMS}/{item['id']}", headers=auth), 200, 204)
        empty = get_json(client, auth, CHECKLISTS)
        assert empty["items"] == []
        assert_summary(empty["summary"], total=0, completed=0, skipped=0, progress=0)
        for stage in empty["summary"]["stages"]:
            assert_summary(stage, total=0, completed=0, skipped=0, progress=0)


def test_ac03_notes_are_created_edited_and_deleted_across_restarts(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    second_content = "计划部门保留了本月的签收明细。"
    with open_client() as client:
        auth = factory_auth(client, admin_token(client, isolated_env))
        workspace_id = auth["X-Workspace-Id"]
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        item_path = f"{ITEMS}/{item_id}"
        notes_path = f"{item_path}/notes"
        assert get_json(client, auth, notes_path) == []
        first_id = create_note(client, auth, item_id)["id"]
        second_id = create_note(client, auth, item_id, content=second_content)["id"]
        assert first_id != second_id
        edited = {"content": "财务已核对实际分配数量，并补齐对应销售订单号。"}
        assert_status(client.patch(f"{NOTES}/{first_id}", headers=auth, json=edited), 200, 204)

    with open_client() as restarted:
        auth = sign_in_again(restarted, isolated_env, workspace_id)
        notes = get_json(restarted, auth, notes_path)
        assert {note["id"]: note["content"] for note in notes} == {
            first_id: edited["content"],
            second_id: second_content,
        }
        assert get_json(restarted, auth, item_path)["note_count"] == 2
        assert_status(restarted.delete(f"{NOTES}/{first_id}", headers=auth), 200, 204)

    with open_client() as restarted:
        auth = sign_in_again(restarted, isolated_env, workspace_id)
        notes = get_json(restarted, auth, notes_path)
        assert [(note["id"], note["content"]) for note in notes] == [(second_id, second_content)]
        assert get_json(restarted, auth, item_path)["note_count"] == 1


def test_ac03_attachment_storage_download_archive_and_delete(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        auth = factory_auth(client, admin_token(client, isolated_env))
        workspace_id = auth["X-Workspace-Id"]
        item_id = get_json(client, auth, CHECKLISTS)["items"][0]["id"]
        item_path = f"{ITEMS}/{item_id}"
        note = create_note(client, auth, item_id)
        attachment = upload_attachment(client, auth, item_id)
        storage_key = attachment["storage_key"]
        assert storage_key.startswith(f"fde-archive/{workspace_id}/")
        storage_root = Path(isolated_env["STORAGE_LOCAL_ROOT"])
        stored_path = storage_root / storage_key
        assert stored_path.resolve().is_relative_to(
            storage_root.resolve() / "fde-archive" / workspace_id
        )
        assert stored_path.read_bytes() == EVIDENCE
        attachment_id = attachment["id"]
        download_path = f"{ATTACHMENTS}/{attachment_id}/download"

    with open_client() as restarted:
        auth = sign_in_again(restarted, isolated_env, workspace_id)
        listed = get_json(restarted, auth, f"{item_path}/attachments")
        archive = get_json(restarted, auth, ARCHIVE)
        assert [(row["id"], row["content"]) for row in archive["notes"]] == [
            (note["id"], NOTE["content"])
        ]
        assert [row["id"] for row in listed] == [attachment_id]
        assert [row["id"] for row in archive["attachments"]] == [attachment_id]
        for record in (attachment, listed[0], archive["attachments"][0]):
            assert not ({"public_url", "presigned_url"} & record.keys())
            assert record["filename"] == FILENAME
            assert record["content_type"] == CONTENT_TYPE
            assert record["size_bytes"] == len(EVIDENCE)
            assert record["storage_key"] == storage_key
        assert get_json(restarted, auth, item_path)["attachment_count"] == 1

        downloaded = restarted.get(download_path, headers=auth, follow_redirects=False)
        assert_status(downloaded, 200)
        assert downloaded.content == EVIDENCE
        logged_out = {"X-Workspace-Id": auth["X-Workspace-Id"]}
        assert_status(restarted.get(download_path, headers=logged_out, follow_redirects=False), 401)

        assert_status(restarted.delete(f"{ATTACHMENTS}/{attachment_id}", headers=auth), 200, 204)
        assert not stored_path.exists()
        assert_status(restarted.get(download_path, headers=auth, follow_redirects=False), 404)
        assert get_json(restarted, auth, f"{item_path}/attachments") == []
        assert get_json(restarted, auth, item_path)["attachment_count"] == 0
        archive_after_delete = get_json(restarted, auth, ARCHIVE)
        assert archive_after_delete["attachments"] == []
        assert [row["id"] for row in archive_after_delete["notes"]] == [note["id"]]


def resource_requests(
    item_id: ObjectId, note_id: ObjectId, attachment_id: ObjectId
) -> list[tuple[str, str, JsonObject]]:
    item_path = f"{ITEMS}/{item_id}"
    return [
        ("GET", item_path, {}),
        ("PATCH", item_path, {"json": {"title": "越权改写核对项"}}),
        ("DELETE", item_path, {}),
        ("GET", f"{item_path}/notes", {}),
        ("POST", f"{item_path}/notes", {"json": NOTE}),
        ("PATCH", f"{NOTES}/{note_id}", {"json": {"content": "越权改写备注"}}),
        ("DELETE", f"{NOTES}/{note_id}", {}),
        ("GET", f"{item_path}/attachments", {}),
        (
            "POST",
            f"{item_path}/attachments",
            {"files": {"file": (FILENAME, EVIDENCE, CONTENT_TYPE)}},
        ),
        ("GET", f"{ATTACHMENTS}/{attachment_id}/download", {}),
        ("DELETE", f"{ATTACHMENTS}/{attachment_id}", {}),
    ]


@pytest.mark.parametrize("credential", ["employee", "all-permissions", "scoped-mcp"])
def test_ac03_enterprise_roles_and_scoped_mcp_are_forbidden_on_all_fde_routes(
    open_client: OpenClient, isolated_env: dict[str, str], credential: str
) -> None:
    with open_client() as client:
        admin = factory_auth(client, admin_token(client, isolated_env))
        dept_id = create_department(client, admin, "制造中心")["id"]
        permissions: list[str] = []
        scope = "SELF_ONLY"
        if credential != "employee":
            scope = "ALL"
            catalog = get_json(client, admin, f"{API}/system/permissions")
            permissions = [permission["code"] for permission in catalog]
            assert DEPT_CREATE_PERMISSION in permissions
        role_id = create_role(client, admin, role_payload(scope, permissions=permissions))["id"]
        username = "enterprise_operator"
        employee = create_employee(client, admin, employee_payload(username, dept_id, role_id))
        token = login(client, username, EMPLOYEE_PASSWORD)["access_token"]
        if credential == "scoped-mcp":
            issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(employee["id"]))
            assert_status(issued, 200, 201)
            token = issued.json()["plain_token"]
        auth = headers(token, admin["X-Workspace-Id"])
        profile = get_json(client, auth, f"{API}/auth/me")
        assert profile["user_id"] == employee["id"]
        assert profile["is_fde_admin"] is False
        assert profile["data_scope"] == scope
        assert set(profile["permissions"]) == set(permissions)
        assert_status(client.get(CHECKLISTS, headers=auth, follow_redirects=False), 403)

        item = get_json(client, admin, CHECKLISTS)["items"][0]
        note = create_note(client, admin, item["id"])
        attachment = upload_attachment(client, admin, item["id"])
        requests = [
            ("POST", ITEMS, {"json": item_payload(item["stage_code"])}),
            ("GET", ARCHIVE, {}),
            *resource_requests(item["id"], note["id"], attachment["id"]),
        ]
        for method, path, payload in requests:
            assert_status(
                client.request(method, path, headers=auth, follow_redirects=False, **payload), 403
            )


def test_ac03_fde_admin_cannot_access_or_mutate_another_workspace_by_id(
    open_client: OpenClient, isolated_env: dict[str, str]
) -> None:
    with open_client() as client:
        token = admin_token(client, isolated_env)
        auth_a = factory_auth(client, token)
        auth_b = factory_auth(client, token, "factory-b")
        stage_code = get_json(client, auth_a, CHECKLISTS)["items"][0]["stage_code"]
        item = create_item(client, auth_a, item_payload(stage_code))
        item_id = item["id"]
        note = create_note(client, auth_a, item_id)
        attachment = upload_attachment(client, auth_a, item_id)

        checklist_b = get_json(client, auth_b, CHECKLISTS)
        assert item_id not in {record["id"] for record in checklist_b["items"]}
        assert get_json(client, auth_b, ARCHIVE) == {"notes": [], "attachments": []}
        for method, path, payload in resource_requests(item_id, note["id"], attachment["id"]):
            assert_status(
                client.request(method, path, headers=auth_b, follow_redirects=False, **payload),
                403,
                404,
            )
        assert get_json(client, auth_b, CHECKLISTS) == checklist_b
        assert get_json(client, auth_b, ARCHIVE) == {"notes": [], "attachments": []}

        assert get_json(client, auth_a, f"{ITEMS}/{item_id}")["title"] == item["title"]
        notes_a = get_json(client, auth_a, f"{ITEMS}/{item_id}/notes")
        assert [(record["id"], record["content"]) for record in notes_a] == [
            (note["id"], NOTE["content"])
        ]
        attachments_a = get_json(client, auth_a, f"{ITEMS}/{item_id}/attachments")
        assert [record["id"] for record in attachments_a] == [attachment["id"]]
        archived_a = get_json(client, auth_a, ARCHIVE)
        assert [record["id"] for record in archived_a["notes"]] == [note["id"]]
        assert [record["id"] for record in archived_a["attachments"]] == [attachment["id"]]
        download = client.get(
            f"{ATTACHMENTS}/{attachment['id']}/download", headers=auth_a, follow_redirects=False
        )
        assert_status(download, 200)
        assert download.content == EVIDENCE
