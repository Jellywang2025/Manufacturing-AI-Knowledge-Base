"""工单 #15，AC-03/04/08：通过空间问答与现有资料入口验证受控取材。"""

import re
from collections.abc import Iterator
from decimal import Decimal

import knowledge_qa_support as support
import pytest
from fastapi import FastAPI
from knowledge_qa_support import (
    ModelTraffic,
    ask,
    assert_status,
    citation_url,
    question_url,
    recognized,
    upload_original,
)
from sqlalchemy import Engine, event
from test_document_review_contract import (
    AMOUNT_LINE,
    PDF,
    PageRecognition,
    ReviewCase,
    assert_source,
    correction,
    decide,
    formal,
    recognize,
    review_items,
)
from test_knowledge_library_contract import (
    FILENAME,
    ORIGINAL,
    SPACES,
    Library,
    LibraryUsers,
    Member,
    assert_filename_only,
    assert_unavailable,
    create_space,
    dept_access,
    document_url,
    library_users,
    list_documents,
    user_access,
)
from test_system_contract import JsonObject, ObjectId, serialized

qa_library = support.qa_library
model_traffic = support.model_traffic
HANDOVER = "交接材料中写了什么？"
MARKER = "QAORIGN"
VECTOR_DISTANCE = re.compile(r"<=>|<->|<#>|<\+>|(?:cosine|l2|l1)_distance\s*\(", re.IGNORECASE)


@pytest.fixture
def qa_review_case(qa_library: Library, model_traffic: ModelTraffic) -> ReviewCase:
    users = library_users(qa_library)
    original = PDF.read_bytes()
    provider = PageRecognition(original)
    app = users.client.app
    assert isinstance(app, FastAPI)
    app.state.ocr_provider = provider
    reviewer = Member(users.admin_id, "实施经办人", users.admin)
    document = upload_original(
        users.client,
        users.admin,
        users.space_id,
        "设备交付核对样本.pdf",
        original,
        scope_type="USER",
        allow_download=False,
        user_grants=[user_access(person) for person in (reviewer, users.parent, users.child)],
    )
    return ReviewCase(
        users.client,
        users.admin,
        users.space_id,
        document,
        users.parent,
        reviewer,
        users.child,
        users.outside_space,
        provider,
    )


def change_scope(users: LibraryUsers, doc: ObjectId, scope: str, **grants: object) -> None:
    response = users.client.put(
        document_url(doc, "acl"), headers=users.admin, json={"scope_type": scope, **grants}
    )
    assert_status(response, 204)


def handover_pdf(marker: str) -> bytes:
    assert len(marker) == len("HN-2407")
    # 原字节宽度不变，沿用已有有效 PDF 及其交叉引用表。
    return ORIGINAL.replace(b"HN-2407", marker.encode("ascii"))


def assert_no_qa_material(record: JsonObject, *secrets: str) -> None:
    assert record["citations"] == []
    assert all(secret not in serialized(record) for secret in secrets)


def plan_nodes(node: JsonObject) -> Iterator[JsonObject]:
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


def assert_filtered_ranking(plan: JsonObject) -> None:
    nodes = list(plan_nodes(plan))
    ctes = {node.get("Subplan Name"): node for node in nodes if node.get("Subplan Name")}
    rankings = [
        node
        for node in nodes
        if VECTOR_DISTANCE.search(serialized([node.get("Sort Key"), node.get("Order By")]))
    ]
    assert rankings, "实际 PostgreSQL 计划须执行向量排序，而非由应用端事后排序"
    for ranking in rankings:
        inputs = list(plan_nodes(ranking))
        for node in list(inputs):
            if node.get("CTE Name"):
                eligible = ctes.get(f"CTE {node['CTE Name']}")
                if eligible:
                    inputs.extend(plan_nodes(eligible))
        relations = {item.get("Relation Name") for item in inputs}
        assert {"kb_document", "kb_document_acl", "kb_space_member"} <= relations, (
            "权限筛选所用的资料、空间成员及个人授权表须处于向量排序的输入计划内"
        )


def test_ac03_same_document_following_four_current_scopes_and_original_protection(
    qa_library: Library, model_traffic: ModelTraffic
) -> None:
    users = library_users(qa_library)
    client = users.client
    filename = FILENAME
    doc = upload_original(
        client,
        users.secretary.auth,
        users.space_id,
        filename,
        handover_pdf(MARKER),
        scope_type="COMBINED",
        allow_download=False,
        department_grants=[dept_access(users, include_children=True)],
        user_grants=[
            user_access(users.secretary, "DISCOVER"),
            user_access(users.child, "DISCOVER"),
        ],
    )
    ready = recognized(client, users.parent.auth, doc)
    assert MARKER in serialized(ready)
    model_traffic.answer = f"交接原件包含识别标记 {MARKER}。[1]"
    for employee in (users.secretary, users.child):
        assert_filename_only(users, employee, doc)
    assert filename not in serialized(list_documents(users, users.colleague))
    assert_unavailable(users, users.colleague, doc)

    cases: list[tuple[str, dict[str, object], tuple[Member, ...]]] = [
        ("COMBINED", {}, (users.parent,)),
        ("COMPANY", {}, (users.parent, users.child, users.secretary, users.colleague)),
        (
            "DEPT",
            {"department_grants": [dept_access(users, include_children=False)]},
            (users.parent,),
        ),
        ("USER", {"user_grants": [user_access(users.secretary)]}, (users.secretary,)),
    ]
    initial: JsonObject | None = None
    for scope, grants, allowed in cases:
        if scope != "COMBINED":
            change_scope(users, doc, scope, **grants)
        previews = []
        for employee in (users.parent, users.child, users.secretary, users.colleague):
            model_traffic.prompts.clear()
            record = ask(client, employee.auth, users.space_id, HANDOVER)
            if employee not in allowed:
                assert_no_qa_material(record, MARKER, filename)
                assert all(MARKER not in prompt for prompt in model_traffic.prompts)
                continue
            assert any(MARKER in prompt for prompt in model_traffic.prompts)
            assert MARKER in record["answer"]
            assert {source["document_id"] for source in record["citations"]} == {doc}
            assert MARKER in serialized(record["citations"])
            citation = client.get(
                citation_url(users.space_id, record, record["citations"][0]), headers=employee.auth
            )
            assert_status(citation, 200)
            assert citation.json()["preview_url"] == document_url(doc, "preview") + "?page=1"
            preview = client.get(
                citation.json()["preview_url"], headers=employee.auth, follow_redirects=False
            )
            assert_status(preview, 200)
            assert preview.headers["content-type"].startswith("image/png")
            assert "no-store" in preview.headers["cache-control"]
            assert "location" not in preview.headers
            previews.append(preview.content)
            download = client.get(
                document_url(doc, "download"), headers=employee.auth, follow_redirects=False
            )
            assert_status(download, 403, 404)
            assert "location" not in download.headers
            if scope == "COMBINED":
                initial = record
        if scope == "COMPANY":
            assert len(set(previews)) == len(allowed), "同一引用的在线原文必须按当前读者加水印"

    assert initial is not None
    paths = (
        question_url(users.space_id, initial),
        citation_url(users.space_id, initial, initial["citations"][0]),
    )
    for employee in (users.parent, users.secretary, users.outside_space):
        for path in paths:
            response = client.get(path, headers=employee.auth)
            assert_status(response, 200, 403, 404)
            assert MARKER not in response.text
            assert "location" not in response.headers
    absent_space = client.post(
        f"{SPACES}/{users.space_id}/questions",
        headers=users.outside_space.auth,
        json={"question": HANDOVER},
    )
    assert_status(absent_space, 403, 404)


def test_ac03_ac04_actual_pgvector_search_filters_candidates_before_ranking(
    qa_library: Library, model_traffic: ModelTraffic
) -> None:
    users = library_users(qa_library)
    client = users.client
    another_space = create_space(client, users.admin, "另一个主题", [users.parent])
    # 查询向量 (1, 0)。不合资格对照的距离为零，两份合资格材料的距离依次增大。
    model_traffic.angles.update({"QAALPHA": (0.8, 0.6), "QABRAVO": (0.6, 0.8)})
    sources = {
        "QAALPHA": {"scope_type": "COMPANY"},
        "QABRAVO": {"scope_type": "COMPANY"},
        "QAEXCLD": {
            "scope_type": "COMBINED",
            "department_grants": [dept_access(users, include_children=True)],
            "user_grants": [user_access(users.parent, "DENY"), user_access(users.child)],
        },
        "QANOVER": {"scope_type": "COMPANY", "version": None},
        "QANOSTA": {"scope_type": "COMPANY", "status": "UNKNOWN"},
        "QANONEA": {"scope_type": "UNSET"},
        "QAOTHER": {"scope_type": "COMPANY"},
    }
    docs = {}
    for marker, metadata in sources.items():
        doc = upload_original(
            client,
            users.admin,
            another_space if marker == "QAOTHER" else users.space_id,
            f"交接-{marker}.pdf",
            handover_pdf(marker),
            **metadata,
        )
        docs[marker] = doc
        if marker != "QANONEA":
            reader = users.child if marker == "QAEXCLD" else users.parent
            assert marker in serialized(recognized(client, reader.auth, doc))
    for marker in ("QANOVER", "QANOSTA"):
        response = client.get(document_url(docs[marker]), headers=users.parent.auth)
        assert_status(response, 200)
        assert response.json()["excluded_from_formal_qa"] is True
        assert_status(
            client.get(document_url(docs[marker], "preview"), headers=users.parent.auth), 200
        )
    assert "QANONEA" not in serialized(list_documents(users, users.parent))
    assert_unavailable(users, users.parent, docs["QANONEA"])

    vector_queries: list[tuple[str, JsonObject]] = []

    def observe(conn, cursor, statement, parameters, _context, _executemany):
        if (
            conn.dialect.name == "postgresql"
            and VECTOR_DISTANCE.search(statement)
            and re.match(r"\s*(SELECT|WITH)\b", statement, re.IGNORECASE)
        ):
            assert conn.in_transaction()
            # 在本次连接的同一事务中查看实际排序语句的计划，不读取或改写业务游标。
            with cursor.connection.cursor() as diagnostic:
                diagnostic.execute("EXPLAIN (VERBOSE, FORMAT JSON) " + statement, parameters)
                vector_queries.append((statement.lower(), diagnostic.fetchone()[0][0]["Plan"]))

    event.listen(Engine, "after_cursor_execute", observe)
    try:
        record = ask(client, users.parent.auth, users.space_id, HANDOVER)
    finally:
        event.remove(Engine, "after_cursor_execute", observe)
    assert vector_queries, "问答必须实际执行 PostgreSQL 向量相关性查询"
    for statement, plan in vector_queries:
        assert all(
            re.search(r"\b" + field + r"\b", statement)
            for field in ("kb_document", "kb_space_member", "kb_document_acl", "version", "status")
        ), "同一排序语句须使用当前空间、个人授权及正式资格条件"
        assert_filtered_ranking(plan)
    assert {source["document_id"] for source in record["citations"]} == {
        docs["QAALPHA"],
        docs["QABRAVO"],
    }
    assert model_traffic.prompts
    for marker in ("QAALPHA", "QABRAVO", "QAEXCLD"):
        assert any(marker in chunk for chunk in model_traffic.embedded), (
            "两个可读候选和对其他人员开放的高相似度排除对照都应真实向量化"
        )
    prompt = model_traffic.prompts[-1]
    assert 0 <= prompt.find("QAALPHA") < prompt.find("QABRAVO")
    for marker in set(sources) - {"QAALPHA", "QABRAVO"}:
        assert marker not in serialized(record)
        assert all(marker not in item for item in model_traffic.prompts)


def test_ac08_corrected_old_answer_and_citation_follow_current_access(
    qa_review_case: ReviewCase, model_traffic: ModelTraffic
) -> None:
    case = qa_review_case
    client, auth = case.client, case.reader.auth
    recognize(case)
    before = formal(case)["contract_total"]
    assert Decimal(str(before["value"])) == 780000
    assert_source(before["evidence"], 2, AMOUNT_LINE)

    question = "这份合同的总金额和预付款是多少？"
    model_traffic.answer = "合同总金额为78万元，预付款为15.6万元。[1][2][3]"
    old = ask(client, auth, case.space_id, question)
    assert "78万元" in old["answer"]
    assert re.search(r"780000|78\s*万", model_traffic.prompts[-1])
    old_citation = next(item for item in old["citations"] if item["evidence_id"] == before["id"])
    assert old_citation["document_id"] == case.document_id
    old_link = citation_url(case.space_id, old, old_citation)
    old_history = question_url(case.space_id, old)

    assert_status(decide(case, correction(review_items(case))), 204)
    current = formal(case)
    total, payment = current["contract_total"], current["advance_payment"]
    assert Decimal(str(total["value"])) == 180000
    assert Decimal(str(current["advance_rate"]["value"])) == Decimal("0.30")
    assert Decimal(str(payment["value"])) == 54000
    logs = case.get("calibration-logs", case.reader)
    assert isinstance(logs, list)
    by_field = {entry["field"]: entry for entry in logs}
    assert Decimal(str(by_field["contract_total"]["old_value"])) == 780000
    assert Decimal(str(by_field["contract_total"]["new_value"])) == 180000
    assert by_field["contract_total"]["actor_id"] == case.reviewer.id
    assert by_field["advance_payment"]["actor_kind"] == "SYSTEM"
    assert Decimal(str(by_field["advance_payment"]["new_value"])) == 54000

    model_traffic.prompts.clear()
    model_traffic.answer = "合同总金额为18万元，按30%计算预付款为5.4万元。[1][2][3]"
    new = ask(client, auth, case.space_id, question)
    assert new["id"] != old["id"]
    assert "18万元" in new["answer"] and "5.4万元" in new["answer"]
    assert {total["id"], payment["id"]} <= {item["evidence_id"] for item in new["citations"]}
    assert before["id"] not in {item["evidence_id"] for item in new["citations"]}
    prompt = model_traffic.prompts[-1]
    for amount in (r"180000|18\s*万", r"54000|5\.4\s*万"):
        assert re.search(amount, prompt)
    assert not re.search(r"(?<!\d)780000|78\s*万元", prompt), "新回答不应把更正前原读值送入生成依据"

    history = client.get(old_history, headers=auth)
    assert_status(history, 200)
    historic = history.json()
    assert historic["answer"] == old["answer"]
    updated = next(item for item in historic["citations"] if item["id"] == old_citation["id"])
    assert updated["corrected"] is True
    assert Decimal(str(updated["replacement"]["value"])) == 180000

    response = client.get(old_link, headers=auth)
    assert_status(response, 200)
    citation = response.json()
    assert citation["corrected"] is True
    assert citation["page_no"] == 2
    assert citation["bbox"] == pytest.approx(AMOUNT_LINE["bbox"], abs=0.005)
    assert citation["evidence_id"] == before["id"]
    assert citation["replacement"]["id"] == total["id"]
    assert Decimal(str(citation["replacement"]["value"])) == 180000
    assert citation["preview_url"] == case.url("preview?page=2")
    page = client.get(citation["preview_url"], headers=auth, follow_redirects=False)
    assert_status(page, 200)
    assert page.headers["content-type"].startswith("image/png")
    assert page.headers["x-page-count"] == "3"
    old_fact = client.get(case.url(f"formal-evidence/{before['id']}"), headers=auth)
    assert_status(old_fact, 200)
    assert_source(old_fact.json()["evidence"], 2, AMOUNT_LINE)
    assert old_fact.json()["replacement"]["id"] == total["id"]
    assert any(
        source["page_no"] == 2 and source["bbox"] == pytest.approx(AMOUNT_LINE["bbox"], abs=0.005)
        for source in total["evidence"]
    )

    assert_status(
        client.put(
            case.url("acl"),
            headers=case.admin,
            json={
                "scope_type": "USER",
                "user_grants": [
                    user_access(case.reviewer),
                    user_access(case.uploader),
                    user_access(case.reader, "DISCOVER"),
                ],
            },
        ),
        204,
    )
    for path in (
        old_history,
        question_url(case.space_id, new),
        f"{SPACES}/{case.space_id}/questions",
    ):
        response = client.get(path, headers=auth)
        assert_status(response, 200, 403, 404)
        assert not re.search(r"78万元|18万元|15\.6万元|5\.4万元|780000|180000|54000", response.text)
    for path in (
        old_link,
        citation["preview_url"],
        case.url("calibration-logs"),
        case.url(f"formal-evidence/{before['id']}"),
    ):
        response = client.get(path, headers=auth, follow_redirects=False)
        assert_status(response, 403, 404)
        assert "location" not in response.headers
        assert not re.search(r"78万元|18万元|780000|180000", response.text)
