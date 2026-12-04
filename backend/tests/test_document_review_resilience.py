"""覆盖识别失败恢复和并发更正时的事务边界。"""

from time import monotonic, sleep

import pytest
from fastapi import FastAPI
from test_document_review_contract import (
    ReviewCase,
    correction,
    decide,
    formal,
    published_library,  # noqa: F401 - 提供已发布资料库夹具
    recognize,
    review_case,  # noqa: F401 - 复用冻结流程建立普通用户、文件和识别结果
    review_items,
)
from test_system_contract import assert_status

from app.modules.knowledge.recognition import RecognitionError
from app.modules.knowledge.review_extraction import extract
from app.modules.knowledge.review_types import RecognitionPage, SourceLine


def test_retry_preserves_manual_value_and_evidence_history(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    original = formal(case)
    assert_status(decide(case, correction(review_items(case))), 204)
    approved = formal(case)
    events = case.get("calibration-logs")

    class FailingProvider:
        def recognize_page(self, original: bytes, page_no: int, *, engine: str) -> None:
            raise RecognitionError("离线模型丢失")

    application = case.client.app
    assert isinstance(application, FastAPI)
    application.state.ocr_provider = FailingProvider()
    assert_status(
        case.client.post(
            case.url("recognition"), headers=case.reviewer.auth, json={"force_ocr": True}
        ),
        202,
    )
    deadline = monotonic() + 8
    while monotonic() < deadline:
        job = case.get("recognition")
        assert isinstance(job, dict)
        if job["status"] == "FAILED":
            assert "离线模型" in job["error"]
            break
        sleep(0.05)
    else:
        raise AssertionError("缺少失败回执")

    assert formal(case) == approved
    assert_status(case.client.get(case.url("preview?page=3"), headers=case.reviewer.auth), 200)
    application.state.ocr_provider = case.recognition
    recognize(case, force=True)
    assert formal(case) == approved
    assert case.get("calibration-logs") == events
    old = case.get(f"formal-evidence/{original['contract_total']['id']}")
    assert isinstance(old, dict)
    assert old["replacement"]["id"] == approved["contract_total"]["id"]


def test_stale_batch_rejects_all_changes_and_keeps_unrelated_revisions(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    recognize(case)
    initial = review_items(case)
    before = formal(case)
    subtotal = initial["spare_subtotal"]
    assert_status(
        decide(case, [{"item_id": subtotal["id"], "action": "CORRECT", "value": "120000"}]),
        422,
    )
    assert "spare_subtotal" not in formal(case)
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": initial["contract_total"]["id"],
                    "action": "CORRECT",
                    "value": "180000",
                },
                {
                    "item_id": initial["advance_payment"]["id"],
                    "action": "CORRECT",
                    "value": "55000",
                },
            ],
        ),
        422,
    )
    assert formal(case) == before
    rate = initial["advance_rate"]
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": rate["id"],
                    "revision": rate["revision"],
                    "action": "CORRECT",
                    "value": "0.35",
                }
            ],
        ),
        204,
    )
    approved = formal(case)
    events = case.get("calibration-logs")
    assert approved["advance_payment"]["id"] != before["advance_payment"]["id"]
    assert approved["delivery_date"]["id"] == before["delivery_date"]["id"]
    stale = correction(initial)
    stale[1]["revision"] = rate["revision"]
    assert_status(decide(case, stale), 409)
    assert formal(case) == approved
    assert case.get("calibration-logs") == events


def test_title_only_correction_requires_a_separate_source_anchor(
    request: pytest.FixtureRequest,
) -> None:
    case: ReviewCase = request.getfixturevalue("review_case")
    case.recognition.has_deadline_line = False
    recognize(case)
    row = review_items(case)["completion_deadline"]
    change = {"item_id": row["id"], "action": "CORRECT", "value": "2031-05-07"}
    assert_status(decide(case, [change]), 422)
    assert "completion_deadline" not in formal(case)
    source = {
        "page_no": 3,
        "text": "2031年5月7日前供货完毕。",
        "bbox": [0.079, 0.117, 0.51, 0.15],
    }
    assert_status(decide(case, [{**change, "source": {**source, "page_no": 4}}]), 422)
    assert_status(decide(case, [{**change, "source": source}]), 204)
    evidence = formal(case)["completion_deadline"]
    assert evidence["evidence"][0]["page_no"] == 3
    assert evidence["evidence"][0]["text"] == source["text"]
    assert evidence["context"][0]["page_no"] == 2


def test_negative_delivery_clause_does_not_publish_a_due_date() -> None:
    source = SourceLine(
        page_no=1,
        text="首批备件无须于2031年4月18日交货。",
        bbox=(0.05, 0.1, 0.9, 0.15),
        confidence=1,
    )
    result = extract([RecognitionPage(page_no=1, source="ELECTRONIC", lines=[source])])
    assert [(item.field, item.status, item.value) for item in result] == [
        ("delivery_date", "PENDING", None),
    ]
