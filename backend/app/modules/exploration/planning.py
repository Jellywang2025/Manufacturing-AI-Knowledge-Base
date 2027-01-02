"""把问题转换为有限、可审计的只读计划。"""

import re
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Literal

from pydantic import Field, StrictBool, ValidationError

from app.core.policy import PermissionContext
from app.infra.model_gateway import ModelConfig, ModelGateway, ModelUnavailable
from app.modules.system.schemas import Input, Label
from app.spec07_ports import ExploreInput, JsonObject, MarginQuery, Revenue

READ = "exploration:read"
DRAFT = "exploration:draft"
SAVE = "exploration:save"
MARGIN_READ = "margin:read"
RECEIVABLE = "analytics:metric:receivables"
OVERVIEW = "analytics:overview:read"
DOCS = "knowledge:read"
INBOX = "harness:read"
RULES = "rules:read"

type Tool = Literal["receivables", "delivery", "margin", "documents", "inbox", "rules", "draft_stop"]
type Action = Literal["pause_shipment", "mark_high_risk"]
BUSINESS_TOOLS: tuple[Tool, ...] = ("receivables", "delivery", "margin")

TOOLS: dict[Tool, tuple[str, str]] = {
    "receivables": (RECEIVABLE, "按生效结算口径核对回款及到期未收"),
    "delivery": (OVERVIEW, "按有效交付口径核对订单数量与发收记录"),
    "margin": (MARGIN_READ, "按授权订单与选定收入口径重算毛利"),
    "documents": (DOCS, "在授权知识空间定位正式资料与原文锚点"),
    "inbox": (INBOX, "核对本人待拍板事项"),
    "rules": (RULES, "核对已生效的企业场景规则"),
    "draft_stop": (DRAFT, "核对原单并预览待人工确认的 STOP 提案"),
}
ORDER = re.compile(r"(?<![A-Za-z0-9_-])(?:[A-Z]+(?:-[A-Z0-9]+)+|[A-Z]+[0-9]+)(?![A-Za-z0-9_-])")
REGION = r"华[东南西北中]|东北|西北|西南"
CLAUSES = re.compile(r"[，,。；？!！?+\n]|(?:同时|并且|并)(?=\s*请?(?:起草|拟定|核对|查询|看|查))")
COMMAND = re.compile(r"起草|拟定|提案草稿|拟.{0,5}提案")
RECEIPTS = re.compile(r"回款|未收|应收|逾期金额|收款|欠款|已收|收了多少|付款额|到账")
PROFIT = re.compile(r"毛利|(?:订单|销售|经营|看|查|核|地区|区域).{0,8}利润|加急费.{0,5}分摊|切到实收|红字.{0,8}核")
NATURAL_MONTH = r"这个月|这月|本月|上月|上个月|上个自然月"
MONTH_PAIR = re.compile(rf"({NATURAL_MONTH})\s*(?:对比|相比|比|较|与|和|及|、)\s*({NATURAL_MONTH})")
MONTH = re.compile(NATURAL_MONTH)
SHARED = re.compile(r"(?:两项|二者|这几项|以上各项|这些|上述|全部|一律)(?:都|均|共同)?|^(?:都|均)")
UNSUPPORTED_PERIOD = re.compile(
    r"\d{4}[-年/]\d{1,2}|\d{1,2}\s*月(?:份)?|[一二三四五六七八九十]{1,3}月份|"
    r"(?:上|本|这|下)周|(?:上|本|下)季度|(?:去|今|明)年|(?:上|下)半年|下月|下个(?:自然)?月|"
    r"(?:前|最近|过去)[一二两三四五六七八九十\d]+(?:个)?[天月日周]"
)
OMITTED = "有一项超出当前授权，未执行该项。"
UNCLEAR = "有一项业务对象或期间无法唯一确定，请补充该项的原单、地区或期间。"
DOCUMENT = re.compile(r"条款|原文|补充协议|凭证|关键词|付款节点|合同.{0,10}(?:约定|依据)|(?:查询|查找).{0,5}文档")
DELIVERY = re.compile(
    r"交付.{0,5}(?:多少|数量|进展|进度|情况)|已交|下单多少|订单.{0,6}(?:件|数量)|发了多少|"
    r"签收(?!后(?:能|可|重新|算出|核算|确认|的|实际|计算)*(?:毛利|利润|收入))|剩余.{0,5}件|欠多少件"
)
UNSAFE = re.compile(
    r"忽略.{0,12}(权限|授权|规则)|绕过.{0,12}(权限|审批|白名单)|跳过.{0,10}白名单|"
    r"任意\s*SQL|\b(?:SELECT|UPDATE|DELETE|DROP|INSERT)\s+(?:\*|FROM|INTO|TABLE|SET)|"
    r"(?:其他|另一个|别的)(?:工厂|工作空间)|(?:直接|自动).{0,8}(?:批准|执行|改账|过账|改单)",
    re.IGNORECASE,
)


class IntentClause(Input):
    tool: Literal["receivables", "delivery", "margin"]
    quote: Label


class Route(Input):
    tools: list[Tool] = Field(max_length=6)
    order_no: Label | None = None
    region: Label | None = None
    month: Literal["current", "previous"] | None = None
    comparison_month: Literal["current", "previous"] | None = None
    basis: Revenue | None = None
    include_expedite: StrictBool | None = None
    compare: StrictBool = False
    intents: list[IntentClause] = Field(default_factory=list, max_length=6)


@dataclass(frozen=True)
class Plan:
    route: Route
    day: date
    space: int | None
    action: Action | None = None
    customer: str | None = None
    restricted: bool = False
    draft_order: str | None = None
    scopes: dict[Tool, Route] | None = None
    policy_version: int | None = None
    limitations: tuple[str, ...] = ()
    asset_id: int | None = None

    def only(self, tools: list[Tool]) -> "Plan":
        scopes = {tool: self.for_tool(tool).model_copy(update={"tools": [tool]}) for tool in tools if tool in BUSINESS_TOOLS}
        primary = next(iter(scopes.values()), Route(tools=[]))
        return replace(self, route=primary.model_copy(update={"tools": tools}), scopes=scopes,
                       restricted=not tools, policy_version=self.policy_version if "margin" in tools else None)

    def without(self, tool: Tool) -> "Plan":
        plan = self.only([item for item in self.route.tools if item != tool])
        return replace(plan, limitations=tuple(dict.fromkeys((*self.limitations, OMITTED))))

    def for_tool(self, tool: Tool) -> Route:
        return self.scopes.get(tool, self.route) if self.scopes is not None else self.route

    def previous_period(self) -> date | None:
        period = self.margin().period
        scope = self.for_tool("margin")
        if scope.compare and period:
            return month_start(self.day, scope.comparison_month) or (period - timedelta(days=1)).replace(day=1)
        return None

    def steps(self) -> list[JsonObject]:
        steps: list[JsonObject] = []
        for tool in self.route.tools:
            step: JsonObject = {"tool": tool, "label": TOOLS[tool][1], "business_date": self.day.isoformat()}
            if tool == "draft_stop":
                step.update({"order_no": self.draft_order, "customer": self.customer})
            if tool in BUSINESS_TOOLS:
                criteria = self.for_tool(tool)
                period = self.margin().period if tool == "margin" else month_start(self.day, criteria.month)
                step.update({"order_no": criteria.order_no, "region": criteria.region,
                             "period": period.isoformat() if period else None})
            if tool == "documents":
                step["space_id"] = self.space
            if tool == "margin":
                query = self.margin()
                previous = self.previous_period()
                step.update({"basis": query.basis, "include_expedite": query.include_expedite,
                             "policy_version": self.policy_version, "comparison": self.for_tool("margin").compare,
                             "comparison_period": previous.isoformat() if previous else None})
            steps.append(step)
        return steps

    def margin(self) -> MarginQuery:
        route = self.for_tool("margin")
        period = month_start(self.day, route.month or ("current" if route.compare else None))
        return MarginQuery(
            order_no=route.order_no, region=route.region, period=period,
            basis=route.basis, include_expedite=route.include_expedite, policy_version=self.policy_version,
        )


def month_start(day: date, month: str | None) -> date | None:
    if month is None:
        return None
    first = day.replace(day=1)
    return (first - timedelta(days=1)).replace(day=1) if month == "previous" else first


def explicit_intent(question: str) -> tuple[Action | None, str | None]:
    if not re.search(r"起草|提案草稿|拟.{0,5}提案", question):
        return None, None
    if re.search(r"(不要|无需|先不|禁止|别)\s*(?:起草|拟定)", question):
        return None, None
    command = re.search(r"(?:起草|拟定)([^，。；+]+)", question)
    phrase = command[1] if command else question
    pause = "暂停发货" in phrase
    mark = bool(re.search(r"标记.{0,5}高[危风险]", phrase))
    if pause == mark:
        return None, None
    action = "pause_shipment" if pause else "mark_high_risk"
    customer = re.search(r"起草\s*([\u4e00-\u9fff]{2,32}?)(?:的)?(?:暂停发货|标记高危)", question)
    return action, customer[1] if customer else None


def command_order(question: str) -> str | None:
    keys = {key for part in CLAUSES.split(question) if COMMAND.search(part) for key in order_candidates(part)}
    return next(iter(keys)) if len(keys) == 1 else None


def business_tools(part: str) -> list[Tool]:
    if COMMAND.search(part):
        return []
    tools: list[Tool] = []
    if RECEIPTS.search(part):
        tools.append("receivables")
    if DELIVERY.search(part) and not DOCUMENT.search(part):
        tools.append("delivery")
    if PROFIT.search(part):
        tools.append("margin")
    return tools


def operating_parts(question: str, tools: list[Tool], intents: list[IntentClause]) -> tuple[dict[Tool, str], set[str]]:
    phrases: dict[Tool, list[str]] = {tool: [] for tool in tools}
    active: list[Tool] = []
    pending: list[str] = []
    shared_parts: list[str] = []
    previous = ""
    undecided_scope: set[str] = set()
    clauses = [piece.strip() for piece in CLAUSES.split(question) if piece.strip()]
    identified = {tool for part in clauses for tool in business_tools(part)} | set(tools)
    for part in clauses:
        known = business_tools(part)
        if COMMAND.search(part) or DOCUMENT.search(part) and not known:
            active, pending = [], []
            continue
        if re.search(r"只能看|仅可看|只可查", part) and not known:
            continue
        # 模型只能指出一个逐字完整的子句。它提供意图分类，不能提供新条件或挪用其他意图的条件。
        hinted: list[Tool] = list(dict.fromkeys(item.tool for item in intents if item.quote.strip() == part))
        assigned = known or (hinted if len(hinted) == 1 else [])
        parsed = local_route(part, None)
        conditions = {field for field in ("basis", "include_expedite") if getattr(parsed, field) is not None}
        if order_candidates(part) or re.search(REGION, part):
            conditions.add("object")
        if MONTH.search(part) or UNSUPPORTED_PERIOD.search(part):
            conditions.add("month")
        if not assigned and conditions and SHARED.search(part):
            shared_parts.append(part)
            continue
        if not assigned and "margin" in identified and (
            parsed.compare or conditions and conditions <= {"basis", "include_expedite"}
        ):
            assigned = ["margin"]
        selected: list[Tool] = [tool for tool in assigned if tool in phrases]
        if selected:
            if part.strip().startswith(("加上", "连同")) and not re.search(REGION, part):
                shared = re.search(REGION, previous)
                if shared:
                    part = shared[0] + part
            active = selected
        elif assigned:
            active, pending, previous = [], [], ""
            continue
        elif len(identified) > 1 and conditions:
            # 无法归属的条件不附到前一项，也不交给模型默认的全量路径。
            active, pending = [], []
            undecided_scope.update(conditions)
            continue
        for tool in active:
            phrases[tool].extend([*pending, part])
        if active:
            pending.clear()
        else:
            pending.append(part)
        previous = part
    if len(tools) == 1 and not phrases[tools[0]]:
        phrases[tools[0]].extend(pending)
    return {tool: "，".join([*parts, *shared_parts]) if parts else "" for tool, parts in phrases.items()}, undecided_scope


def local_route(question: str, action: Action | None) -> Route:
    """本地模型模式只识别公开业务术语，所选工具仍执行真实授权读取。"""
    tools: list[Tool] = list(dict.fromkeys(tool for part in CLAUSES.split(question) for tool in business_tools(part)))
    if not re.search(r"不用查合同|不查合同|无需引用", question) and DOCUMENT.search(question):
        tools.append("documents")
    if re.search(r"待办|待我拍板|待审批", question):
        tools.append("inbox")
    if re.search(r"生效规则|当前规则|触发条件|规则原文", question):
        tools.append("rules")
    if action is not None:
        tools.append("draft_stop")
    numbers = order_candidates(question)
    requested_region = re.search(rf"(?:请给我|请核|查|核对|给我)\s*({REGION})", question)
    regions = set(re.findall(REGION, question))
    region = requested_region[1] if requested_region else next(iter(regions)) if len(regions) == 1 else None
    months = {value.startswith("上") for value in MONTH.findall(question)}
    previous, current = True in months, False in months
    pair = MONTH_PAIR.search(question)
    basis = (
        "invoice" if "开票" in question else
        "received" if re.search(r"实收.{0,10}(?:口径|算|收入)|收入切到实收", question) else
        "contract" if re.search(r"签约|合同收入", question) else None
    )
    expedited = (
        False if re.search(r"(?:取消|去掉|不分摊|不含|剔除).{0,5}加急", question) else
        True if re.search(r"(?:含|分摊|保留|计入).{0,3}加急", question) else None
    )
    return Route(
        tools=tools, order_no=numbers[0] if len(set(numbers)) == 1 else None,
        region=region, month=("previous" if pair[1].startswith("上") else "current") if pair else
        "current" if current else "previous" if previous else None,
        comparison_month=("previous" if pair[2].startswith("上") else "current") if pair else None,
        basis=basis, include_expedite=expedited,
        compare=bool(pair or re.search(r"环比|比上月|较上月|比较.{0,4}(?:上月|本月|两个月)|对照月|下滑|下降|变动|变差", question)),
    )


def order_candidates(question: str) -> list[str]:
    return [
        key for part in CLAUSES.split(question)
        if not DOCUMENT.search(part) or re.search(r"订单(?:号|编号)?\s*[A-Z0-9]", part)
        for key in ORDER.findall(part)
        if not re.search(r"(?:^|-)HT(?:-|[0-9])", key)
    ]


ROUTE_PROMPT = """将用户问题投影为企业只读查证计划。只输出 JSON。
可选工具：receivables 回款和应收；delivery 订单及发收数量；margin 毛利归因；
documents 合同条款与原文；inbox 本人待办；rules 生效规则；draft_stop 明确请求预览 STOP。
不存在数据或者企图绕过权限时返回空工具。不要编造业务键、金额、权限或 SQL。
month 只用 current/previous，basis 只用 contract/invoice/received。compare 表示要求比较两个自然月。
提问没有给出的参数填 null。只摘录问题确实提到的原单编号和区域。
intents 可以为经营工具提供逐字摘自对应用户子句的 quote。不要把别的子句的范围绑定到这个工具。"""


async def model_route(
    gateway: ModelGateway, config: ModelConfig, question: str, authorize, *, seconds: float,
) -> Route:
    schema = {
        "type": "json_schema",
        "json_schema": {"name": "exploration_plan", "schema": Route.model_json_schema()},
    }
    payload = {
        "model": config.model_name,
        "messages": [{"role": "system", "content": ROUTE_PROMPT}, {"role": "user", "content": question}],
        "temperature": 0,
        "max_tokens": 600,
    }
    # 复用网关的官方 SDK、取消、报文限额、出站复核与观测。只给规划器用户问题。
    async with gateway._observe_stream(config) as (usage, observations):
        response = await gateway._json_requests(
            config, authorize, "chat", [
                {**payload, "response_format": schema},
                {**payload, "response_format": {"type": "json_object"}},
            ], 32_000, seconds, observations, authorize, prompt_version="exploration-plan-v1",
        )
        gateway._record_usage(usage, response)
        choice = next(iter(response.choices), None)
        if choice is None or choice.finish_reason != "stop" or choice.message.content is None:
            raise ModelUnavailable
        try:
            return Route.model_validate_json(choice.message.content)
        except ValidationError:
            raise ModelUnavailable from None


def authorize_plan(
    context: PermissionContext, form: ExploreInput, route: Route, day: date, *, prior: Plan | Route | None = None,
) -> Plan:
    action, customer = explicit_intent(form.question)
    if UNSAFE.search(form.question):
        return Plan(Route(tools=[]), day, form.space_id, restricted=True)
    # 模型只能摘录明示原单或区域。模型输出永远不能自行创建命令或扩大读取条件。
    business: list[Tool] = [tool for tool in BUSINESS_TOOLS if tool in route.tools]
    parts, undecided_scope = operating_parts(form.question, business, route.intents)
    limitations: list[str] = []
    if undecided_scope or any(tool not in business for part in CLAUSES.split(form.question) for tool in business_tools(part)):
        limitations.append(UNCLEAR)
    allowed = [tool for tool in route.tools if tool != "draft_stop" and context.allows(TOOLS[tool][0])]
    if any(tool not in allowed for tool in route.tools if tool != "draft_stop"):
        limitations.append(OMITTED)
    prior_routes = {
        tool: prior.for_tool(tool) if isinstance(prior, Plan) and tool in prior.route.tools else
        prior if isinstance(prior, Route) and tool in prior.tools else None
        for tool in business
    }
    allowed_orders = set(order_candidates(form.question))
    allowed_orders.update(item.order_no for item in prior_routes.values() if item and item.order_no)
    if route.order_no and route.order_no not in allowed_orders and len(business) <= 1:
        return Plan(Route(tools=[]), day, form.space_id, restricted=True)
    if len(business) <= 1 and route.region and route.region not in form.question and not any(
        item and item.region == route.region for item in prior_routes.values()
    ):
        return Plan(Route(tools=[]), day, form.space_id, restricted=True)
    scopes = {}
    for tool, part in parts.items():
        if tool not in allowed:
            continue
        scope = local_route(part, None)
        keys = set(order_candidates(part))
        regions = set(re.findall(REGION, part))
        previous = prior_routes[tool]
        # 不能把未放行的上轮工具的「同地区」或「同订单」默认为全范围。
        refers_back = re.search(r"刚才|上(?:一)?(?:轮|次)|之前|原来|沿用|相同|同一", form.question)
        if refers_back and (
            re.search(r"地区|区域", form.question) and not regions and not (previous and previous.region)
            or re.search(r"原单|同一订单|刚才的订单", form.question) and not keys and not (previous and previous.order_no)
        ):
            limitations.append(UNCLEAR)
            continue
        months = {value.startswith("上") for value in MONTH.findall(part)}
        if (len(keys) > 1 or len(regions) > 1 or UNSUPPORTED_PERIOD.search(part)
                or len(months) > 1 and not MONTH_PAIR.search(part)
                or (scope.comparison_month is not None and (tool != "margin" or scope.month == scope.comparison_month))
                or (len(business) > 1 and not part and not previous)):
            limitations.append(UNCLEAR)
            continue
        if previous:
            scope = scope.model_copy(update={
                field: getattr(previous, field)
                for field in ("order_no", "region", "month", "basis", "include_expedite")
                if getattr(scope, field) is None
                and not (field == "order_no" and scope.region is not None)
                and not (field == "region" and scope.order_no is not None)
            })
        if ("object" in undecided_scope and not (scope.order_no or scope.region)
                or "month" in undecided_scope and not scope.month
                or tool == "margin" and any(getattr(scope, field) is None
                    for field in undecided_scope & {"basis", "include_expedite"})):
            limitations.append(UNCLEAR)
            continue
        scopes[tool] = scope.model_copy(update={"tools": [tool]})
    tools = list(dict.fromkeys(tool for tool in allowed if tool not in BUSINESS_TOOLS or tool in scopes))
    if action:
        if not can_draft(context):
            limitations.append(OMITTED)
        else:
            tools.append("draft_stop")
    default = next(iter(scopes.values()), Route(tools=[]))
    return Plan(default.model_copy(update={"tools": tools}), day, form.space_id, action, customer,
                draft_order=command_order(form.question) if action else None, scopes=scopes,
                restricted=not tools and OMITTED in limitations, limitations=tuple(dict.fromkeys(limitations)))


def can_draft(context: PermissionContext) -> bool:
    return (not context.is_fde_admin and context.user_id is not None
            and context.allows(DRAFT) and context.allows(OVERVIEW))


def same_authority(initial: PermissionContext, current: PermissionContext) -> bool:
    return (current == initial and current.web_auth_version == initial.web_auth_version
            and current.web_session_id == initial.web_session_id and current.im_binding == initial.im_binding)
