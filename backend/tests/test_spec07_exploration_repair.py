from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.core.policy import DataScope, PermissionContext
from app.modules.exploration.planning import Route, authorize_plan, local_route
from app.modules.exploration.reads import Verified, compare_margin
from app.modules.mcp_server.enterprise_tools import list_tools, response_with_warnings
from app.modules.mcp_server.schemas import Warning
from app.spec07_ports import ExploreInput, JsonObject, MarginQuery, MarginResult

DAY = date(2026, 12, 30)
ACTOR = PermissionContext(
    11, 12, False, (13,), 14, frozenset(), DataScope.ALL,
    frozenset({"exploration:read", "exploration:draft", "analytics:overview:read",
               "analytics:metric:receivables", "knowledge:read", "margin:read"}),
    frozenset(), False, "mcp",
)


def test_evidence_reference_does_not_narrow_operating_query_to_an_order():
    form = ExploreInput(question=(
        "HX-HT001 的交付复核凭证编号 HX-RED62-REVIEW 有哪条原文依据？"
        "按当前有效口径查已确认逾期未收金额，给出回款依据和限制。"
    ))
    plan = authorize_plan(ACTOR, form, local_route(form.question, None), DAY)
    assert plan.route.order_no is None
    assert set(plan.route.tools) == {"documents", "receivables"}


def test_role_tokens_do_not_discover_member_only_commands():
    assert "draft_stop" in {tool.name for tool in list_tools(ACTOR)}
    role = replace(ACTOR, user_id=None)
    assert "explore_business" in {tool.name for tool in list_tools(role)}
    assert "draft_stop" not in {tool.name for tool in list_tools(role)}
    fde = replace(ACTOR, is_fde_admin=True, credential_type="fde_mcp")
    assert "draft_stop" not in {tool.name for tool in list_tools(fde)}


def test_followup_cannot_attest_its_own_model_supplied_order_or_region():
    prior = Route(tools=["margin"], order_no="SO-001", region="华东", basis="contract")
    form = ExploreInput(question="换开票口径")
    invalid_order = Route(tools=["margin"], order_no="SO-999", basis="invoice")
    invalid_region = Route(tools=["margin"], region="华西", basis="invoice")
    for proposal in (invalid_order, invalid_region):
        assert authorize_plan(ACTOR, form, proposal, DAY, prior=prior).restricted
    kept = authorize_plan(ACTOR, form, Route(tools=["margin"]), DAY, prior=prior)
    assert kept.route.order_no == "SO-001" and kept.route.basis == "invoice"
    command = ExploreInput(question="查 SO-001 的毛利，请起草华东重工暂停发货提案。")
    draft = authorize_plan(ACTOR, command, local_route(command.question, None), DAY)
    assert draft.route.order_no == "SO-001" and draft.draft_order is None and draft.customer == "华东重工"


def test_expense_only_changes_margin_when_included_and_all_components_reconcile():
    def value(margin, revenue, cost, expedite):
        return MarginResult(
            items=[], total=1, limit=20, offset=0, valid_count=1, missing_count=0,
            margin=Decimal(margin), margin_rate=None, evidence=[], policy_version=1,
            breakdown=[{"code": code, "value": number}
                       for code, number in (("revenue", revenue), ("cost", cost),
                                            ("expedite", expedite), ("discount", "0"))],
        )
    omitted, included = Verified(), Verified()
    query = MarginQuery(period=date(2026, 12, 1), include_expedite=False)
    compare_margin(omitted, value("80", "100", "20", "2"), value("70", "90", "20", "7"), query)
    compare_margin(included, value("78", "100", "20", "2"), value("63", "90", "20", "7"),
                   query.model_copy(update={"include_expedite": True}))
    assert omitted.notes == ["收入减少毛利 10 元。"]
    assert included.notes == ["收入减少毛利 10 元。", "加急费减少毛利 5 元。"]


def test_new_mcp_tools_preserve_existing_yellow_limits():
    warning = Warning(code="custom", message="数据缺口", limitation="已有范围")
    for tool in ("explore_business", "query_margin", "draft_stop"):
        result = response_with_warnings(tool, {"limitations": ["原有明确范围"]}, [warning])
        assert result["limitations"][0] == "原有明确范围" and len(result["limitations"]) == 2


def test_operating_clauses_keep_each_tool_scope_and_the_command_separate():
    form = ExploreInput(question=(
        "核华东本月回款，同时请起草 SO-002 暂停发货提案；"
        "请查 SO-003 的毛利，本月比上月下降多少？"
    ))
    plan = authorize_plan(ACTOR, form, local_route(form.question, None), DAY)
    steps = {step["tool"]: step for step in plan.steps()}
    assert steps["receivables"]["order_no"] is None
    assert steps["receivables"]["region"] == "华东"
    assert steps["receivables"]["period"] == "2026-12-01"
    assert steps["draft_stop"]["order_no"] == "SO-002"
    assert steps["margin"]["order_no"] == "SO-003"
    assert steps["margin"]["region"] is None
    assert steps["margin"]["period"] == "2026-12-01"
    assert steps["margin"]["comparison_period"] == "2026-11-01"


def test_member_without_original_read_cannot_discover_or_prepare_draft():
    member = replace(ACTOR, permissions=ACTOR.permissions - {"analytics:overview:read"})
    form = ExploreInput(question="请起草 SO-002 暂停发货提案")
    assert "draft_stop" not in {tool.name for tool in list_tools(member)}
    assert authorize_plan(member, form, local_route(form.question, None), DAY).restricted


def test_mixed_questions_keep_narrow_scopes_and_survive_one_denied_tool():
    form = ExploreInput(question="核对 E1 到账数，同时看华东利润")
    model = Route(tools=["receivables", "margin"], order_no="E1", region="华东")
    plan = authorize_plan(ACTOR, form, model, DAY)
    steps = {step["tool"]: step for step in plan.steps()}
    assert steps["receivables"]["order_no"] == "E1" and steps["receivables"]["region"] is None
    assert steps["margin"]["region"] == "华东" and steps["margin"]["order_no"] is None
    cash_only = replace(ACTOR, permissions=ACTOR.permissions - {"margin:read", "exploration:draft"})
    for question in ("E1 回款；查华东毛利", "E1 回款；起草 SO-002 暂停发货提案"):
        form = ExploreInput(question=question)
        plan = authorize_plan(cash_only, form, local_route(question, None), DAY)
        assert not plan.restricted and plan.route.tools == ["receivables"]
        assert plan.steps()[0]["order_no"] == "E1"


def test_unknown_intent_does_not_drop_an_explicit_filter():
    form = ExploreInput(question="请给出 E1 回款，以及华东这一项的情况")
    plan = authorize_plan(ACTOR, form, Route(tools=["receivables", "margin"], order_no="E1", region="华东"), DAY)
    assert all(step.get("order_no") or step.get("region") for step in plan.steps())
    assert "margin" not in plan.route.tools
    detached = ExploreInput(question="查回款，华东这一项的情况；再看毛利")
    unbound = authorize_plan(ACTOR, detached, Route(tools=["receivables", "margin"], region="华东"), DAY)
    assert not unbound.steps() and unbound.limitations


@pytest.mark.parametrize("tools", [["receivables", "margin"], ["receivables"]])
def test_explicit_shared_month_survives_model_omission(tools):
    form = ExploreInput(question="核对回款；看毛利，两项都只查上月")
    plan = authorize_plan(ACTOR, form, Route(tools=tools), DAY)
    assert {step["tool"]: step["period"] for step in plan.steps()} == dict.fromkeys(tools, "2026-11-01")


def test_identified_but_unselected_clause_cannot_give_another_tool_its_order():
    form = ExploreInput(question="华东回款；核对 S-81 毛利；汇报趋势")
    plan = authorize_plan(ACTOR, form, Route(tools=["receivables"]), DAY)
    assert len(plan.steps()) == 1
    assert plan.steps()[0]["region"] == "华东" and plan.steps()[0]["order_no"] is None


def test_structured_clause_citation_is_used_only_at_its_original_tool():
    from app.modules.exploration.planning import IntentClause

    form = ExploreInput(question="E1 的回款；华东这块的净贡献")
    model = Route(tools=["receivables", "margin"], intents=[
        IntentClause(tool="margin", quote="华东这块的净贡献"),
    ])
    plan = authorize_plan(ACTOR, form, model, DAY)
    assert {step["tool"]: (step["order_no"], step["region"]) for step in plan.steps()} == {
        "receivables": ("E1", None), "margin": (None, "华东"),
    }
    bad = model.model_copy(update={"intents": [IntentClause(tool="margin", quote="E1 的回款")]})
    denied = authorize_plan(ACTOR, form, bad, DAY)
    assert denied.route.tools == ["receivables"]


@pytest.mark.parametrize(("query", "period", "reference"), [
    ("E1 本月比上月的毛利", "2026-12-01", "2026-11-01"),
    ("E1 上月比本月的毛利", "2026-11-01", "2026-12-01"),
])
def test_month_comparison_respects_explicit_order(query: str, period: str, reference: str):
    form = ExploreInput(question=query)
    plan = authorize_plan(ACTOR, form, local_route(query, None), DAY)
    [step] = plan.steps()
    assert step["period"] == period and step["comparison_period"] == reference


def test_mixed_evidence_preserves_all_tools_and_exact_clause_boxes():
    from app.modules.exploration.documents import anchors_for
    from app.modules.exploration.reads import balance_evidence
    from app.modules.knowledge.qa_material import Source
    from app.modules.knowledge.review_types import RecognitionPage

    raw = Source(1, (0.0, 0.0, 1.0, 0.8), "质保期限一年。\n违约金按日计收。\n付款节点另见合同。")
    page = RecognitionPage.model_validate({"page_no": 1, "source": "ELECTRONIC", "lines": [
        {"page_no": 1, "confidence": 1.0, "text": "质保期限一年。", "bbox": [0, 0, 1, 0.2]},
        {"page_no": 1, "confidence": 1.0, "text": "违约金按日计收。", "bbox": [0, 0.3, 1, 0.4]},
        {"page_no": 1, "confidence": 1.0, "text": "付款节点另见合同。", "bbox": [0, 0.6, 1, 0.8]},
    ]})
    [witness] = anchors_for([raw], {1: page}, {"违约金"})
    assert witness.excerpt == "违约金按日计收。" and witness.bbox == (0, 0.3, 1, 0.4)
    guarded = Source(2, (0.0, 0.0, 1.0, 0.5), "违约金经核定，\n附表请另查。")
    physical = RecognitionPage.model_validate({"page_no": 2, "source": "ELECTRONIC", "lines": [
        {"page_no": 2, "confidence": 1.0, "text": "违约金经核定，", "bbox": [0, 0, 1, 0.1]},
        {"page_no": 2, "confidence": 1.0, "text": "另一个条款的标题", "bbox": [0, 0.1, 1, 0.2]},
        {"page_no": 2, "confidence": 1.0, "text": "附表请另查。", "bbox": [0, 0.2, 1, 0.3]},
    ]})
    [bounded] = anchors_for([guarded], {2: physical}, {"违约金"})
    assert bounded.excerpt == "违约金经核定，" and bounded.bbox == (0, 0, 1, 0.1)
    receipts: list[JsonObject] = [{"source": "contracts", "record_id": index} for index in range(16)]
    other: list[list[JsonObject]] = [
        [{"source": "sales_order", "record_id": "delivery"}],
        [{"source": "margin_aggregate", "record_id": "current"}, {"source": "margin_aggregate", "record_id": "previous"}],
        [{"source": "document", "record_id": "legal-clause"}],
    ]
    result = balance_evidence([receipts, *other])
    assert len(result) == 15
    assert all(item in result for group in other for item in group)


def test_independent_scoring_requires_physical_lines_and_named_slots():
    from tests.test_spec07_exploration_golden import (
        decode_reply,
        formal_anchor,
        narrative_matches,
        numeric_equal,
        valid_business_sources,
    )

    docs = {1: {"private": False, "code": "TERMS", "expected_quote": "验收签字后付款。",
                "space": 3, "pages": [{"page_no": 2, "lines": [
                    {"text": "验收签字后付款。", "bbox": [2, 3, 20, 10]},
                    {"text": "实际移交", "bbox": [2, 14, 20, 25]},
                ]}]}}
    anchor = {"document_id": 1, "page_no": 2, "space_id": 3, "filename": "TERMS.md",
              "excerpt": "验收签字后付款。", "bbox": [2, 3, 20, 10]}
    assert formal_anchor(anchor, docs, "finance") == ("TERMS:p2", True)
    assert not formal_anchor(anchor | {"bbox": [2, 14, 20, 25]}, docs, "finance")[1]
    origins = {"business_day": DAY, "regions": {"SO-2": "east"}, "rows": {"raw_sales_orders": {"SO-2": (5, 2)}},
               "margin_period_orders": {None: {"SO-2"}}}
    source = {"source": "sales_order", "record_id": "SO-2", "field": "order_quantity",
              "batch_id": 5, "row_position": 2}
    assert valid_business_sources({"business_sources": [source]}, {}, {"delivery"}, origins)
    for change in ({"record_id": "SO-2X"}, {"row_position": 3}, {"batch_id": 6}, {"field": "contract_no"}):
        assert not valid_business_sources({"business_sources": [source | change]}, {}, {"delivery"}, origins)
    values = {"paid_amount": "20", "outstanding_amount": "30"}
    units = {"paid_amount": "元", "outstanding_amount": "元"}
    assert narrative_matches(values, units, "已收 20 元；未收 30 元")
    assert not narrative_matches(values, units, "已收 30 元；未收 20 元")
    assert not numeric_equal("margin_rate", "0.1", "1E+999999", phase1=False)
    margin = source | {"source": "raw_sales_orders", "field": "sales_order_no"}
    scope = {"tool": "margin", "region": "华东", "basis": "invoice", "policy_version": 1}
    sample = {"executed": [scope], "business_sources": [margin]}
    assert not valid_business_sources(sample, {"region": "华东"}, {"margin"}, origins)
    aggregate = {"source": "margin_aggregate", "field": "authorized_query", "record_id": "a" * 64,
                 "query": {"region": "华东", "basis": "invoice"}, "policy_version": 1, "orders": 1}
    assert valid_business_sources(sample | {"business_sources": [margin, aggregate]}, {"region": "华东"}, {"margin"}, origins,
                                  witnesses={None: ("a" * 64, 1)})
    for key, data in (("evidence", [None]), ("metrics", [{}]), ("plan", {})):
        with pytest.raises(ValueError):
            decode_reply({key: data}, {}, docs, "finance")


def test_comparison_scoring_uses_distinct_independent_period_sources():
    from tests.test_spec07_exploration_golden import valid_business_sources

    current, prior = "2026-12-01", "2026-11-01"
    scope = {"month": "current", "comparison": True, "region": "华东", "basis": "invoice"}
    origins = {"business_day": DAY, "regions": {"EA-1": "east", "EA-2": "east"},
               "margin_period_orders": {current: {"EA-1", "EA-2"}, prior: {"EA-1"}}}
    references = {current: ("a" * 64, 1), prior: ("b" * 64, 1)}
    first, second = [
        {"source": "margin_aggregate", "field": "authorized_query", "record_id": references[period][0],
         "orders": signed, "policy_version": 1, "query": {"period": period, "basis": "invoice", "region": "华东"}}
        for period, signed in ((current, 2), (prior, 1))
    ]
    assert valid_business_sources({"business_sources": [first, second]}, scope, {"margin"}, origins, witnesses=references)
    for change in ({"orders": 2}, {"record_id": first["record_id"]}, {"query": first["query"]}):
        assert not valid_business_sources({"business_sources": [first, second | change], "executed": []},
                                          scope, {"margin"}, origins, witnesses=references)


def test_two_period_witnesses_survive_unexplained_variance():
    def result(month: str, amount: str) -> MarginResult:
        return MarginResult(items=[], total=1, limit=20, offset=0, valid_count=1, missing_count=0,
                            margin=Decimal(amount), margin_rate=None, breakdown=[], policy_version=1,
                            evidence=[{"source": "margin_aggregate", "record_id": month}])

    earlier, current = result("2026-11", "75"), result("2026-12", "70")
    combined = Verified(evidence=list(current.evidence))
    compare_margin(combined, earlier, current, MarginQuery(period=date(2026, 12, 1)))
    assert sorted(row["record_id"] for row in combined.evidence if isinstance(row["record_id"], str)) == [
        "2026-11", "2026-12",
    ]
    assert len(combined.evidence) == 2
    assert combined.metrics[-1]["value"] == "-5"
    assert not combined.notes and any("差额暂未" in note for note in combined.limitations)


def test_read_deadline_does_not_release_data_after_checkout_delay():
    from threading import Event
    from time import perf_counter
    from types import SimpleNamespace
    from typing import cast

    from anyio import run, sleep
    from fastapi import Request

    from app.modules.exploration.authority import read_operation

    released, closed, called = Event(), Event(), Event()

    class DelayedSession:
        def __init__(self):
            self.info = {}

        def __enter__(self):
            return self

        def __exit__(self, *_error):
            closed.set()

        def connection(self):
            assert released.wait(3)
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), closed=True)

    request = cast(Request, SimpleNamespace(app=SimpleNamespace(
        state=SimpleNamespace(session_factory=DelayedSession, sqlite_session_lock=None),
    )))

    async def probe():
        with pytest.raises(TimeoutError):
            await read_operation(request, perf_counter() + 0.1, lambda _db: called.set())
        released.set()
        for _ in range(50):
            if closed.is_set():
                break
            await sleep(0.01)
        assert closed.is_set() and not called.is_set()

    run(probe)
