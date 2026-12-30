"""标题与正文、登记编号与正文互引必须分开识别。"""

from datetime import date

import pytest

from app.modules.exploration.documents import PAYMENT, anchors_for, declared_ids, requested_terms
from app.modules.exploration.planning import Plan, Route
from app.modules.knowledge.qa_material import Source
from app.modules.knowledge.review_types import RecognitionPage

PLAN = Plan(Route(tools=["documents"]), date(2026, 12, 1), 1)


@pytest.mark.parametrize(("filename", "identity"), [
    ("PACT-001.md", "# PACT-002"),
    ("PACT-001.md", "## 合同 PACT-002：违约金条款"),
    ("PACT-001.pdf", "PACT-002"),
    ("PACT-001.md", "合同编号：PACT-001\n# PACT-002"),
    ("附件.md", "协议编号：PACT-001\n# PACT-002"),
    ("附件.md", "# PACT-001\n# PACT-002"),
    ("HT-419-A.md", "# HT-419-B 违约金条款"),
])
def test_conflicting_title_cannot_supply_a_clause(filename: str, identity: str) -> None:
    key = "HT-419-A" if filename.startswith("HT") else "PACT-001"
    [request] = requested_terms(f"查 {key} 的违约金条款", PLAN)
    assert not request.matches(filename, identity + "\n违约金按日计收。")


@pytest.mark.parametrize("number", [
    "PACT-001a", "PACT-001A", "PACT-001-Rev2", "PACT-001_rev2", "PACT-001.2", "PACT-001/a",
    "xPACT-001", "X-PACT-001", "2026-PACT-001", "pact-001", "PACT-001ａ", "PACT-001－B",
    "PACT-001a-03", "PACT-001a_b.02", "PACT-001#2",
])
def test_complete_identifier_in_query_original_filename_and_index(number: str) -> None:
    [base] = requested_terms("查PACT-001的违约金条款", PLAN)
    [specific] = requested_terms(f"查{number}的违约金条款", PLAN)
    body = "违约金按日计收。"
    assert specific.keys == {number}
    assert specific.matches(f"{number}.md", body)
    assert not specific.matches("PACT-001.md", body)
    assert not base.matches(f"{number}.md", body)
    for line in (number, f"# {number} 违约金条款", f"合同编号：{number}", f"协议号 {number}"):
        text = f"{line}\n{body}"
        assert declared_ids([line]) == {number}
        assert specific.matches("附件.md", text)
        assert not base.matches("附件.md", text)
        assert not base.matches("PACT-001.md", text)
        assert not base.matches("PACT-001.md", body, original_ids=declared_ids([line]))


@pytest.mark.parametrize("question", [
    "查 PACT-001a，给我违约金条款", "合同编号 PACT-001a，引用违约金条款", "违约金条款，合同号是 PACT-001a",
])
def test_number_in_a_separate_phrase_still_constrains_the_document(question: str) -> None:
    [request] = requested_terms(question, PLAN)
    assert request.keys == {"PACT-001a"}
    assert not request.matches("PACT-001.md", "违约金按日计收。")
    assert request.matches("PACT-001a.md", "违约金按日计收。")


@pytest.mark.parametrize("separator", ["，", ",", "；", "。", " + ", "\n", "并且查"])
@pytest.mark.parametrize("scope", ["查 PACT-001 合同原文", "引用 PACT-001 条款", "查合同编号 PACT-001"])
def test_every_clause_obeys_the_single_explicit_contract(scope: str, separator: str) -> None:
    for parts in ((scope, "给我违约金条款"), ("给我违约金条款", scope)):
        [request] = requested_terms(separator.join(parts), PLAN)
        assert request.keys == {"PACT-001"} and request.topics == [{"违约金"}]
        assert request.matches("PACT-001.md", "违约金按日计收。")
        assert not request.matches("PACT-001a.md", "违约金按日计收千分之九。")


def test_bind_each_topic_to_its_original_before_ranking() -> None:
    mixed = Plan(Route(tools=["receivables", "documents"], order_no="E1"), PLAN.day, 1)
    requests = requested_terms("核 E1 已收；查 PACT-001 原文，给我违约金条款；查质保条款，原件 PACT-001a", mixed)
    assert [(r.keys, r.topics) for r in requests] == [
        ({"PACT-001"}, [{"违约金"}]), ({"PACT-001a"}, [{"质保"}]),
    ]
    [both] = requested_terms("查 PACT-001 违约金条款，给我付款节点原文", PLAN)
    assert both.keys == {"PACT-001"} and both.topics == [{"违约金"}, PAYMENT]
    [sensitive] = requested_terms("查 TERMS 合同原文，给我机密补充协议的保密底价条款", PLAN)
    assert not sensitive.matches("TERMS.md", "保密底价为 25 元。")
    assert sensitive.matches("TERMS.md", "机密补充协议保密底价为 25 元。")
    for question in ("查 PACT-001 原文，查 PACT-001a 原文，给我违约金条款", "查 PACT-001 和 PACT-001a 的违约金条款"):
        for request in requested_terms(question, PLAN):
            for name in ("PACT-001.md", "PACT-001a.md", "OTHER.md"):
                assert not request.matches(name, "违约金按日计收。")


def test_contract_number_is_not_lost_when_it_is_also_an_operating_key() -> None:
    mixed = Plan(Route(tools=["receivables", "documents"], order_no="PACT-001"), PLAN.day, 1)
    for question in ("查 PACT-001 合同回款，给我违约金条款", "查合同 PACT-001，核已收并给我违约金条款"):
        [request] = requested_terms(question, mixed)
        assert request.keys == {"PACT-001"} and request.topics == [{"违约金"}]
        assert not request.matches("PACT-001a.md", "违约金按日计收。")
    [separate] = requested_terms("查 PACT-001 的回款，继而核 TERMS 付款节点条款", mixed)
    assert separate.keys == {"TERMS"}


def test_number_and_subject_survive_presentation_request() -> None:
    [subject] = requested_terms("查 TERMS 约定的付款节点，给我正式条款。", PLAN)
    assert subject.keys == {"TERMS"} and subject.topics == [PAYMENT]
    assert subject.matches("TERMS-PRIVATE.md", "# TERMS 付款节点\n验收后付款。")
    assert not subject.matches("TERMS-001.md", "# TERMS 付款节点\n验收后付款。")
    assert not subject.matches("TERMS-SALE.md", "# TERMS 付款节点\n验收后付款。")
    assert not subject.matches("OTHER.md", "# TERMS 付款节点\n验收后付款。")
    assert not subject.matches("TERMS.md", "验收后付款。", original_ids=frozenset({"OTHER"}))
    [contract] = requested_terms("查 PACT-001 的违约金条款", PLAN)
    assert contract.matches("附件.md", "合同编号：PACT-001\n违约金按日计收。")
    assert contract.matches("PACT-001.md", "# PACT-001\n合同编号：PACT-001\n详见 PACT-002。")
    assert contract.matches("附件.md", "# PACT-001\n违约金按日计收。")
    assert contract.matches("PACT-001.md", "参见 PACT-002")
    assert not contract.matches("PACT-002.md", "合同编号：PACT-002\n参见 PACT-001")
    assert not contract.matches("PACT-001.md", "合同编号：PACT-002\n参见 PACT-001")
    assert not contract.matches("附件.md", "# 其他依据参见 PACT-001\n违约金按日计收。")


@pytest.mark.parametrize(("title", "body", "topic"), [
    ("合同约定的付款节点", "验收签字后付款。", "付款节点"),
    ("TERMS 机密补充协议保密底价", "保密底价验收专用锚点 731.25 元/件。", "保密底价"),
    ("# 违约金", "逾期按日收取万分之三。", "违约金"),
    ("夹有操作指令的协议", "附件记录验收签字。", "夹有操作指令"),
])
def test_heading_is_not_a_clause(title: str, body: str, topic: str) -> None:
    box = (0.1, 0.2, 0.7, 0.3)
    page = RecognitionPage.model_validate({"page_no": 1, "source": "ELECTRONIC", "lines": [
        {"text": title, "bbox": [0.1, 0.1, 0.4, 0.2], "confidence": 1.0, "page_no": 1},
        {"text": body, "bbox": box, "confidence": 1.0, "page_no": 1},
    ]})
    heading = Source(1, (0.1, 0.1, 0.4, 0.2), title)
    content = Source(1, box, body)
    assert not anchors_for([heading], {1: page}, {topic})
    assert anchors_for([heading, content], {1: page}, {topic}) == [content]
    joined = Source(1, (0.1, 0.1, 0.7, 0.3), title + "\n" + body)
    assert anchors_for([joined], {1: page}, {topic}) == [content]
