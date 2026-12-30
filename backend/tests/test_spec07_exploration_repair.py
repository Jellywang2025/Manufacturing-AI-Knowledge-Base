from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.core.policy import DataScope, PermissionContext
from app.modules.exploration.planning import Route, authorize_plan, local_route
from app.modules.exploration.reads import Verified, compare_margin
from app.modules.mcp_server.enterprise_tools import list_tools, response_with_warnings
from app.modules.mcp_server.schemas import Warning
from app.spec07_ports import ExploreInput, MarginQuery, MarginResult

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


def test_independent_scoring_requires_physical_lines_and_named_slots():
    from tests.test_spec07_exploration_golden import (
        decode_reply,
        formal_anchor,
        narrative_matches,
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
    origins = {"regions": {"SO-2": "east"}, "rows": {"raw_sales_orders": {"SO-2": (5, 2)}}}
    source = {"source": "sales_order", "record_id": "SO-2", "field": "order_quantity",
              "batch_id": 5, "row_position": 2}
    assert valid_business_sources({"business_sources": [source]}, {}, {"delivery"}, origins)
    for change in ({"record_id": "SO-2X"}, {"row_position": 3}, {"batch_id": 6}, {"field": "contract_no"}):
        assert not valid_business_sources({"business_sources": [source | change]}, {}, {"delivery"}, origins)
    values = {"paid_amount": "20", "outstanding_amount": "30"}
    units = {"paid_amount": "元", "outstanding_amount": "元"}
    assert narrative_matches(values, units, "已收 20 元；未收 30 元")
    assert not narrative_matches(values, units, "已收 30 元；未收 20 元")
    for key, data in (("evidence", [None]), ("metrics", [{}]), ("plan", {})):
        with pytest.raises(ValueError):
            decode_reply({key: data}, {}, docs, "finance")
