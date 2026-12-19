import json
from io import BytesIO
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any, Protocol, cast

import pytest
from docx import Document as WordDocument
from fastapi import FastAPI
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from app.core.policy import PermissionContext
from app.modules.knowledge.qa_material import materials
from app.modules.knowledge.recognition import OcrChildError
from app.modules.system.models import DataScope
from tests.test_knowledge_library_contract import (
    ORIGINAL,
    SPACES,
    LibraryUsers,
    create_space,
    dept_access,
    document_url,
    library,  # noqa: F401
    library_permission_case,  # noqa: F401
    upload,
    user_access,
)


class StatusResponse(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def text(self) -> str: ...


def assert_status(response: StatusResponse, expected: int) -> None:
    assert response.status_code == expected, response.text


@pytest.mark.parametrize("filename", ["作业指导.md", "作业指导.txt"])
def test_ac02_native_text_upload_and_protected_pages(
    users: LibraryUsers, filename: str,
) -> None:
    path = f"{SPACES}/{users.space_id}/documents"
    original = ("密封检验记录\n" * 52).encode()
    result = users.client.post(
        path, headers=users.admin,
        files={"file": (filename, original, "application/octet-stream")},
        data={"metadata": json.dumps({
            "scope_type": "COMPANY", "version": "A1", "status": "ACTIVE", "allow_download": False,
        })},
    )
    assert_status(result, 201)
    document_id = result.json()["id"]
    headers = users.parent.auth
    first = users.client.get(document_url(document_id, "preview"), headers=headers)
    second = users.client.get(document_url(document_id, "preview?page=2"), headers=headers)
    assert_status(first, 200)
    assert_status(second, 200)
    assert first.headers["x-page-count"] == second.headers["x-page-count"] == "2"
    assert first.headers["cache-control"] == "private, no-store"
    assert first.content != second.content
    with Image.open(BytesIO(first.content)) as image:
        assert image.format == "PNG"
        assert image.getextrema() != ((255, 255),) * 3
    assert_status(users.client.get(document_url(document_id, "download"), headers=headers), 404)


def test_ac02_replacement_preserves_old_bytes_and_lifecycle_filters(users: LibraryUsers) -> None:
    first = upload(users, "COMPANY", filename="采购规程.pdf", version="v1")
    url = document_url(first)
    replacement = users.client.post(
        document_url(first, "versions"), headers=users.admin,
        files={"file": ("采购规程.txt", "现场验收记录".encode())},
        data={"metadata": json.dumps({"version": "v2", "status": "ACTIVE"})},
    )
    assert_status(replacement, 201)
    second = replacement.json()["id"]
    headers = users.parent.auth
    historical = users.client.get(url, headers=headers)
    assert_status(historical, 200)
    assert historical.json()["status"] == "DEPRECATED"
    assert historical.json()["excluded_from_formal_qa"] is True
    assert users.client.get(document_url(first, "download"), headers=headers).content == ORIGINAL
    listing = f"{SPACES}/{users.space_id}/documents"
    filtered = users.client.get(
        listing, headers=headers, params={"q": "采购规程", "status": "ACTIVE", "limit": 1},
    )
    assert_status(filtered, 200)
    assert filtered.headers["X-Total-Count"] == "1"
    assert [row["id"] for row in filtered.json()] == [second]

    result = users.client.put(
        document_url(second, "status"), headers=users.admin, json={"status": "DRAFT"},
    )
    assert_status(result, 204)
    assert users.client.get(document_url(second), headers=headers).json()["status"] == "DRAFT"
    assert_status(users.client.delete(document_url(second), headers=users.admin), 204)
    assert_status(users.client.get(document_url(second, "preview"), headers=headers), 404)
    assert_status(users.client.get(document_url(second, "recognition"), headers=headers), 404)
    assert users.client.get(listing, headers=headers).headers["X-Total-Count"] == "1"


@pytest.mark.slow
def test_ac02_queued_recognition_reports_each_completed_page_and_retries(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started_second, release_second = Event(), Event()
    calls: list[int] = []

    class Scans:
        def recognize_page(
            self, original: bytes, page_no: int, *, engine: str,
        ) -> list[dict[str, Any]]:
            assert engine == "LOCAL_CPU"
            calls.append(page_no)
            if calls == [1]:
                raise OcrChildError("合成的可重试错误")
            if page_no == 2:
                started_second.set()
                assert release_second.wait(15)
            return [{
                "text": f"产品检验第{page_no}页", "confidence": 0.999,
                "bbox": [0.1, 0.1, 0.5, 0.2],
            }]

    app = cast(FastAPI, users.client.app)
    monkeypatch.setattr(app.state, "ocr_provider", Scans())
    original = BytesIO()
    frames = [Image.new("RGB", (500, 600), "white") for _ in range(3)]
    frames[0].save(original, format="TIFF", save_all=True, append_images=frames[1:])
    uploaded = users.client.post(
        f"{SPACES}/{users.space_id}/documents", headers=users.admin,
        files={"file": ("多页扫描.tiff", original.getvalue())},
        data={"metadata": json.dumps({"scope_type": "COMPANY", "version": "1", "status": "ACTIVE"})},
    )
    assert_status(uploaded, 201)
    status_path = document_url(uploaded.json()["id"], "recognition")
    try:
        assert started_second.wait(15)
        running = users.client.get(status_path, headers=users.parent.auth)
        assert_status(running, 200)
        assert running.json()["status"] == "PROCESSING"
        assert (running.json()["current_page"], running.json()["total_pages"]) == (1, 3)
    finally:
        release_second.set()
    deadline = monotonic() + 15
    while True:
        final = users.client.get(status_path, headers=users.parent.auth)
        assert_status(final, 200)
        if final.json()["status"] == "READY" or monotonic() >= deadline:
            break
        sleep(0.05)
    assert final.json()["status"] == "READY"
    assert (final.json()["current_page"], final.json()["total_pages"]) == (3, 3)
    assert [page["page_no"] for page in final.json()["pages"]] == [1, 2, 3]
    assert calls == [1, 1, 2, 3]


def office_bytes(extension: str) -> bytes:
    target = BytesIO()
    if extension == "docx":
        document = WordDocument()
        document.add_paragraph("泵房检验要求")
        document.add_table(rows=1, cols=1).cell(0, 0).text = "密封复检"
        document.save(target)
    elif extension == "xlsx":
        workbook = Workbook()
        sheet = workbook.active
        assert sheet is not None
        sheet.append(["泵房检验要求", 5])
        workbook.create_sheet("复检").append(["密封复检"])
        workbook.save(target)
        workbook.close()
    else:
        presentation = Presentation()
        for text in ("泵房检验要求", "密封复检"):
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
            box.text_frame.text = text
        presentation.save(target)
    return target.getvalue()


@pytest.mark.case_account_logins("parent", "child", "outside_space")
@pytest.mark.parametrize(
    "extension,scope,mime_suffix", [
        ("docx", "USER", "wordprocessingml.document"),
        ("xlsx", "DEPT", "spreadsheetml.sheet"),
        ("pptx", "COMBINED", "presentationml.presentation"),
    ],
)
def test_ac02_native_office_obeys_document_access_and_reaches_worker(
    users: LibraryUsers, extension: str, scope: str, mime_suffix: str,
) -> None:
    filename = f"泵房规程.{extension}"
    media_type = f"application/vnd.openxmlformats-officedocument.{mime_suffix}"
    allow_user = [user_access(users.parent)] if scope == "USER" else []
    if scope == "COMBINED":
        allow_user = [user_access(users.child, "DENY")]
    metadata = {
        "scope_type": scope, "version": "A1" if scope != "DEPT" else None, "status": "ACTIVE",
        "allow_download": False, "user_grants": allow_user,
        "department_grants": [dept_access(users, include_children=False)] if scope != "USER" else [],
    }
    uploaded = users.client.post(
        f"{SPACES}/{users.space_id}/documents", headers=users.admin,
        files={"file": (filename, office_bytes(extension), "application/octet-stream")},
        data={"metadata": json.dumps(metadata)},
    )
    assert_status(uploaded, 201)
    document_id = uploaded.json()["id"]
    headers = users.parent.auth
    detail = users.client.get(document_url(document_id), headers=headers)
    assert_status(detail, 200)
    assert detail.json()["media_type"] == media_type
    assert detail.json()["excluded_from_formal_qa"] is (scope == "DEPT")

    preview_path = document_url(document_id, "preview")
    protected = users.client.get(preview_path, headers=headers)
    assert_status(protected, 200)
    assert protected.headers["x-page-count"] == ("1" if extension == "docx" else "2")
    assert_status(users.client.get(preview_path, headers=users.child.auth), 404)
    assert_status(users.client.get(preview_path, headers=users.outside_space.auth), 404)
    assert_status(users.client.get(document_url(document_id, "download"), headers=headers), 404)
    recognized = wait_for_ready(users, document_id)
    assert "泵房检验要求" in json.dumps(recognized["pages"], ensure_ascii=False)
    assert "密封复检" in json.dumps(recognized["pages"], ensure_ascii=False)
    assert recognized["current_page"] == recognized["total_pages"]
    assert formal_material(users, document_id) is (scope != "DEPT")

    acl_url = document_url(document_id, "acl")
    revoked = users.client.put(acl_url, headers=users.admin, json={"scope_type": "UNSET"})
    assert_status(revoked, 204)
    for action in ("preview", "download", "recognition", "formal-evidence"):
        assert_status(users.client.get(document_url(document_id, action), headers=headers), 404)
    assert formal_material(users, document_id) is False


def formal_material(users: LibraryUsers, document_id: int) -> bool:
    profile_response = users.client.get("/api/v1/auth/me", headers=users.parent.auth)
    assert_status(profile_response, 200)
    profile = profile_response.json()
    app = cast(FastAPI, users.client.app)
    token = users.parent.auth["Authorization"].removeprefix("Bearer ")
    context = PermissionContext(
        workspace_id=profile["workspace_id"], user_id=profile["user_id"],
        is_fde_admin=profile["is_fde_admin"], role_ids=tuple(profile["role_ids"]),
        dept_id=profile["dept_id"], dept_descendants=frozenset(profile["dept_descendants"]),
        data_scope=DataScope(profile["data_scope"]), permissions=frozenset(profile["permissions"]),
        allowed_dept_ids=frozenset(), include_self=True, credential_type="web",
        web_auth_version=app.state.session_tokens.verify(token)[1],
    )
    with app.state.session_factory() as db:
        return any("泵房检验要求" in item.text for item in materials(
            db, context, int(users.space_id), {document_id},
        ))


def wait_for_ready(users: LibraryUsers, document_id: int) -> dict[str, Any]:
    deadline = monotonic() + 15
    while True:
        result = users.client.get(document_url(document_id, "recognition"), headers=users.parent.auth)
        assert_status(result, 200)
        body = result.json()
        if body["status"] == "READY":
            return body
        assert body["status"] != "FAILED" and monotonic() < deadline, body
        sleep(0.05)


@pytest.mark.slow
@pytest.mark.case_account_logins("parent")
def test_ac02_chinese_watermark_is_burned_into_pdf_and_office(
    users: LibraryUsers, tmp_path: Path,
) -> None:
    updated = users.client.put(
        f"/api/v1/system/users/{users.parent.id}", headers=users.admin,
        json={"display_name": "张晓梅"},
    )
    assert_status(updated, 200)
    pdf_id = upload(users, "COMPANY", allow_download=False)
    office = users.client.post(
        f"{SPACES}/{users.space_id}/documents", headers=users.admin,
        files={"file": ("安全操作规程.docx", office_bytes("docx"))},
        data={"metadata": json.dumps({"scope_type": "COMPANY", "allow_download": False})},
    )
    assert_status(office, 201)

    def previews() -> dict[str, bytes]:
        result = {}
        for kind, document_id in (("pdf", pdf_id), ("docx", office.json()["id"])):
            response = users.client.get(document_url(document_id, "preview"), headers=users.parent.auth)
            assert_status(response, 200)
            assert response.headers["content-type"] == "image/png"
            result[kind] = response.content
        return result

    images = previews()
    changed = users.client.put(
        f"/api/v1/system/users/{users.parent.id}", headers=users.admin,
        json={"display_name": "吴春红"},
    )
    assert_status(changed, 200)
    other = previews()
    for kind, data in images.items():
        assert data != other[kind]
        (tmp_path / f"preview-{kind}.png").write_bytes(data)


@pytest.mark.case_account_logins("parent")
def test_ac02_document_outside_selected_space_has_no_preview_or_lifecycle_access(
    users: LibraryUsers,
) -> None:
    hidden_space = create_space(users.client, users.admin, "仅限项目组", [users.secretary])
    doc = upload(users, "COMPANY", space_id=hidden_space)
    assert_status(users.client.get(document_url(doc, "preview"), headers=users.parent.auth), 404)
    assert_status(users.client.delete(document_url(doc), headers=users.parent.auth), 403)


@pytest.mark.slow
@pytest.mark.case_account_logins("parent")
def test_ac02_late_ocr_cannot_publish_into_a_superseded_document(
    users: LibraryUsers, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, finish = Event(), Event()

    class DelayedScan:
        def recognize_page(
            self, original: bytes, page_no: int, *, engine: str,
        ) -> list[dict[str, Any]]:
            started.set()
            assert finish.wait(15)
            return [{
                "text": "已废止的扫描原文", "confidence": 0.999, "bbox": [0.1, 0.1, 0.5, 0.2],
            }]

    monkeypatch.setattr(cast(FastAPI, users.client.app).state, "ocr_provider", DelayedScan())
    original = BytesIO()
    Image.new("RGB", (480, 600), "white").save(original, format="PNG")
    upload_path = f"{SPACES}/{users.space_id}/documents"
    settings = {"scope_type": "COMPANY", "version": "1", "status": "ACTIVE"}
    uploaded = users.client.post(
        upload_path, headers=users.admin, files={"file": ("旧版.png", original.getvalue())},
        data={"metadata": json.dumps(settings)},
    )
    assert_status(uploaded, 201)
    first = uploaded.json()["id"]
    try:
        assert started.wait(15)
        replacement = users.client.post(
            document_url(first, "versions"), headers=users.admin,
            files={"file": ("新版.txt", "本批质量说明".encode())},
            data={"metadata": json.dumps({"version": "2", "status": "ACTIVE"})},
        )
        assert_status(replacement, 201)
    finally:
        finish.set()
    latest = wait_for_ready(users, replacement.json()["id"])
    assert latest["pages"][0]["lines"][0]["text"] == "本批质量说明"
    old_response = users.client.get(
        document_url(first, "recognition"), headers=users.parent.auth,
    )
    assert_status(old_response, 200)
    assert old_response.json()["status"] == "CANCELLED"
    assert old_response.json()["pages"] == []
