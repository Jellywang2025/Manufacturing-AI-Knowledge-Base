from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import httpx
import httpx2
import pytest

from tests.test_system_contract import PublicResponse, assert_status

QUESTIONS = "/api/v1/knowledge/spaces/42/questions"
PREFIX = f"POST {QUESTIONS} 返回 409，预期 (201,)"


@pytest.mark.parametrize("live_http", [True, False], ids=["httpx", "httpx2"])
@pytest.mark.parametrize(
    ("suffix", "expected_status", "detail", "category"),
    [
        ("", 201, "问答索引暂未就绪，请稍后重试", "index_not_ready"),
        ("/stream", 200, "问答检索暂忙，请稍后重试", "retrieval_busy"),
        ("", 201, "可用资料或模型设置已变化，请重新提问", "sources_changed"),
        ("/stream", 200, "问答检索暂忙，请稍后重试\nsynthetic-private-body", "unclassified"),
    ],
)
def test_question_409_adds_only_the_allowlisted_category(
    live_http: bool, suffix: str, expected_status: int, detail: str, category: str,
) -> None:
    path = QUESTIONS + suffix
    url = path + "?debug=synthetic-private-query"
    body = {"detail": detail, "other": "synthetic-private-body"}
    headers = {"x-opaque": "synthetic-private-header"}
    response = (
        httpx.Response(409, request=httpx.Request("POST", url), json=body, headers=headers)
        if live_http else httpx2.Response(409, request=httpx2.Request("POST", url), json=body, headers=headers)
    )

    with pytest.raises(AssertionError) as failure:
        assert_status(response, expected_status)

    assert str(failure.value) == f"POST {path} 返回 409，预期 ({expected_status},)（问答失败分类：{category}）"


@pytest.mark.parametrize(
    "body", [b"synthetic-private-invalid-json", b'["synthetic-private-list"]',
             b'{"detail":{"text":"synthetic-private-nested"}}', b"null", b"{}"],
)
def test_malformed_question_409_preserves_the_status_failure(body: bytes) -> None:
    response = httpx.Response(409, request=httpx.Request("POST", QUESTIONS), content=body)
    with pytest.raises(AssertionError) as failure:
        assert_status(response, 201)
    assert str(failure.value) == PREFIX + "（问答失败分类：unclassified）"


@pytest.mark.parametrize("mode", ["absent", "not-callable", "raises"])
def test_unavailable_json_does_not_mask_the_status_failure(mode: str) -> None:
    response = SimpleNamespace(status_code=409, request=httpx.Request("POST", QUESTIONS),
                               is_stream_consumed=True)
    if mode == "not-callable":
        response.json = None
    elif mode == "raises":
        response.json = Mock(side_effect=RuntimeError("synthetic-private-exception"))

    with pytest.raises(AssertionError) as failure:
        assert_status(cast(PublicResponse, response), 201)

    assert str(failure.value) == PREFIX + "（问答失败分类：unclassified）"


def test_question_409_does_not_inspect_unconsumed_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    route = QUESTIONS + "/stream"
    response = httpx.Response(409, request=httpx.Request("POST", route), stream=httpx.ByteStream(b"opaque"))
    decoder = Mock(side_effect=AssertionError("an unread stream must not be inspected"))
    monkeypatch.setattr(response, "json", decoder)

    with pytest.raises(AssertionError) as failure:
        assert_status(response, 200)

    assert str(failure.value) == f"POST {route} 返回 409，预期 (200,)（问答失败分类：unclassified）"
    decoder.assert_not_called()
    assert not response.is_stream_consumed


@pytest.mark.parametrize(
    ("method", "path", "status"), [
        ("GET", QUESTIONS, 409),
        ("POST", QUESTIONS + "/history", 409),
        ("POST", "/api/v1/ingestion/uploads", 409),
        ("POST", QUESTIONS, 503),
    ],
)
def test_unrelated_failures_keep_the_original_message(
    method: str, path: str, status: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(status, request=httpx.Request(method, path), json={"detail": "opaque"})
    decoder = Mock()
    monkeypatch.setattr(response, "json", decoder)
    with pytest.raises(AssertionError) as failure:
        assert_status(response, 201)
    assert str(failure.value) == f"{method} {path} 返回 {status}，预期 (201,)"
    decoder.assert_not_called()


def test_expected_question_409_does_not_inspect_the_response(monkeypatch: pytest.MonkeyPatch) -> None:
    response = httpx.Response(409, request=httpx.Request("POST", QUESTIONS), json={"detail": "opaque"})
    decoder = Mock()
    monkeypatch.setattr(response, "json", decoder)
    assert_status(response, 201, 409)
    decoder.assert_not_called()


def test_response_without_request_still_reports_the_status_failure() -> None:
    with pytest.raises(AssertionError, match=r"返回 409，预期 \(201,\)"):
        assert_status(httpx.Response(409), 201)
