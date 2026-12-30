from dataclasses import replace
from datetime import date
from decimal import Decimal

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
