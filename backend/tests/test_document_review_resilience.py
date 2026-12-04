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
