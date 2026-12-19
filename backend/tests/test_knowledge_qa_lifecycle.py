"""覆盖问答等待期间的撤权及转存中断后的重试。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import httpx
import knowledge_qa_support as support
import pytest
import test_knowledge_qa_contract as qa_contract
from fastapi import FastAPI
from knowledge_qa_support import ModelTraffic, ask, citation_url, question_url, recognized
from pydantic import SecretStr
from test_contract_link_transfer_contract import (
    CUSTOMER,
    contract_pdf,
    contract_records,
    linked_document,
)
from test_document_review_contract import (
    AMOUNT,
    COVER,
    STAMPED,
    ReviewCase,
    correction,
    decide,
    line,
    recognize,
    review_items,
)
from test_fde_checklist_contract import ATTACHMENTS, CHECKLISTS, ITEMS, get_json
from test_knowledge_library_contract import (
    ORIGINAL,
    SPACES,
    Library,
    document_url,
    library_users,
    user_access,
)
from test_system_contract import assert_status, serialized

from app.modules.knowledge.models import Document, Status
from tests.test_ontology_mapping_contract import activate, land_sheet, landed_mapping

qa_library = support.qa_library
model_traffic = support.model_traffic
qa_review_case = qa_contract.qa_review_case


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
    app = client.app
    assert isinstance(app, FastAPI)
    gateway = app.state.model_gateway
    key = uuid4().hex
    default = gateway.default.model_copy(update={"api_key": SecretStr(key)})
    with monkeypatch.context() as upstream:
        upstream.setattr(gateway, "default", default)
        upstream.setattr(model_traffic, "answer", f"上游故障回显 {key}")
        echoed = client.post(
            f"{SPACES}/{users.space_id}/questions", headers=reader.auth, json={"question": question}
        )
        assert_status(echoed, 503)
        assert key not in echoed.text
    history = f"{SPACES}/{users.space_id}/questions"
    acl = document_url(document, "acl")
    restricted = {"scope_type": "USER", "user_grants": [user_access(users.child)]}
    assembled, send = Event(), Event()
    gateway_answer = gateway.answer

    def before_send(*args, **kwargs):
        assembled.set()
        assert send.wait(15)
        return gateway_answer(*args, **kwargs)

    preceding_prompts = len(model_traffic.prompts)
    with monkeypatch.context() as timing, ThreadPoolExecutor(max_workers=1) as workers:
        timing.setattr(gateway, "answer", before_send)
        unsent = workers.submit(
            client.post, history, headers=reader.auth, json={"question": question}
        )
        try:
            assert assembled.wait(15)
            assert_status(client.put(acl, headers=users.admin, json=restricted), 204)
        finally:
            send.set()
        assert_status(unsent.result(15), 404, 409)
    assert len(model_traffic.prompts) == preceding_prompts
    assert_status(client.put(acl, headers=users.admin, json={"scope_type": "COMPANY"}), 204)

    ready, resume = Event(), Event()
    respond = model_traffic.respond

    def delayed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            ready.set()
            assert resume.wait(15)
        return respond(request)

    monkeypatch.setattr(model_traffic, "respond", delayed)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(
            client.post, history, headers=reader.auth, json={"question": question}
        )
        try:
            assert ready.wait(15)
            assert_status(
                client.put(
                    acl,
                    headers=users.admin,
                    json=restricted,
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
    with app.state.session_factory.begin() as db:
        db.get_one(Document, document).status = Status.UNKNOWN
    assert_status(client.get(document_url(document, "preview"), headers=reader.auth), 200)
    assert_status(client.get(question_url(users.space_id, first), headers=reader.auth), 404)
    assert client.get(history, headers=reader.auth).json() == []


def test_qa_mixed_document_uses_clear_text_and_formal_facts_without_pending_raw_values(
    qa_review_case: ReviewCase, model_traffic: ModelTraffic, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = qa_review_case
    original_provider = case.recognition.recognize_page
    paraphrase = "合同汇总：人民币 780,000.00"
    fullwidth = "合同汇总折合人民币780，000.00元"
    qualified_current = "合同总金额为人民币780000元（含上一份合同转入款项）"
    wan = "合同汇总折合 78万元"
    notice = "门禁卡押金为50元，交回时退还"
    unrelated = "合同履约保证金金额为人民币780000元"
    adjacent = "运输保费另付人民币780000元"
    old_rate = "首付占比为20.00％"
    historical = "已结清的2024年旧合同总金额为人民币780000元"
    tail = "长行末尾另有交接注意事项"

    def reads_duplicate_amount(original: bytes, page_no: int, *, engine: str):
        recognized_lines = original_provider(original, page_no, engine=engine)
        if page_no == 3 and engine == "LOCAL_CPU":
            recognized_lines.extend(
                [
                    line(f"{paraphrase}；{fullwidth}；{qualified_current}", 48, 130),
                    line(wan, 48, 662),
                    line(notice, 48, 732),
                    line(f"{unrelated}；{historical}", 48, 585),
                    line(f"{wan}，{adjacent}", 48, 699),
                    line(old_rate, 48, 230),
                    line("交接说明" + "文" * 1200 + tail, 48, 768),
                ]
            )
        return recognized_lines

    monkeypatch.setattr(case.recognition, "recognize_page", reads_duplicate_amount)
    recognize(case)
    answer = ask(case.client, case.reader.auth, case.space_id, "原件封面与交接条款写了什么？")
    assert any(
        source["page_no"] == 1 and COVER in source["excerpt"] for source in answer["citations"]
    )
    assert COVER in model_traffic.prompts[-1]
    assert notice in model_traffic.prompts[-1]
    assert tail in model_traffic.prompts[-1]
    assert STAMPED not in model_traffic.prompts[-1]
    assert STAMPED not in serialized(answer)
    assert any(source["evidence_id"] is not None for source in answer["citations"])
    assert_status(decide(case, correction(review_items(case))), 204)
    ask(case.client, case.reader.auth, case.space_id, "合同总金额是多少？")
    assert "180000" in model_traffic.prompts[-1]
    assert "合同总金额 780000" not in model_traffic.prompts[-1]
    assert paraphrase not in model_traffic.prompts[-1]
    assert fullwidth not in model_traffic.prompts[-1]
    assert qualified_current not in model_traffic.prompts[-1]
    assert wan not in model_traffic.prompts[-1]
    assert unrelated in model_traffic.prompts[-1]
    assert adjacent in model_traffic.prompts[-1]
    assert historical in model_traffic.prompts[-1]
    assert old_rate not in model_traffic.prompts[-1]


def test_pending_clause_does_not_hide_independent_text_in_same_original_box(
    qa_review_case: ReviewCase, model_traffic: ModelTraffic, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = qa_review_case
    original_provider = case.recognition.recognize_page
    pending = "合同总价：5000元"
    continuation = "暂按人民币5000元（含税）计列"
    uppercase = "暂按人民币伍仟元整计列"
    payable = "暂按人民币5000元计入本期应付款"
    other = "人民币5000元支付运输保费"
    delivery = "2027年1月18日交货"

    def reads_a_combined_source(original: bytes, page_no: int, *, engine: str):
        original_lines = original_provider(original, page_no, engine=engine)
        if page_no != 2 or engine != "LOCAL_CPU":
            return original_lines
        return [
            line(
                f"{pending}，{continuation}，{uppercase}，{payable}，{other}。{delivery}。", 48, 478
            )
            if entry["text"] == AMOUNT
            else entry
            for entry in original_lines
        ]

    monkeypatch.setattr(case.recognition, "recognize_page", reads_a_combined_source)
    recognize(case)
    row = review_items(case)["contract_total"]
    if row["status"] != "PENDING":
        assert_status(decide(case, [{"item_id": row["id"], "action": "KEEP_PENDING"}]), 204)
    answer = ask(case.client, case.reader.auth, case.space_id, "这份资料写了哪些交付约定？")
    assert pending not in serialized(answer)
    assert pending not in model_traffic.prompts[-1]
    assert continuation not in model_traffic.prompts[-1]
    assert uppercase not in model_traffic.prompts[-1]
    assert payable not in model_traffic.prompts[-1]
    assert other in model_traffic.prompts[-1]
    # 同框运输保费是独立条款。扫描交货日期仍需核准才能进入取材。
    unverified_values = (delivery.removesuffix("交货"), "2027-01-18")
    for unverified in unverified_values:
        assert unverified not in model_traffic.prompts[-1]
        assert unverified not in serialized(answer)

    recognized = case.get("recognition", case.reader)
    assert isinstance(recognized, dict)
    scan_page = next(page for page in recognized["pages"] if page["page_no"] == 2)
    source = next(item for item in scan_page["lines"] if delivery in item["text"])
    assert other in source["text"] and len(source["bbox"]) == 4
    preview = case.client.get(case.url("preview?page=2"), headers=case.reader.auth)
    assert preview.status_code == 200
    evidence = case.get("formal-evidence", case.reader)
    assert isinstance(evidence, list)
    assert all(item["value"] not in unverified_values for item in evidence)
    approved = next(item for item in evidence if item["field"] == "delivery_date")
    assert approved["value"] in model_traffic.prompts[-1]
    assert any(citation["evidence_id"] == approved["id"] for citation in answer["citations"])


def test_contract_record_outside_enabled_mapping_path_is_unavailable(
    qa_library: Library, model_traffic: ModelTraffic
) -> None:
    users = library_users(qa_library)
    client, admin = users.client, users.admin
    draft = landed_mapping(client, admin, merged=False)
    land_sheet(
        client,
        admin,
        "contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"],
        [("HT-INACTIVE", "C-01", "framework", "2026-05-01", 700)],
    )
    activate(client, admin, draft)
    document = support.upload_original(
        client,
        admin,
        users.space_id,
        "明确客户的合同.pdf",
        contract_pdf("HT-INACTIVE", CUSTOMER),
        scope_type="USER",
        user_grants=[{"user_id": users.admin_id, "access": "READ"}],
    )
    recognized(client, admin, document)
    assert contract_records(client, admin, "HT-INACTIVE") == []
    assert linked_document(client, admin, document)["status"] == "NEEDS_REVIEW"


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
