"""覆盖问答等待期间的撤权及转存中断后的重试。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import knowledge_qa_support as support
import pytest
from fastapi import FastAPI
from knowledge_qa_support import ModelTraffic, ask, citation_url, question_url, recognized
from test_fde_checklist_contract import ATTACHMENTS, CHECKLISTS, ITEMS, get_json
from test_knowledge_library_contract import (
    ORIGINAL,
    SPACES,
    Library,
    document_url,
    library_users,
    user_access,
)
from test_system_contract import assert_status

from app.modules.knowledge.models import Document, Status

qa_library = support.qa_library
model_traffic = support.model_traffic


def test_qa_withdraws_multi_source_reply_and_discards_answer_during_model_wait(
    qa_library: Library, model_traffic: ModelTraffic, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = library_users(qa_library)
    client, reader = users.client, users.parent
    question = "交接材料里有什么？"
    for marker in ("QAOPEN1", "QAOPEN2"):
        document = support.upload_original(
            client,
            users.admin,
            users.space_id,
            f"{marker}.pdf",
            ORIGINAL.replace(b"HN-2407", marker.encode()),
            scope_type="COMPANY",
        )
        recognized(client, reader.auth, document)
    model_traffic.answer = "QAOPEN1 和 QAOPEN2 都存在。"
    first = ask(client, reader.auth, users.space_id, question)
    assert len(first["citations"]) == 2
    ready, resume = Event(), Event()
    respond = model_traffic.respond

    def delayed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            ready.set()
            assert resume.wait(15)
        return respond(request)

    monkeypatch.setattr(model_traffic, "respond", delayed)
    history = f"{SPACES}/{users.space_id}/questions"
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(
            client.post, history, headers=reader.auth, json={"question": question}
        )
        try:
            assert ready.wait(15)
            assert_status(
                client.put(
                    document_url(document, "acl"),
                    headers=users.admin,
                    json={"scope_type": "USER", "user_grants": [user_access(users.child)]},
                ),
                204,
            )
        finally:
            resume.set()
        canceled = pending.result(15)
    assert_status(canceled, 404, 409)
    assert "QAOPEN" not in canceled.text
    assert_status(client.get(question_url(users.space_id, first), headers=reader.auth), 404)
    for source in first["citations"]:
        assert_status(
            client.get(citation_url(users.space_id, first, source), headers=reader.auth), 404
        )
    assert client.get(history, headers=reader.auth).json() == []

    # 状态变更时，当前阅读者仍可打开授权原页，历史问答继续排除该来源。
    assert_status(
        client.put(
            document_url(document, "acl"), headers=users.admin, json={"scope_type": "COMPANY"}
        ),
        204,
    )
    assert_status(client.get(question_url(users.space_id, first), headers=reader.auth), 200)
    app = client.app
    assert isinstance(app, FastAPI)
    with app.state.session_factory.begin() as db:
        db.get_one(Document, document).status = Status.UNKNOWN
    assert_status(client.get(document_url(document, "preview"), headers=reader.auth), 200)
    assert_status(client.get(question_url(users.space_id, first), headers=reader.auth), 404)
    assert client.get(history, headers=reader.auth).json() == []


def test_ac06_transfer_retry_after_storage_failure_only_publishes_one_document(
    qa_library: Library, model_traffic: ModelTraffic, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = library_users(qa_library)
    client = users.client
    item = get_json(client, users.admin, CHECKLISTS)["items"][0]["id"]
    uploaded = client.post(
        f"{ITEMS}/{item}/attachments",
        headers=users.admin,
        files={"file": ("资料.pdf", ORIGINAL, "application/pdf")},
    )
    assert_status(uploaded, 201)
    app = client.app
    assert isinstance(app, FastAPI)
    storage = app.state.storage_provider
    put = storage.put

    def fail_after_put(namespace, *args, **kwargs):
        key = put(namespace, *args, **kwargs)
        if namespace == "enterprise-docs":
            raise OSError("测试存储确认超时")
        return key

    endpoint = f"{ATTACHMENTS}/{uploaded.json()['id']}/transfer"
    form = {
        "space_id": users.space_id,
        "scope_type": "COMPANY",
        "version": "已签署",
        "status": "ACTIVE",
        "allow_download": False,
    }
    with monkeypatch.context() as fault:
        fault.setattr(storage, "put", fail_after_put)
        response = client.post(endpoint, headers=users.admin, json=form)
        assert_status(response, 503)
    listing = f"{SPACES}/{users.space_id}/documents"
    assert client.get(listing, headers=users.parent.auth).json() == []

    with ThreadPoolExecutor(max_workers=2) as workers:
        responses = [
            workers.submit(client.post, endpoint, headers=users.admin, json=form) for _ in range(2)
        ]
        done = [future.result(15) for future in responses]
    for response in done:
        assert_status(response, 201)
    assert done[0].json() == done[1].json()
    assert {row["id"] for row in client.get(listing, headers=users.parent.auth).json()} == {
        done[0].json()["id"]
    }
    assert_status(
        client.post(endpoint, headers=users.admin, json={**form, "scope_type": "UNSET"}), 409
    )
