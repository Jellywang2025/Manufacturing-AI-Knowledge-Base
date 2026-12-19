"""工单 #14：从企业资料库公共入口验收识别、复核及校准。"""

from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from os import environ
from pathlib import Path
from time import monotonic, sleep

import httpx
import httpx2
import pypdfium2 as pdfium
import pytest
import test_knowledge_library_contract as knowledge_library
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from test_knowledge_library_contract import (
    SPACES,
    Member,
    create_space,
    document_url,
    member,
    user_access,
)
from test_system_contract import (
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    JsonObject,
    ObjectId,
    OpenClient,
    assert_status,
    create_department,
    create_role,
    headers,
    login,
    role_payload,
    serialized,
)

from app.infra.worker_queue import Task
from app.modules.knowledge.preview import PDF_LOCK
from tests.sqlite_case_template import (
    SQLITE_MEMORY_URL,
    SqliteCaseRestore,
    SqliteCaseTemplates,
    prepared_sqlite_case,
    standard_memory_environment,
)

PDF = Path(__file__).with_name("fixtures") / "document_review" / "mixed-delivery.pdf"
FILENAME = "设备交付核对样本.pdf"
COVER = "ELECTRONIC-SOURCE R2407"
DELIVERY_DATE = "首批备件应于2031年4月18日交货。"
TITLE = "第七条  交货条款"
AMOUNT = "合同总金额：78万元"
STAMPED = "备件单价：9万元"
DEADLINE = "2037年3月7日前供货完毕。"
PREVIOUS_PARAMETER = "11. 调试时应保持设备通电。"
NEXT_PARAMETER = "12. 连续通电后检查输出。"


def line(text: str, x: int, y: int, *, confidence: float = 0.999) -> JsonObject:
    # 整页左上角为原点的归一化坐标。输入只含机读行和几何，正式字段由产品生成。
    right = min(575, x + 23 * len(text))
    return {
        "text": text,
        "bbox": [x / 600, y / 800, right / 600, (y + 26) / 800],
        "confidence": confidence,
    }


DATE_LINE = line(DELIVERY_DATE, 48, 392)
TITLE_LINE = line(TITLE, 48, 710)
DEADLINE_LINE = line(DEADLINE, 48, 93, confidence=0.975)
STAMPED_LINE = line(STAMPED, 48, 374)
AMOUNT_LINE = line(AMOUNT, 48, 478)
PARAMETER_11 = line(PREVIOUS_PARAMETER, 246, 237)
PARAMETER_12 = line(NEXT_PARAMETER, 246, 192)
published_library = knowledge_library.library


@dataclass
class PageRecognition:
    """确定性外部识别替身，保留识别错误且不提供归属、状态或计算结果。"""

    original: bytes
    has_deadline_line: bool = True
    calls: list[tuple[int, str]] = field(default_factory=list)

    def recognize_page(self, original: bytes, page_no: int, *, engine: str) -> list[JsonObject]:
        assert original == self.original
        self.calls.append((page_no, engine))
        if engine == "LOCAL_VISION":
            assert page_no == 3
            return [line("备件单价：6万元", 48, 374)]
        assert engine == "LOCAL_CPU", f"离线核对意外选择了 {engine}"
        match page_no:
            case 1:
                return [line("FORCED-OCR R2407", 48, 80)]
            case 2:
                return [
                    line("设备交付明细", 48, 36),
                    line("序号  货物名称           产品参数", 48, 90),
                    line("1     电机检修台", 48, 142),
                    PARAMETER_11,
                    DATE_LINE,
                    AMOUNT_LINE,
                    line("备件数量：2台", 48, 584),
                    TITLE_LINE,
                ]
            case 3:
                return [
                    line("采用分批交货。", 48, 44),
                    *([DEADLINE_LINE] if self.has_deadline_line else []),
                    PARAMETER_12,
                    line("2     专用备件", 48, 276),
                    STAMPED_LINE,
                    line("备件小计 = 备件数量 × 备件单价", 48, 454),
                    line("预付款比例：20%", 48, 542),
                    line("预付款 = 合同总金额 × 预付款比例", 48, 630),
                ]
        pytest.fail(f"原件不存在第 {page_no} 页")


@dataclass(frozen=True)
class ReviewCase:
    client: TestClient
    admin: dict[str, str]
    space_id: ObjectId
    document_id: ObjectId
    uploader: Member
    reviewer: Member
    reader: Member
    outsider: Member
    recognition: PageRecognition

    def url(self, action: str) -> str:
        return document_url(self.document_id, action)

    def get(self, action: str, actor: Member | None = None) -> list[JsonObject] | JsonObject:
        response = self.client.get(self.url(action), headers=(actor or self.reviewer).auth)
        assert_status(response, 200)
        return response.json()

    def queue(self, actor: Member | None = None) -> list[JsonObject]:
        response = self.client.get(
            f"{SPACES}/{self.space_id}/review-items", headers=(actor or self.reviewer).auth
        )
        assert_status(response, 200)
        return [item for item in response.json() if item["document_id"] == self.document_id]


@dataclass(frozen=True)
class ReviewParties:
    client: TestClient
    admin: dict[str, str]
    space_id: ObjectId
    uploader: Member
    reviewer: Member
    reader: Member
    outsider: Member


@dataclass(frozen=True)
class ReviewSeed:
    workspace: ObjectId
    space_id: ObjectId
    identities: tuple[tuple[ObjectId, str], ...]

    @classmethod
    def capture(cls, parties: ReviewParties | ReviewCase) -> "ReviewSeed":
        return cls(
            int(parties.admin["X-Workspace-Id"]), parties.space_id,
            tuple(
                (person.id, person.username)
                for person in (parties.uploader, parties.reviewer, parties.reader, parties.outsider)
            ),
        )

    def open(self, client: TestClient, environment: dict[str, str]) -> ReviewParties:
        token = login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        uploader, reviewer, reader, outsider = (
            Member(
                user, name,
                headers(login(client, name, EMPLOYEE_PASSWORD)["access_token"], self.workspace),
            )
            for user, name in self.identities
        )
        return ReviewParties(
            client, headers(token["access_token"], self.workspace), self.space_id,
            uploader, reviewer, reader, outsider,
        )


@dataclass(frozen=True)
class RecognizedReviewSeed:
    parties: ReviewSeed
    document: ObjectId

    @classmethod
    def capture(cls, case: ReviewCase) -> "RecognizedReviewSeed":
        return cls(ReviewSeed.capture(case), case.document_id)

    def open(
        self, client: TestClient, environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    ) -> ReviewCase:
        people = self.parties.open(client, environment)
        provider = configure_review_recognition(client, monkeypatch, PDF.read_bytes())
        return ReviewCase(
            client, people.admin, people.space_id, self.document, people.uploader,
            people.reviewer, people.reader, people.outsider, provider,
        )


@pytest.fixture
def review_case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[ReviewCase]:
    def provision(client: TestClient) -> ReviewParties:
        token, workspace_id = knowledge_library.provision_library(client, isolated_env)
        admin = headers(token, workspace_id)
        department = create_department(client, admin, "设备部")
        uploader_role = create_role(
            client, admin, role_payload("SELF_ONLY", permissions=["knowledge:read", "knowledge:upload"])
        )
        # 复用既有角色操作权限与文件阅读授权，为本用例选择具体经办角色。
        reviewer_role = create_role(
            client, admin, role_payload("ALL", permissions=["knowledge:read", "knowledge:manage"])
        )
        reader_role = create_role(
            client, admin, role_payload("DEPT_ONLY", permissions=["knowledge:read"])
        )
        uploader = member(
            client, workspace_id, admin, "ocr_uploader", department["id"], uploader_role["id"]
        )
        reviewer = member(
            client, workspace_id, admin, "ocr_reviewer", department["id"], reviewer_role["id"]
        )
        reader = member(client, workspace_id, admin, "ocr_reader", department["id"], reader_role["id"])
        outsider = member(
            client, workspace_id, admin, "ocr_outsider", department["id"], reviewer_role["id"]
        )
        space_id = create_space(client, admin, "设备交付", [uploader, reviewer, reader])
        create_space(client, admin, "售后服务", [outsider])
        return ReviewParties(client, admin, space_id, uploader, reviewer, reader, outsider)

    def provision_recognized(client: TestClient) -> ReviewCase:
        prepared = upload_review_input(provision(client), monkeypatch)
        recognize(prepared)
        # READY 只表示识别完成。模板须等本次上传的异步索引提交后才能复制。
        app = client.app
        assert isinstance(app, FastAPI)
        deadline = monotonic() + 10
        query = select(Task.state).where(
            Task.kind == "index_recognition",
            Task.payload["document_id"].as_integer() == int(prepared.document_id),
        )
        while True:
            with app.state.session_factory() as db:
                states = set(db.scalars(query))
            if not states.intersection({"QUEUED", "RUNNING"}):
                assert states == {"SUCCEEDED"}, states
                break
            assert monotonic() < deadline, "模板中的资料索引未在 10 秒内完成"
            sleep(0.05)
        return prepared

    with knowledge_library.library_database(monkeypatch):
        memory = sqlite_case_restore.use_memory_seed
        database_url = SQLITE_MEMORY_URL if memory else isolated_env["DATABASE_URL"]
        can_prepare_input = (
            request.node.get_closest_marker("recognized_review_input") is not None
            and request.node.get_closest_marker("slow") is None
            and environ.get("DATABASE_URL") == database_url
            and (not memory or standard_memory_environment(isolated_env))
        )
        if can_prepare_input:
            with prepared_sqlite_case(
                request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates,
                "recognized", provision_recognized, RecognizedReviewSeed.capture,
                lambda client, seed: seed.open(client, isolated_env, monkeypatch),
                memory=memory,
            ) as prepared:
                yield prepared
            return

        with prepared_sqlite_case(
            request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates,
            "review", provision, ReviewSeed.capture, lambda client, seed: seed.open(client, isolated_env),
        ) as prepared:
            yield upload_review_input(prepared, monkeypatch)


def upload_review_input(
    prepared: ReviewParties, monkeypatch: pytest.MonkeyPatch,
) -> ReviewCase:
    client, admin, space_id = prepared.client, prepared.admin, prepared.space_id
    uploader, reviewer, reader, outsider = (
        prepared.uploader, prepared.reviewer, prepared.reader, prepared.outsider,
    )

    original = PDF.read_bytes()
    provider = configure_review_recognition(client, monkeypatch, original)
    response = client.post(
        f"{SPACES}/{space_id}/documents",
        headers=uploader.auth,
        data={
            "metadata": serialized(
                {
                    "scope_type": "USER",
                    "user_grants": [user_access(person) for person in (uploader, reviewer, reader)]
                    + [user_access(outsider)],
                    "allow_download": False,
                    "version": "交付版 1",
                    "status": "ACTIVE",
                }
            )
        },
        files={"file": (FILENAME, original, "application/pdf")},
    )
    assert_status(response, 201)
    document_id = response.json()["id"]
    detail = client.get(document_url(document_id), headers=reviewer.auth)
    assert_status(detail, 200)
    assert detail.json()["can_read"] is True
    return ReviewCase(
        client, admin, space_id, document_id, uploader, reviewer, reader, outsider, provider
    )


def configure_review_recognition(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, original: bytes,
) -> PageRecognition:
    provider = PageRecognition(original)
    # 拟定的应用装配口，仅替换外部识别器，真实产品读取原件、分流、决策和建索引。
    app = client.app
    assert isinstance(app, FastAPI)
    app.state.ocr_provider = provider

    def forbid_http(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        pytest.fail(f"识别契约不应出站访问 {request.url.host}")

    async def forbid_async_http(
        _transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        pytest.fail(f"识别契约不应出站访问 {request.url.host}")

    # TestClient 使用 ASGI 传输，正常登录和业务请求不经过 HTTPTransport。
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbid_http)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid_async_http)
    return provider


def recognize(case: ReviewCase, *, force: bool = False) -> dict[int, JsonObject]:
    if force:
        response = case.client.post(
            case.url("recognition"), headers=case.reviewer.auth, json={"force_ocr": True}
        )
        assert_status(response, 200, 202, 204)
    # 正常上传应自动开始默认识别。人工操作用于强制重识。
    deadline = monotonic() + 10
    while monotonic() < deadline:
        state = case.get("recognition")
        assert isinstance(state, dict)
        if state["status"] == "READY":
            return {page["page_no"]: page for page in state["pages"]}
        assert state["status"] in {"QUEUED", "PROCESSING"}, state["status"]
        sleep(0.05)
    pytest.fail("确定性识别在 10 秒内没有完成")


def formal(case: ReviewCase) -> dict[str, JsonObject]:
    available = case.get("formal-evidence")
    assert isinstance(available, list)
    return {row["field"]: row for row in available}


def review_items(case: ReviewCase) -> dict[str, JsonObject]:
    return {item["field"]: item for item in case.queue()}


def assert_source(sources: list[JsonObject], page_no: int, expected: JsonObject) -> None:
    for source in sources:
        if source["page_no"] == page_no and expected["text"] in source["text"]:
            assert source["bbox"] == pytest.approx(expected["bbox"], abs=0.005)
            return
    pytest.fail(f"第 {page_no} 页没有命中原文 {expected['text']}")


def decide(
    case: ReviewCase, items: list[JsonObject], *, actor: Member | None = None
) -> httpx2.Response:
    return case.client.post(
        case.url("review-decisions"), headers=(actor or case.reviewer).auth, json={"items": items}
    )


def correction(items: dict[str, JsonObject]) -> list[JsonObject]:
    return [
        {"item_id": items["contract_total"]["id"], "action": "CORRECT", "value": "180000"},
        {"item_id": items["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
    ]


def test_ac05_existing_upload_and_current_acl_expose_complete_mixed_pages(
    review_case: ReviewCase,
) -> None:
    case = review_case
    with PDF_LOCK, pdfium.PdfDocument(case.recognition.original) as pdf:
        for page_index in range(3):
            with closing(pdf[page_index]) as page, closing(page.get_textpage()) as text_page:
                text = text_page.get_text_range().strip()
                if page_index == 0:
                    assert COVER in text
                else:
                    assert not text
    pages: list[bytes] = []
    for page in (2, 3):
        response = case.client.get(case.url(f"preview?page={page}"), headers=case.reviewer.auth)
        assert_status(response, 200)
        assert response.headers["X-Page-Count"] == "3"
        assert response.headers["content-type"] == "image/png"
        with Image.open(BytesIO(response.content)) as image:
            assert image.width / image.height == pytest.approx(0.75, abs=0.01)
        pages.append(response.content)
    assert pages[0] != pages[1]
    assert_status(case.client.get(case.url("preview?page=3"), headers=case.outsider.auth), 403, 404)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac05_mixed_pdf_uses_independent_facts_and_forced_ocr_reads_every_page(
    review_case: ReviewCase,
) -> None:
    case = review_case
    pages = recognize(case)
    assert set(pages) == {1, 2, 3}
    assert [pages[page]["source"] for page in (1, 2, 3)] == [
        "ELECTRONIC",
        "LOCAL_CPU",
        "LOCAL_CPU",
    ]
    assert any(COVER in item["text"] for item in pages[1]["lines"])
    assert case.recognition.calls
    assert set(case.recognition.calls) == {(2, "LOCAL_CPU"), (3, "LOCAL_CPU")}

    indexed = formal(case)
    assert indexed["delivery_date"]["value"] == "2031-04-18"
    assert_source(indexed["delivery_date"]["evidence"], 2, DATE_LINE)
    assert {"spare_unit_price", "spare_subtotal", "completion_deadline"}.isdisjoint(indexed)
    items = review_items(case)
    for name in ("spare_unit_price", "spare_subtotal", "completion_deadline"):
        assert items[name]["status"] == "PENDING"
        assert items[name].get("value") is None
    assert_source(items["spare_unit_price"]["evidence"], 3, STAMPED_LINE)
    assert "spare_unit_price" in items["spare_subtotal"]["dependencies"]
    assert "spare_quantity" in items["spare_subtotal"]["dependencies"]
    assert_source(items["completion_deadline"]["evidence"], 3, DEADLINE_LINE)
    assert_source(items["completion_deadline"]["context"], 2, TITLE_LINE)
    assert "actual_arrival_date" not in indexed

    case.recognition.calls.clear()
    forced = recognize(case, force=True)
    assert {page["source"] for page in forced.values()} == {"LOCAL_CPU"}
    assert any("FORCED-OCR" in item["text"] for item in forced[1]["lines"])
    assert set(case.recognition.calls) == {(n, "LOCAL_CPU") for n in (1, 2, 3)}


def test_ac05_offline_vision_is_manual_and_cloud_is_rejected(review_case: ReviewCase) -> None:
    case = review_case
    recognize(case)
    path = case.url("recognition/visual-review")
    response = case.client.post(
        path, headers=case.reviewer.auth, json={"page_no": 3, "engine": "LOCAL"}
    )
    assert_status(response, 200)
    result = response.json()
    assert result["page_no"] == 3
    assert "备件单价：6万元" in serialized(result["suggestions"])
    assert (3, "LOCAL_VISION") in case.recognition.calls
    assert review_items(case)["spare_unit_price"]["status"] == "PENDING"
    assert {"spare_unit_price", "spare_subtotal"}.isdisjoint(formal(case))
    calls = case.recognition.calls.copy()
    denied = case.client.post(
        path, headers=case.reviewer.auth, json={"page_no": 3, "engine": "CLOUD"}
    )
    assert_status(denied, 403, 409, 422)
    assert case.recognition.calls == calls


def test_ac05_title_only_does_not_claim_a_cutoff_date_location(review_case: ReviewCase) -> None:
    case = review_case
    case.recognition.has_deadline_line = False
    recognize(case)
    deadline = review_items(case)["completion_deadline"]
    assert deadline["status"] == "PENDING"
    assert deadline.get("value") is None
    assert not deadline["evidence"], "只识别到标题时，标题只能作为上下文"
    assert_source(deadline["context"], 2, TITLE_LINE)
    assert "completion_deadline" not in formal(case)
    assert formal(case)["delivery_date"]["value"] == "2031-04-18"


@pytest.mark.recognized_review_input
def test_ac05_human_correction_admits_pending_cross_page_calculation(
    review_case: ReviewCase,
) -> None:
    case = review_case
    recognize(case)
    before = formal(case)
    assert {"spare_unit_price", "spare_subtotal"}.isdisjoint(before)
    item = review_items(case)["spare_unit_price"]
    assert_status(
        decide(case, [{"item_id": item["id"], "action": "CORRECT", "value": "60000"}]), 200, 204
    )
    after = formal(case)
    assert Decimal(str(after["spare_unit_price"]["value"])) == 60000
    subtotal = after["spare_subtotal"]
    assert Decimal(str(subtotal["value"])) == 120000
    assert {source["page_no"] for source in subtotal["evidence"]} >= {2, 3}
    assert review_items(case)["completion_deadline"]["status"] == "PENDING"
    assert "completion_deadline" not in after


def test_ac07_pending_and_typical_sample_support_confirmation_and_partial_review(
    review_case: ReviewCase,
) -> None:
    case = review_case
    case.queue()  # 先验证正常空间的复核清单入口。
    recognize(case)
    items = review_items(case)
    for name, kind, page, original in (
        ("spare_unit_price", "PENDING", 3, STAMPED_LINE),
        ("delivery_date", "SAMPLE", 2, DATE_LINE),
        ("parameter_continuation", "PENDING", 3, PARAMETER_12),
    ):
        item = items[name]
        assert item["kind"] == kind
        assert item["reason"].strip()
        assert_source(item["evidence"], page, original)
    assert_source(items["parameter_continuation"]["context"], 2, PARAMETER_11)
    changes = [
        {"item_id": items["delivery_date"]["id"], "action": "CONFIRM"},
        {
            "item_id": items["parameter_continuation"]["id"],
            "action": "KEEP_PENDING",
            "continuation_confirmed": True,
            "goods_owner": None,
        },
    ]
    assert_status(decide(case, changes), 200, 204)
    confirmed = case.get(f"review-items/{items['delivery_date']['id']}")
    assert isinstance(confirmed, dict)
    assert confirmed["status"] == "CONFIRMED"
    assert formal(case)["delivery_date"]["value"] == "2031-04-18"
    continuation = case.get(f"review-items/{items['parameter_continuation']['id']}")
    assert isinstance(continuation, dict)
    assert continuation["status"] == "PENDING"
    assert continuation["continuation_confirmed"] is True
    assert continuation["goods_owner"] is None
    assert "parameter_continuation" not in formal(case)


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac08_batch_correction_rebuilds_formal_evidence_and_preserves_old_reference(
    review_case: ReviewCase,
) -> None:
    case = review_case
    recognize(case)
    before = formal(case)
    total = before["contract_total"]
    assert Decimal(str(total["value"])) == 780000
    assert_source(total["evidence"], 2, AMOUNT_LINE)
    assert Decimal(str(before["advance_payment"]["value"])) == 156000
    old_url = f"formal-evidence/{total['id']}"
    logs_before = case.get("calibration-logs")
    assert isinstance(logs_before, list)

    since = datetime.now().astimezone().replace(microsecond=0)
    assert_status(decide(case, correction(review_items(case))), 200, 204)
    until = datetime.now().astimezone()
    after = formal(case)
    assert Decimal(str(after["contract_total"]["value"])) == 180000
    assert Decimal(str(after["advance_rate"]["value"])) == Decimal("0.30")
    assert Decimal(str(after["advance_payment"]["value"])) == 54000
    candidates = case.get("formal-evidence")
    assert isinstance(candidates, list)
    assert all(
        Decimal(str(row["value"])) == 180000
        for row in candidates
        if row["field"] == "contract_total"
    ), "正式取材不得同时返回已更正的旧值"
    assert {"spare_unit_price", "spare_subtotal"}.isdisjoint(after)
    assert review_items(case)["spare_unit_price"]["status"] == "PENDING"

    old = case.get(old_url)
    assert isinstance(old, dict)
    assert Decimal(str(old["value"])) == 780000
    assert_source(old["evidence"], 2, AMOUNT_LINE)
    assert old["corrected"] is True
    assert Decimal(str(old["replacement"]["value"])) == 180000
    assert old["replacement"]["id"] == after["contract_total"]["id"]
    assert any(
        source["page_no"] == 2 and source["bbox"] == pytest.approx(AMOUNT_LINE["bbox"], abs=0.005)
        for source in after["contract_total"]["evidence"]
    )
    logs = case.get("calibration-logs")
    assert isinstance(logs, list)
    entries = [entry for entry in logs if entry["id"] not in {item["id"] for item in logs_before}]
    assert len(entries) == 3
    by_field = {entry["field"]: entry for entry in entries}
    expected = {
        "contract_total": ("HUMAN", Decimal(780000), Decimal(180000)),
        "advance_rate": ("HUMAN", Decimal("0.20"), Decimal("0.30")),
        "advance_payment": ("SYSTEM", Decimal(156000), Decimal(54000)),
    }
    for name, (actor_kind, old_value, new_value) in expected.items():
        entry = by_field[name]
        assert entry["actor_kind"] == actor_kind
        assert (Decimal(str(entry["old_value"])), Decimal(str(entry["new_value"]))) == (
            old_value,
            new_value,
        )
        assert since <= datetime.fromisoformat(entry["created_at"]) <= until
        if actor_kind == "HUMAN":
            assert entry["actor_id"] == case.reviewer.id
    assert by_field["contract_total"]["operation_id"] == by_field["advance_rate"]["operation_id"]
    assert datetime.fromisoformat(by_field["advance_payment"]["created_at"]) >= max(
        datetime.fromisoformat(by_field[name]["created_at"])
        for name in ("contract_total", "advance_rate")
    )


def test_ac08_read_write_and_current_acl_are_enforced_on_review_history(
    review_case: ReviewCase,
) -> None:
    case = review_case
    recognize(case)
    items = review_items(case)
    old = formal(case)["contract_total"]
    actions = (
        "preview?page=3",
        "recognition",
        f"review-items/{items['spare_unit_price']['id']}",
        f"formal-evidence/{old['id']}",
        "formal-evidence",
        "calibration-logs",
    )
    logs_before = case.get("calibration-logs", case.reader)
    for action in actions:
        assert_status(case.client.get(case.url(action), headers=case.reader.auth), 200)
    assert_status(decide(case, correction(items), actor=case.reader), 403, 404)
    assert case.get("calibration-logs", case.reader) == logs_before
    assert Decimal(str(formal(case)["contract_total"]["value"])) == 780000
    assert_status(decide(case, correction(items)), 200, 204)

    def assert_protected(actor: Member) -> None:
        queue = case.client.get(f"{SPACES}/{case.space_id}/review-items", headers=actor.auth)
        if queue.is_success:
            assert case.document_id not in {item["document_id"] for item in queue.json()}
        else:
            assert_status(queue, 403, 404)
        for action in actions:
            response = case.client.get(case.url(action), headers=actor.auth, follow_redirects=False)
            assert_status(response, 403, 404)
            assert "location" not in response.headers
            assert all(
                secret not in response.text
                for secret in (STAMPED, "780000", case.reviewer.username)
            )
        assert_status(decide(case, correction(items), actor=actor), 403, 404)

    assert_protected(case.outsider)
    grants = [user_access(person) for person in (case.uploader, case.reviewer, case.outsider)]
    for extra in ([user_access(case.reader, "DISCOVER")], []):
        edit = case.client.put(
            case.url("acl"),
            headers=case.admin,
            json={"scope_type": "USER", "user_grants": grants + extra, "department_grants": []},
        )
        assert_status(edit, 200, 204)
        listing = case.client.get(f"{SPACES}/{case.space_id}/documents", headers=case.reader.auth)
        assert_status(listing, 200)
        rows = [row for row in listing.json() if row["id"] == case.document_id]
        if extra:
            assert rows[0]["filename"] == FILENAME
            assert rows[0]["can_read"] is False
        else:
            assert not rows
        assert_protected(case.reader)
    assert Decimal(str(formal(case)["contract_total"]["value"])) == 180000
