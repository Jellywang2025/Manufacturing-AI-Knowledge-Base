"""重识改变当前取材资格时，已经保存的问答仍按现时资料权限回读。"""

from collections.abc import Iterator
from contextlib import nullcontext
from decimal import Decimal
from threading import Event
from time import monotonic, sleep

import knowledge_qa_support as support
import pytest
import test_knowledge_qa_contract as qa_contract
from fastapi import FastAPI
from knowledge_qa_support import (
    MODEL_URL,
    ModelTraffic,
    ask,
    assert_status,
    citation_url,
    question_url,
)
from test_document_review_contract import (
    AMOUNT_LINE,
    ReviewCase,
    correction,
    decide,
    formal,
    recognize,
    review_items,
)
from test_knowledge_library_contract import SPACES, Library, user_access
from test_system_contract import (
    JsonObject,
    OpenClient,
    admin_token,
    create_workspace,
)

from app.modules.knowledge.models import Document, Status
from app.modules.knowledge.recognition import RecognitionError

model_traffic = support.model_traffic
qa_review_case = qa_contract.qa_review_case


@pytest.fixture(params=["sqlite", "postgresql"])
def qa_library(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Library]:
    database = support.qa_database() if request.param == "postgresql" else nullcontext()
    with database as url:
        if url is not None:
            monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", MODEL_URL)
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "qa-history", "重识历史验收厂")
            yield client, token, workspace["id"]


class FailedRescan:
    """只控制外部识别成功与失败，状态由真实重识队列推进。"""

    def __init__(self) -> None:
        self.started = Event()
        self.finish = Event()

    def recognize_page(self, original: bytes, page_no: int, *, engine: str) -> list[JsonObject]:
        self.started.set()
        self.finish.wait(20)
        raise RecognitionError("受控重识失败")


def wait_failed(case: ReviewCase) -> None:
    deadline = monotonic() + 15
    while monotonic() < deadline:
        state = case.get("recognition", case.reader)
        assert isinstance(state, dict)
        if state["status"] == "FAILED":
            return
        assert state["status"] == "PROCESSING"
        sleep(0.05)
    pytest.fail("受控重识未进入失败状态")


def test_ac08_rescan_preserves_authorized_history_without_restoring_retrieval(
    qa_review_case: ReviewCase, model_traffic: ModelTraffic
) -> None:
    case = qa_review_case
    client, auth = case.client, case.reader.auth
    app = client.app
    assert isinstance(app, FastAPI)
    recognize(case)
    before = formal(case)
    total, payment = before["contract_total"], before["advance_payment"]
    assert Decimal(str(total["value"])) == 780000
    assert Decimal(str(payment["value"])) == 156000
    question = "这份合同的总金额和预付款是多少？"
    model_traffic.answer = "合同总金额为78万元，预付款为15.6万元。[1][2][3]"
    old = ask(client, auth, case.space_id, question)
    sources = {item["evidence_id"]: item for item in old["citations"]}
    old_total, old_payment = sources[total["id"]], sources[payment["id"]]
    assert old_total["page_no"] == 2
    assert old_total["bbox"] == pytest.approx(AMOUNT_LINE["bbox"], abs=0.005)
    listing = f"{SPACES}/{case.space_id}/questions"
    history = question_url(case.space_id, old)
    citations = [citation_url(case.space_id, old, source) for source in (old_total, old_payment)]

    assert_status(decide(case, correction(review_items(case))), 204)
    current = formal(case)
    assert Decimal(str(current["advance_rate"]["value"])) == Decimal("0.30")
    for field, value in (("contract_total", 180000), ("advance_payment", 54000)):
        assert Decimal(str(current[field]["value"])) == value

    def history_is_readable() -> None:
        response = client.get(listing, headers=auth)
        assert_status(response, 200)
        listed = next((item for item in response.json() if item["id"] == old["id"]), None)
        assert listed is not None
        detail = client.get(history, headers=auth)
        assert_status(detail, 200)
        assert detail.json() == listed
        assert listed["answer"] == old["answer"]
        displayed = {item["id"]: item for item in listed["citations"]}
        for path, source, field, value in zip(
            citations,
            (old_total, old_payment),
            ("contract_total", "advance_payment"),
            (180000, 54000),
            strict=True,
        ):
            citation = client.get(path, headers=auth)
            assert_status(citation, 200)
            data = citation.json()
            assert data == displayed[source["id"]]
            for key in ("id", "evidence_id", "excerpt", "page_no", "bbox", "preview_url"):
                assert data[key] == source[key]
            assert data["corrected"] is True
            assert data["replacement"]["id"] == current[field]["id"]
            assert Decimal(str(data["replacement"]["value"])) == value
        preview = client.get(old_total["preview_url"], headers=auth, follow_redirects=False)
        assert_status(preview, 200)
        assert preview.headers["content-type"] == "image/png" and "location" not in preview.headers

    def history_is_protected() -> None:
        response = client.get(listing, headers=auth)
        assert_status(response, 200)
        assert all(item["id"] != old["id"] for item in response.json())
        for path in (history, *citations):
            assert_status(client.get(path, headers=auth), 404)

    history_is_readable()
    failed = FailedRescan()
    app.state.ocr_provider = failed
    try:
        assert_status(
            client.post(
                case.url("recognition"), headers=case.reviewer.auth, json={"force_ocr": True}
            ),
            202,
        )
        assert failed.started.wait(15)
        for status in ("PROCESSING", "FAILED"):
            if status == "FAILED":
                failed.finish.set()
                wait_failed(case)
            state = case.get("recognition", case.reader)
            assert isinstance(state, dict) and state["status"] == status
            history_is_readable()
            prompts, embedded = len(model_traffic.prompts), len(model_traffic.embedded)
            new = ask(client, auth, case.space_id, question)
            assert new["citations"] == []
            assert len(model_traffic.prompts) == prompts
            assert len(model_traffic.embedded) == embedded
    finally:
        failed.finish.set()
        app.state.ocr_provider = case.recognition

    for access in ("DISCOVER", "DENY", "READ"):
        assert_status(
            client.put(
                case.url("acl"),
                headers=case.admin,
                json={
                    "scope_type": "USER",
                    "user_grants": [
                        user_access(person) for person in (case.reviewer, case.uploader)
                    ]
                    + [user_access(case.reader, access)],
                },
            ),
            204,
        )
        if access != "READ":
            history_is_protected()
    with app.state.session_factory.begin() as db:
        document = db.get_one(Document, case.document_id)
        document.status = Status.UNKNOWN
    history_is_protected()
    with app.state.session_factory.begin() as db:
        document = db.get_one(Document, case.document_id)
        version = document.version
        document.status, document.version = Status.ACTIVE, None
    history_is_protected()
    assert_status(client.get(old_total["preview_url"], headers=auth), 200)
    with app.state.session_factory.begin() as db:
        db.get_one(Document, case.document_id).version = version

    recognize(case, force=True)
    history_is_readable()
    model_traffic.answer = "合同总金额为18万元，按30%计算预付款为5.4万元。[1][2][3]"
    fresh = ask(client, auth, case.space_id, question)
    assert {current["contract_total"]["id"], current["advance_payment"]["id"]} <= {
        item["evidence_id"] for item in fresh["citations"]
    }
    prompt = model_traffic.prompts[-1]
    assert "180000" in prompt and "54000" in prompt and "780000" not in prompt
