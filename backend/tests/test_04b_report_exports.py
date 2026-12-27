from base64 import b64encode
from io import BytesIO
from pathlib import Path
from re import fullmatch
from zipfile import ZipFile

import pypdfium2 as pdfium
import pytest
from docx import Document
from openpyxl import load_workbook
from PIL import Image
from test_analytics_playbook_contract import (
    COLLECTION,
    FULFILLMENT,
    PRIVATE_FILE,
    PlaybookCase,
    account,
    run_analysis,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_reports_contract import REPORTS, save_run

from app.modules.analytics import router_playbook
from tests.test_analytics_overview_contract import checked, read, read_list
from tests.test_system_contract import API, AUDIT_LOGS


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.case_account_logins("chair", "employee", "manager", "outsider", "domain_denied")
def test_report_owner_can_inspect_revoke_and_delete_shares(playbook_case: PlaybookCase) -> None:
    case = playbook_case
    path, _ = save_run(case)
    client = case.client
    owner, employee = case.chair.auth, case.employee.auth
    grants = {
        "user_ids": sorted([case.employee.id, case.domain_denied.id]),
        "department_ids": [case.sales],
        "acknowledge_restricted": True,
    }
    checked(client.post(f"{path}/share", headers=owner, json=grants), 204)
    assert read(client, employee, path)["title"]
    assert read(client, case.manager.auth, path)["title"]
    checked(client.get(f"{path}/export", headers=employee), 200)

    shared = read(client, owner, f"{path}/shares")
    assert {item["id"] for item in shared["users"]} == set(grants["user_ids"])
    checked(client.get(path, headers=case.domain_denied.auth), 404)
    assert [item["id"] for item in shared["departments"]] == [case.sales]
    for unauthorized in (employee, case.manager.auth, case.outsider.auth):
        checked(client.get(f"{path}/shares", headers=unauthorized), 403, 404)
        checked(client.delete(f"{path}/shares?confirm=true", headers=unauthorized), 403, 404)
        checked(client.delete(f"{path}?confirm=true", headers=unauthorized), 403, 404)

    checked(client.delete(f"{path}/shares", headers=owner), 422)
    checked(client.delete(f"{path}/shares?confirm=true", headers=owner), 204)
    checked(client.delete(f"{path}/shares?confirm=true", headers=owner), 204)
    assert read(client, owner, f"{path}/shares") == {"users": [], "departments": []}
    assert read_list(client, employee, REPORTS) == []
    for route in (path, f"{path}/export", f"{path}/export?format=docx"):
        denied = client.get(route, headers=employee)
        checked(denied, 403)
        assert denied.json()["detail"] == "当前可查范围没有此报告"

    (role,) = read(client, owner, f"{API}/auth/me")["role_ids"]
    newcomer = account(client, case.admin, "after_revoke_reader", case.sales, [role])
    for identity in (newcomer.auth, case.domain_denied.auth):
        for route in (path, f"{path}/export"):
            missing = client.get(route, headers=identity)
            checked(missing, 404)
            assert missing.json()["detail"] == "当前可查范围没有此报告"

    checked(client.post(f"{path}/share", headers=owner, json=grants), 204)
    assert read(client, employee, path)["title"]
    assert read(client, case.manager.auth, path)["title"]
    checked(client.delete(f"{path}?confirm=true", headers=owner), 204)
    assert read_list(client, owner, REPORTS) == []
    checked(client.get(path, headers=owner), 404)
    checked(client.get(path, headers=employee), 403)
    checked(client.get(path, headers=case.outsider.auth), 404)

    audit = read_list(client, case.admin, AUDIT_LOGS)
    report_id = int(path.rsplit("/", 1)[-1])
    events = [item for item in audit if item["resource_id"] == report_id]
    (revoke,) = [item for item in events if item["action"] == "analytics.report.revoke"]
    (deleted,) = [item for item in events if item["action"] == "analytics.report.delete"]
    assert revoke["action_label"] == "撤回报告分享"
    assert deleted["action_label"] == "删除分析报告"
    before = {"user_ids": grants["user_ids"], "department_ids": [case.sales]}
    for row in (revoke, deleted):
        assert row["diff"] == {"before": before, "after": {"user_ids": [], "department_ids": []}}
    for route in (path, f"{path}/export"):
        checked(client.get(route, headers=case.manager.auth), 403)


def save_scene(case: PlaybookCase, scene: str) -> str:
    run = run_analysis(case, case.chair, scene)
    saved = case.client.post(
        REPORTS,
        headers=case.chair.auth,
        json={"analysis_id": run["analysis_id"], "title": "=1+1 <强调> 制造分析"},
    )
    checked(saved, 201)
    return f"{REPORTS}/{saved.json()['id']}"


def docx_text(content: bytes) -> str:
    doc = Document(BytesIO(content))
    return "\n".join(
        [row.text for row in doc.paragraphs]
        + [cell.text for table in doc.tables for row in table.rows for cell in row.cells]
    )


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.case_account_logins("chair", "employee")
def test_report_formats_use_two_authorized_snapshots(playbook_case: PlaybookCase) -> None:
    case = playbook_case
    markers: set[str] = set()
    for scene, label in ((FULFILLMENT, "履约分析"), (COLLECTION, "回款归因")):
        url = save_scene(case, scene) + "/export"
        detail = case.client.get(url.removesuffix("/export"), headers=case.chair.auth)
        checked(detail, 200)
        assert "no-store" in {directive.strip() for directive in detail.headers["cache-control"].split(",")}
        marker = detail.headers.get("x-report-projection", "")
        if not fullmatch(r"[0-9a-f]{64}", marker) or marker in markers:
            pytest.fail("报告详情须提供各自的不透明投影标记")
        markers.add(marker)
        assert read(case.client, case.chair.auth, url)["snapshot"]["scene"] == scene
        responses = {
            kind: case.client.get(url, headers=case.chair.auth, params={"format": kind})
            for kind in ("docx", "xlsx", "md", "json")
        }
        for response in responses.values():
            checked(response, 200)
            assert response.headers["cache-control"] == "no-store"
            if response.headers.get("x-report-projection") != marker:
                pytest.fail("正式导出须携带生成该文件所用的投影标记")

        text = docx_text(responses["docx"].content)
        assert label in text and "=1+1 <强调>" in text
        doc = Document(BytesIO(responses["docx"].content))
        assert len(doc.inline_shapes) >= 2
        with BytesIO(responses["xlsx"].content) as content:
            book = load_workbook(content)
            assert any(
                cell.value == "=1+1 <强调> 制造分析" and cell.data_type == "s"
                for sheet in book
                for row in sheet.rows
                for cell in row
            )
            book.close()
        with ZipFile(BytesIO(responses["xlsx"].content)) as archive:
            assert {"xl/charts/chart1.xml", "xl/charts/chart2.xml"} <= set(archive.namelist())
        markdown = responses["md"].text
        assert label in markdown and "&lt;强调&gt;" in markdown and "<强调>" not in markdown
        assert "批次" in markdown

        if scene == COLLECTION:
            assert PRIVATE_FILE in text
            checked(
                case.client.post(
                    url.removesuffix("/export") + "/share",
                    headers=case.chair.auth,
                    json={"user_ids": [case.employee.id], "acknowledge_restricted": True},
                ),
                204,
            )
            exported = case.client.get(url + "?format=docx", headers=case.employee.auth)
            checked(exported, 200)
            assert PRIVATE_FILE not in docx_text(exported.content)
            projected = case.client.get(url.removesuffix("/export"), headers=case.employee.auth)
            checked(projected, 200)
            projected_marker = projected.headers.get("x-report-projection", "")
            if (
                not fullmatch(r"[0-9a-f]{64}", projected_marker)
                or projected_marker == marker
                or projected_marker != exported.headers.get("x-report-projection")
            ):
                pytest.fail("文件只可复用同一接收方的授权投影标记")
            # 同经营范围的独立账号仍须经合同自身权限过滤。
            (role,) = read(case.client, case.chair.auth, f"{API}/auth/me")["role_ids"]
            reader = account(case.client, case.admin, "report_reader", case.sales, [role])
            report_path = url.removesuffix("/export")
            checked(case.client.post(
                report_path + "/share", headers=case.chair.auth,
                json={"user_ids": [reader.id], "acknowledge_restricted": True},
            ), 204)
            snapshot = read(case.client, reader.auth, report_path)["snapshot"]
            assert snapshot is not None and snapshot["evidence_notice"]
            scoped = case.client.get(url + "?format=docx", headers=reader.auth)
            checked(scoped, 200)
            assert PRIVATE_FILE not in docx_text(scoped.content)
            assert snapshot["evidence_notice"] in docx_text(scoped.content)


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.case_account_logins("chair")
def test_projection_headers_cover_pdf_responses(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = playbook_case
    path = save_scene(case, FULFILLMENT)
    response = case.client.get(path, headers=case.chair.auth)
    checked(response, 200)
    expected = response.headers.get("x-report-projection", "")
    if not fullmatch(r"[0-9a-f]{64}", expected):
        pytest.fail("PDF 模型须绑定报告详情投影")
    # 文件内容在真实 PDF 测试中验证，此处仅隔离本机渲染依赖，仍调用完整授权路由。
    monkeypatch.setattr(router_playbook, "render", lambda _report, _kind: b"synthetic-pdf")
    image = BytesIO()
    Image.new("RGB", (8, 8), "#ec2380").save(image, "PNG")
    url = path + "/export?format=pdf"
    result = case.client.get(url, headers=case.chair.auth)
    with_chart = case.client.post(
        url, headers=case.chair.auth,
        json={"chart_data_url": "data:image/png;base64," + b64encode(image.getvalue()).decode("ascii")},
    )
    for export in (result, with_chart):
        checked(export, 200)
        assert export.headers["cache-control"] == "no-store"
        if export.headers.get("x-report-projection") != expected:
            pytest.fail("两种 PDF 均须绑定生成用的投影标记")


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.case_account_logins("chair")
@pytest.mark.parametrize(("scene", "label"), [(FULFILLMENT, "履约分析"), (COLLECTION, "回款归因")])
def test_pdf_supports_both_chart_paths_and_chinese(
    playbook_case: PlaybookCase,
    scene: str,
    label: str,
    tmp_path: Path,
) -> None:
    case = playbook_case
    url = save_scene(case, scene) + "/export?format=pdf"
    detail = case.client.get(url.removesuffix("/export?format=pdf"), headers=case.chair.auth)
    checked(detail, 200)
    marker = detail.headers.get("x-report-projection", "")
    if not fullmatch(r"[0-9a-f]{64}", marker):
        pytest.fail("PDF 对应详情缺少有效投影标记")
    image = BytesIO()
    Image.new("RGB", (160, 60), "#ec2380").save(image, "PNG")
    chart = "data:image/png;base64," + b64encode(image.getvalue()).decode("ascii")
    for result, frontend in (
        (case.client.get(url, headers=case.chair.auth), False),
        (case.client.post(url, headers=case.chair.auth, json={"chart_data_url": chart}), True),
    ):
        checked(result, 200)
        assert result.headers["cache-control"] == "no-store"
        if result.headers.get("x-report-projection") != marker:
            pytest.fail("两种 PDF 均须携带生成文件的投影标记")
        (tmp_path / ("frontend.png.pdf" if frontend else "backend.svg.pdf")).write_bytes(
            result.content
        )
        with pdfium.PdfDocument(result.content) as pdf:
            text, kinds = [], []
            backend_pixels = frontend_pixels = 0
            for page in pdf:
                textpage = page.get_textpage()
                text.append(textpage.get_text_range())
                kinds.extend(pdfium.raw.FPDFPageObj_GetType(item.raw) for item in page.get_objects(max_depth=4))
                bitmap = page.render(scale=1)
                pixels = bitmap.to_pil().convert("RGB")
                backend_pixels += sum(
                    count
                    for count, color in pixels.getcolors(1_000_000) or ()
                    if color == (35, 117, 140)
                )
                frontend_pixels += sum(
                    count
                    for count, color in pixels.getcolors(1_000_000) or ()
                    if color == (236, 35, 128)
                )
                bitmap.close()
                textpage.close()
                page.close()
            assert "制造分析" in "".join(text) and label in "".join(text)
            assert backend_pixels > 100
            assert (frontend_pixels > 100) is frontend
            assert pdfium.raw.FPDF_PAGEOBJ_PATH in kinds
            assert (pdfium.raw.FPDF_PAGEOBJ_IMAGE in kinds) is frontend

    for invalid in ("https://example.invalid/chart.png", "data:image/svg+xml;base64,PHN2Zy8+"):
        checked(
            case.client.post(url, headers=case.chair.auth, json={"chart_data_url": invalid}), 422
        )
    checked(
        case.client.post(
            url,
            headers=case.chair.auth,
            json={
                "chart_data_url": chart,
                "narrative": "客户端自填结论",
            },
        ),
        422,
    )
    checked(
        case.client.post(url, headers=case.chair.auth, json={"chart_data_url": "A" * 2_005_000}),
        413,
    )
