import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from hashlib import sha256
from itertools import pairwise
from unicodedata import normalize

from pydantic import BaseModel, Field

from app.modules.knowledge.ocr_release import (
    CRITICAL_TEXT,
    DESCRIPTION_CONFIDENCE,
    DESCRIPTION_LABELS,
    adjoining_number_values,
    canonical_scan_text,
    ends_with_contract_number_label,
    number_anchor_text,
)
from app.modules.knowledge.review_types import (
    PARAMETER,
    RecognitionPage,
    SourceLine,
    annex_begins_after,
    is_section_boundary,
    is_section_heading,
    last_section_before,
)

CONFIDENCE = 0.98
STAMP_RATIO = 0.006
MONEY_TOLERANCE = Decimal("0.01")
NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
DATE = re.compile(r"(?P<year>\d{4})\s*年\s*(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})\s*[日号]")
DELIVERY = re.compile(r"(?:交货|交付|送达|供货|到货)")
OTHER_DATE = re.compile(r"(?:实际|已于|已到|实付|付款|支付|签订|签署|验收|结算|发票)")
END_ACTION = re.compile(
    r"(?:供货|交货|交付|到货)(?:完毕|完成)|(?:全部|最终).{0,12}(?:供货|交货|交付|到货)"
)
TITLE = re.compile(
    r"^(?:第[一二三四五六七八九十百\d]+条\s*)?(?:交货|供货|交付)(?:条款|时间|期限|安排)\s*[:：]?$"
)
GOODS_ROW = re.compile(r"^\s*(\d{1,3})\s+([^\d\s].+)")
GOODS_NOUN_END = (
    r"(?:备件|货物|设备|产品|材料|物料|装置|组件|总成|配件|工具|法兰|口罩|电池|轮胎|"
    r"轴承|螺母|"
    r"[机箱台器泵阀柜管线缆床车模炉釜槽罐盘筒板座轮门灯表仪秤轴栓钉片丝圈架带杆柱"
    r"料油煤水液气钢铝铜铁布衣鞋胶砖粉剂纸笔砂土灰矿粮豆米茶酒盐药木膜漆])"
)
SCOPED_GOODS = re.compile(
    rf"(?:首批|本批|全部)\s*(?P<name>[\u3400-\u9fffA-Za-z0-9· -]{{0,32}}?"
    rf"{GOODS_NOUN_END})(?:\s+[A-Za-z0-9][A-Za-z0-9.\-]{{0,14}})?"
)
QUALIFIED_GOODS = re.compile(
    rf"{GOODS_NOUN_END}\s*(?:[和与及]|并非|并不|不是|不一定|没有义务|无义务|没必要|"
    r"有权不|免于|经|待|通过|原则上|通常|一般|大约|约莫|据称|可能)"
    r"|(?:调试|质检|检验|检测|测试|审批|确认|验收|核准|签收|安装|装配|完成).{0,12}"
    r"(?:(?:合格|通过|完成|结束)(?:时|后)|之后|后(?:其|由|再|才)|时(?:其|由|再|才))"
)
CONDITION_LEAD = re.compile(
    r"(?:(?:若|如需|如果|除非)(?:(?!应(?:当|于|在|停机|停止|关闭|暂停|启动|交货|交付|供货)"
    r"|必须|须(?:于|在)|不得|不能|禁止)[^。.,，！？!?;；]){1,32}"
    r"|(?:质检|检验|调试|检测|审批|确认|安装|验收).{0,24}(?:之后|后|时)"
    r"|(?:情况下|情形下|条件下|前提下|条件成立)(?:(?:其|该|相关)?(?:配件|备件|货物|设备))?)"
    r"\s*[,，]?$"
)
CONDITION_CONTEXT = re.compile(
    r"(?:情况下|情形下|条件下|条件成立|前提下|前提是|以.{1,24}为(?:前提|条件)"
    r"|(?:具备|满足).{0,16}条件(?:时|后)|无(?:其他|任何|特殊|异常)(?:情况|情形))"
)
CONFLICTING_VALUES = "同类字段存在多处取值，需核对货物、动作和适用条件"
HEADER = re.compile(
    r"(?:序号.*(?:货物|设备|产品|名称)|(?:货物|设备|产品)名称.*(?:参数|数量)|产品参数)"
)

LABELS = {
    "delivery_date": "约定交货日",
    "completion_deadline": "全部供货截止时间",
    "delivery_batches": "分批交货约束",
    "delivery_place": "约定交货地点",
    "actual_arrival_date": "实际到货日期",
    "contract_total": "合同总金额",
    "advance_rate": "预付款比例",
    "advance_payment": "预付款",
    "parameter_continuation": "产品参数续行",
}
AMOUNT_FIELDS = {"contract_total", "advance_payment", "advance_rate"}
DATE_FIELDS = {"delivery_date", "completion_deadline", "actual_arrival_date"}

ITEM_START = re.compile(r"(?:\d{1,3}\s*(?:、|\.(?!\d))|\(\s*[\d一二三四五六七八九十]{1,3}\s*\))\s*")
SUBSECTION_START = re.compile(r"\d{1,3}(?:\.\d{1,3})+\s*(?=[\u3400-\u9fff])")
SELLER = r"(?:乙方|供方|卖方|供应商|供货方|承包方)"
PARTY_START = re.compile(rf"(?:{ITEM_START.pattern})?{SELLER}")
OBLIGATION_START = re.compile(
    rf"{PARTY_START.pattern}\s*(?:应当?|必须|须)?(?:于|在)\s*{DATE.pattern}\s*之?前\s*完成"
)
DELIVERY_GOODS = rf"[\u3400-\u9fffA-Za-z0-9· -]{{0,32}}?(?:{GOODS_NOUN_END}|书)"
DELIVERY_LIMIT_LABEL = rf"(?:交期|(?:{DELIVERY.pattern})(?:截止)?(?:日期|时间|期限|义务|前提|条件))"
DELIVERY_SCOPE = re.compile(
    rf"(?:本合同约定|合同约定)?(?:实洋|价值|金额为)?\s*(?P<amount>{NUMBER})\s*(?P<unit>万元|元)"
    r"\s*(?:\(大写\s*:\s*(?P<upper>[零壹贰叁肆伍陆柒捌玖拾佰仟万]+)元(?:整|正)?\))?\s*(?:的)?"
    rf"(?P<goods>{DELIVERY_GOODS})的?"
    r"全部(?:交货|供货|交付)(?:工作|义务)?\s*[,，]\s*"
    r"并(?:保证|确保)(?:甲方|买方|采购方|采购人|收货方)?指定清单(?:内|中的?)?"
    rf"(?:(?P=goods)|货物)到货率\s*(?:≥|>=|不低于|不少于)\s*(?P<rate>{NUMBER})\s*%\s*。"
)
BUYER = r"(?:甲方|买方|采购方|采购人|收货方)"
PLACE = (
    rf"(?:{BUYER})?指定(?:地点|场所)|(?:{BUYER})?(?:指定)?"
    r"(?:[\u3400-\u9fff]{1,6}(?:区|港|厂|号))?(?:\d{1,3}号)?"
    r"(?:卸货月台|收货点|交接点|周转库|仓库|库房|车间|厂区)"
)
AFTER_PREPARATION = r"(?:(?:清点|包装)完毕(?:之)?后\s*[,，]?\s*)?"
USAGE_REQUIREMENT = (
    rf"(?:满足|符合)(?:现场(?:使用|投用)要求|{BUYER}(?:\((?:甲方|买方)\))?(?:需求|要求))"
    r"\s*[,，]?\s*并(?:具备|满足)(?:使用|投用)条件\s*。"
)
REMEDY_ACTION = r"(?:要求)?(?:无条件)?(?:退货|拒收|(?:单方)?解除合同|追究违约责任|赔偿损失)"
CONTRACT_REMEDY = re.compile(
    rf"否则\s*[,，]?\s*{BUYER}(?:可以?|有权)(?:视情况)?{REMEDY_ACTION}"
    rf"(?:或{REMEDY_ACTION})?(?:[,，]由此(?:带来|产生)的(?:经济)?损失由{SELLER}承担)?\s*。"
)
PAYMENT_TITLE = re.compile(r"[\u3400-\u9fff]{0,10}(?:付款|支付|结算)[\u3400-\u9fff]{0,14}\s*:?$")
CONTINUES_SENTENCE = re.compile(
    r"否则|但是|但|如|若|除非|且|并"
    r"|(?:前述|上述|上列|以上|该|本)(?:交期|交货|交付|供货|到货|期限|义务|批次|条|款|项(?!目))"
)
UNCERTAIN_TARGET = re.compile(
    r"[与和及或批]|分期|待|尚未|未定|可选|备选|择一|任[一选意]|并将|另行|移交|机动采购|零散采购"
    r"|由.{1,12}(?:确定|指定|选择|选定|挑选)"
)
EXPLICIT_PREREQUISITE = re.compile(r"(?:交货|供货|交付|到货)(?:的)?前提\s*:")
DELIVERY_LIMIT_SUBJECT = re.compile(
    r"交期|约定的?日期|(?:交货|交付|供货|到货)(?:截止)?(?:日期|时间|期限|义务)"
    r"|[上下](?:一)?[条项款].{0,8}(?:交货|交付|供货|到货|期限)|第[\d零一二三四五六七八九十]+[条项款]"
)
DELIVERY_LIMIT = re.compile(
    r"另议|另行|仅|只适用|为(?:准|条件)|前提|生效|方可|才可|须待|不得"
    r"|取消|终止|调整|变更|改为|延后|延期|顺延|推迟|暂停|不(?:再)?适用|须在[^。]{1,30}后"
)
DELIVERY_MODAL = r"(?:不得|不能|方可|才可|才能)(?:开始)?\s*"
DIRECT_DELIVERY_LIMIT = rf"{DELIVERY_MODAL}(?:向{BUYER})?(?:{DELIVERY.pattern})"
ITEM_REFERENCE_NUMBER = r"\d{1,3}|[零一二三四五六七八九十]{1,3}"
DELIVERY_ITEM_REFERENCE = re.compile(rf"第({ITEM_REFERENCE_NUMBER})[项款]")
DELIVERY_ARTICLE_PREFIX = re.compile(r"^第\s*[\d零〇一二三四五六七八九十百千]+\s*[篇编章节条]\s*")
DELIVERY_ITEM_SUBJECT = re.compile(
    rf"(?:(?:甲乙)?双方(?:同意|确认|决定|约定|协商一致)\s*)?(?:将\s*)?"
    rf"(?:{SELLER})?(?:{DELIVERY_MODAL})?"
    rf"(?:上述|前述)?{DELIVERY_ITEM_REFERENCE.pattern}"
    rf"(?:(?:、|和|与|及){DELIVERY_ITEM_REFERENCE.pattern})*"
)
DELIVERY_CLAUSE_BOUNDARY = re.compile(
    r"[,，。;；]|(?<!\d)\.|\.(?!\d)"
    rf"|[且并但]\s*(?=(?:[上下](?:一)?[条项款]"
    rf"|(?:{SELLER})?{DELIVERY_MODAL}(?:[上下](?:一)?[条项款]"
    rf"|第(?:{ITEM_REFERENCE_NUMBER})[项款](?:{DELIVERY.pattern})"
    rf"|(?:向{BUYER})?(?:{DELIVERY.pattern})"
    rf"(?!(?:上述|前述|所述|该批?|本批?|这些|相关|同批)?货物(?=\s*[,.，。;；]|$))"
    rf"{DELIVERY_GOODS}(?=[,.，。;；]|$))"
    rf"|{DELIVERY_GOODS}的?{DELIVERY_LIMIT_LABEL}))"
)
DELIVERY_CONDITION_BOUNDARY = re.compile(
    rf"(?<=[后时])\s*(?=(?:上述|前述)?第[\d零一二三四五六七八九十]+[项款]"
    rf"的?{DELIVERY_LIMIT_LABEL}\s*(?:由(?:甲乙)?双方\s*)?"
    r"(?:顺延|延期|暂停|推迟|延后|另行|改为|取消|终止|不得|方可|才可))"
)
DATE_BASIS = re.compile(r"(?:以(?!后|前|内|上|下|来)|按照|依照)[^。；;]+?为(?:准|依据|条件)")
PREVIOUS_ITEM_REFERENCE = re.compile(r"上(?:一)?[条项款]")
NEXT_ITEM_REFERENCE = re.compile(r"下(?:一)?[条项款]")
OTHER_ITEM_REFERENCE = re.compile(r"[上下](?:一)?[条项款]")
DELIVERY_LIMIT_LEAD = re.compile(
    rf"{DELIVERY_ITEM_REFERENCE.pattern}的?(?:{DELIVERY.pattern})(?:日期|时间|期限|义务)?[,，]?"
)
USAGE_END = re.compile(r"(?:具备|满足)(?:使用|投用)条件\s*[。.;；]?$")
UPPER_DIGITS = "零壹贰叁肆伍陆柒捌玖"
UPPER_DIGIT = f"[{UPPER_DIGITS[1:]}]"
UPPER_AMOUNT_GROUP = re.compile(
    rf"({UPPER_DIGIT}仟)?零?({UPPER_DIGIT}佰)?零?({UPPER_DIGIT}拾)?零?({UPPER_DIGIT})?"
)


class Fact(BaseModel):
    field: str
    label: str
    value: str | None = None
    reason: str
    evidence: list[SourceLine] = Field(default_factory=list)
    context: list[SourceLine] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    printed_value: str | None = None
    calculation_source: list[SourceLine] = Field(default_factory=list)
    calculation_conflict: bool = False
    conflicting_evidence: bool = False
    status: str = "PENDING"
    continuation_confirmed: bool = False
    goods_owner: str | None = None


@dataclass(frozen=True)
class CandidateLine:
    text: str
    sources: list[SourceLine]


def quality_issue(
    sources: list[SourceLine], *, minimum_confidence: float = CONFIDENCE,
) -> str | None:
    if not sources:
        return "未定位到字段原文"
    if any(line.red_ratio >= STAMP_RATIO for line in sources):
        return "原文区域疑似章印盖字"
    if any(line.crossed_out for line in sources):
        return "原文疑似有划线或手写标记覆盖"
    if any(line.review_required or line.scan_whole_line for line in sources):
        return "扫描件关键值须对照原件核准"
    if any(line.confidence < minimum_confidence for line in sources):
        return "原文识别置信度不足"
    return None


def fact(
    field: str,
    label: str,
    value: str | None,
    sources: list[SourceLine],
    *,
    context: list[SourceLine] | None = None,
    reason: str | None = None,
    dependencies: list[str] | None = None,
    minimum_confidence: float = CONFIDENCE,
) -> Fact:
    problem = reason or quality_issue(sources, minimum_confidence=minimum_confidence)
    if problem is None and critical_field(field) and any(line.from_scan for line in sources):
        problem = "扫描件关键值须对照原件核准"
    return Fact(
        field=field,
        label=label,
        value=None if problem else value,
        reason=problem
        or ("识别清晰，已用于取材，可抽查" if value is not None else "原文缺少可核对的值"),
        evidence=sources,
        context=context or [],
        dependencies=dependencies or [],
        calculation_source=sources if dependencies else [],
        status="READY" if value is not None and problem is None else "PENDING",
    )


def normalized(text: str) -> str:
    return normalize("NFKC", text).strip()


def page_lines(page: RecognitionPage) -> list[CandidateLine]:
    # 仅拼合同文字中的短标签与同一行紧挨的取值。每个原框仍独立保留。
    lines = sorted(page.lines, key=lambda line: (line.bbox[1], line.bbox[0]))
    merged = []
    for line in lines:
        text = normalized(line.text)
        sources = [line]
        if page.source == "LOCAL_CPU" and ends_with_contract_number_label(text):
            neighbors = adjoining_number_values(line, lines)
            sources.extend(neighbors)
            text = number_anchor_text(text).rstrip(":") + ":"
            if len(neighbors) == 1:
                text += number_anchor_text(neighbors[0].text)
        elif text.endswith(":"):
            x1, y1, x2, y2 = line.bbox
            neighbor = min(
                (
                    other
                    for other in lines
                    if 0 <= other.bbox[0] - x2 <= 0.04
                    and min(y2, other.bbox[3]) - max(y1, other.bbox[1]) >= (y2 - y1) * 0.55
                ),
                key=lambda other: other.bbox[0],
                default=None,
            )
            if neighbor is not None and x1 < neighbor.bbox[0]:
                text += normalized(neighbor.text)
                sources.append(neighbor)
        merged.append(CandidateLine(text, sources))
    return merged


def key_for_goods(name: str, attribute: str) -> str:
    # 保留兼容的备件字段，其余货物按名称建立独立身份，避免串行或串项计算。
    prefix = "spare" if name == "备件" else "goods_" + sha256(name.encode()).hexdigest()[:20]
    return f"{prefix}_{attribute}"


def monetary_value(text: str, *, percent: bool = False) -> str | None:
    unit = "%" if percent else r"(?:万元|元)"
    match = re.fullmatch(rf"\s*[:=]?\s*([¥￥]?)\s*({NUMBER})\s*({unit})\s*[。.;；]?", text)
    if match is None:
        return None
    _, digits, suffix = match.groups()
    amount = Decimal(digits.replace(",", ""))
    if percent:
        return str(amount / 100) if amount <= 100 else None
    return str(amount * (10000 if suffix == "万元" else 1))


def calculated_amount(
    field: str,
    label: str,
    terms: str,
    sources: list[SourceLine],
    dependencies: list[str],
    formula: str,
) -> Fact:
    segments = [segment.strip() for segment in terms.split("=")]
    printed = next(
        (
            value
            for segment in segments
            if (
                value := monetary_value(re.sub(r"\s*\((?:含税|不含税)\)\s*[。.;；]?$", "", segment))
            )
            is not None
        ),
        None,
    )
    correct_formula = sum(
        re.fullmatch(formula, segment) is not None for segment in segments
    ) == 1 and (len(segments) == 1 or (len(segments) == 2 and printed is not None))
    result = fact(field, label, None, sources, dependencies=dependencies)
    result.calculation_conflict = not correct_formula and (printed is None or len(segments) != 1)
    result.printed_value = printed
    return result


def commercial_fact(line: CandidateLine) -> Fact | None:
    text, sources = line.text, line.sources
    for field, label, prefix in (
        (
            "contract_total",
            LABELS["contract_total"],
            r"(?:本合同)?(?:合同总金额|合同总价|合同总额|合同金额)",
        ),
        ("advance_rate", LABELS["advance_rate"], r"(?:预付款|预付)(?:比例|比率)"),
        ("advance_payment", LABELS["advance_payment"], r"预付款(?:金额)?"),
    ):
        match = re.fullmatch(rf"{prefix}\s*([:=].*|\d.*)", text)
        if match is None:
            continue
        tail = match[1].lstrip(":= ").strip()
        if field == "advance_payment" and re.search(
            r"(?:合同总金额|合同总价|合同总额|合同金额|预付款比例|预付比例|乘以|[×*])", tail
        ):
            return calculated_amount(
                field,
                label,
                tail,
                sources,
                ["contract_total", "advance_rate"],
                r"(?:合同总金额|合同总价|合同总额|合同金额)\s*(?:[×xX*]|乘以)\s*(?:预付款|预付)(?:比例|比率)",
            )
        value = monetary_value(tail, percent=field == "advance_rate")
        return fact(field, label, value, sources)

    entry = re.fullmatch(
        r"(?P<goods>[^:=，。；;]{1,40}?)(?P<kind>数量|单价|小计)\s*(?P<delimiter>[:=【\[])?\s*(?P<tail>.*)",
        text,
    )
    if entry is None:
        return None
    goods, kind, tail = (entry[name].strip() for name in ("goods", "kind", "tail"))
    if entry["delimiter"] not in {":", "="}:
        if kind == "小计" or (tail and not re.match(r"^[\d¥￥(【]", tail)):
            return None
        attribute = "quantity" if kind == "数量" else "unit_price"
        return fact(key_for_goods(goods, attribute), f"{goods}{kind}", None, sources)
    if goods in {"本期", "合计", "其他", "其中"} or re.search(r"\d|[与和及、]", goods):
        return None
    quantity, unit_price = key_for_goods(goods, "quantity"), key_for_goods(goods, "unit_price")
    if kind == "数量":
        number = re.fullmatch(
            rf"({NUMBER})\s*(台|件|套|只|个|箱|支|组|批|吨|千克|米)\s*[。.]?", tail
        )
        value = None if number is None else str(Decimal(number[1].replace(",", "")))
        return fact(quantity, f"{goods}数量", value, sources)
    if kind == "单价":
        return fact(unit_price, f"{goods}单价", monetary_value(tail), sources)
    quoted = re.escape(goods)
    return calculated_amount(
        key_for_goods(goods, "subtotal"),
        f"{goods}小计",
        tail,
        sources,
        [quantity, unit_price],
        rf"{quoted}数量\s*(?:[×xX*]|乘以)\s*{quoted}单价",
    )


CONTRACT_ID_VALUE = re.compile(r"[^\W_][\w./\-]{0,119}")
UNSPECIFIED_NUMBER = {
    "无", "無", "空", "未知", "暂无", "暫無", "同上", "不明", "不详", "不詳",
    "见附件", "見附件", "不适用", "不適用", "免填",
}
UNSPECIFIED_CODE = {
    "NA", "TBD", "NONE", "NULL", "UNKNOWN", "NOTAVAILABLE", "NOTAPPLICABLE", "PENDING",
    "UNASSIGNED", "TOBEASSIGNED", "TOBEDETERMINED", "TOBEFILLED", "TOBECONFIRMED",
    "TBA", "TBC", "UNDERREVIEW", "AWAITINGAPPROVAL", "NOTASSIGNED",
    "PROCESSING", "INPROGRESS", "UNDERPROCESSING", "REJECTED", "AWAITINGREVIEW",
    "QUEUED", "WAITING", "ONHOLD", "ONQUEUE", "SCHEDULED", "DEFERRED", "AWAITING",
}
NUMBER_NAME = r"(?:[编編][号號码碼]|[号號][码碼]?|代[号號])"
NUMBER_ASSIGNMENT = (
    r"(?:分配|生成|[创創]建|[下核派分][发發]|派[号號]|取[号號]|[编編]制|填[报報]|[发發][布放]|"
    r"[审審]批|[复複覆]核)"
)
MISSING_NUMBER = (
    r"(?:尚|[暂暫]|仍|[还還])?(?:[无無]|缺少?|"
    rf"(?:未|[没沒]有?|待)[\u3400-\u9fff]{{0,6}}{NUMBER_ASSIGNMENT})"
)
NUMBER_WORKFLOW = (
    rf"(?:{NUMBER_ASSIGNMENT}|申[请請领領]|受理|[处處]理|[办辦]理|[审審][批核]|"
    r"[编編][号號]|核[对對准準]|[确確][认認]|[录錄]入|登[记記]|[备備]案|校[验驗]|批[复復覆准]|答[复復覆]|[审審]定|同步)"
)
NUMBER_UNFINISHED = r"(?:尚|[暂暫]|仍|[还還])?(?:未|[没沒]有?|待|等[待候])"
NUMBER_ACTIVE = r"(?:正在?|(?:尚|[暂暫]|仍|[还還])(?:在|[处處][于於])|[处處][于於])"
NUMBER_DECLINED = r"(?:[驳駁]回|退回|撤回|撤[销銷]|[拒谢謝][绝絕]|不予|作[废廢])"
NUMBER_WAITING = (
    r"(?:排[队隊](?!中心)|候[审審核批]|[暂暫][停缓緩挂掛]|[挂掛]起|[搁擱]置|延期|[缓緩][办辦]|等[待候]|稍候)"
)
NUMBER_ASPECT = (
    rf"(?:目前|[当當]前|[现現]在|[届屆][时時]|已(?:[经經])?|尚|仍|[暂暫]|[还還]|"
    rf"{NUMBER_ACTIVE}|{NUMBER_UNFINISHED})"
)
NUMBER_ASPECT_LINK = r"(?:[在由从從经經]|[处處][于於]|[进進]入|[转轉][入为為])?"
NUMBER_SYSTEM_NAME = r"[A-Za-z][A-Za-z0-9]*(?:[./_-][A-Za-z0-9]+)*"
NUMBER_PROCESS_LOCATION = rf"(?:[^\W_]{{1,24}}[中内內上里裏]|{NUMBER_SYSTEM_NAME})"
NUMBER_PHASE_WORD = r"(?:中(?![心控])|[阶階]段|[状狀][态態])"
NUMBER_PHASE = rf"{NUMBER_PHASE_WORD}(?=$|[./_-]|(?:[之以]?[后後前]|[仍尚又待已]))"
NUMBER_STEP = rf"(?:{NUMBER_WAITING}|{NUMBER_WORKFLOW})"
NUMBER_STEP_LINK = (
    r"(?:随[后後]|隨後|然[后後]|[之以]?[后後]|[并並]且?|[继繼][续續]|再|[转轉][入为為]|[进進]入|[开開]始){0,3}"
)
NUMBER_ACTOR_STEP = rf"(?:由|[经經]|交由?|提交[给給])[\w./-]{{1,80}}?{NUMBER_WORKFLOW}"
NUMBER_PROCESS_NOTE = re.compile(
    # 时态、地点及明确的执行方可以说明操作。组织名里分散的动词不能组成说明。
    rf"{NUMBER_ASPECT}{NUMBER_ASPECT_LINK}(?:{NUMBER_PROCESS_LOCATION}{NUMBER_ASPECT_LINK})?"
    rf"(?:{NUMBER_STEP}|{NUMBER_ACTOR_STEP})|"
    rf"{NUMBER_ASPECT}[\w./-]{{0,40}}?{NUMBER_STEP}{NUMBER_PHASE}|"
    rf"{NUMBER_WAITING}{NUMBER_STEP_LINK}(?:{NUMBER_PHASE}|{NUMBER_STEP}|"
    rf"{NUMBER_PHASE_WORD}{NUMBER_STEP_LINK}(?:{NUMBER_STEP}|{NUMBER_ACTOR_STEP})|"
    rf"{NUMBER_UNFINISHED}[^\W_]{{0,24}}?{NUMBER_WORKFLOW})"
)
NUMBER_IN_PROGRESS = (
    # 以等待状态开头的整段是流程说明，后续等待事项不会使它成为合同编号。
    rf"{NUMBER_ASPECT}{{0,3}}{NUMBER_ASPECT_LINK}{NUMBER_WAITING}\w*|"
    r"(?:正在|(?:尚|[暂暫]|仍|[还還])(?:在|未|[没沒]有?))[\u3400-\u9fff]{1,20}|"
    rf"(?:{NUMBER_UNFINISHED}|{NUMBER_ACTIVE})[\u3400-\u9fff]{{0,8}}{NUMBER_WORKFLOW}[\u3400-\u9fff]{{0,8}}|"
    rf"{NUMBER_WORKFLOW}[\u3400-\u9fff]{{0,8}}"
    rf"(?:中|[阶階]段|(?:{NUMBER_DECLINED}|{NUMBER_WAITING}|{NUMBER_UNFINISHED}|{NUMBER_ACTIVE})[\u3400-\u9fff]{{0,10}})"
)
UNRESOLVED_NUMBER = re.compile(
    rf"{NUMBER_IN_PROGRESS}|"
    r"(?:待|尚待|有待|等[待候]|[暂暫]待|需|尚未|[暂暫]未|[还還]未|未)"
    r"[\u3400-\u9fff]{0,8}[填补補定确確核覆审審批查登签簽提录錄编編生设設分完处處校验驗申办辦发發领領]"
    r"[\u3400-\u9fff]{0,8}|"
    rf"{MISSING_NUMBER}[\u3400-\u9fff]{{0,8}}{NUMBER_NAME}|"
    rf"[\u3400-\u9fff]{{0,8}}{NUMBER_NAME}(?:目前)?(?:{MISSING_NUMBER}|{NUMBER_IN_PROGRESS})|"
    r"不[适適]用[于於][\u3400-\u9fff]{1,8}"
)


def valid_contract_number(value: str) -> bool:
    marker = re.sub(r"[\W_]+", "", value)
    return (
        CONTRACT_ID_VALUE.fullmatch(value) is not None
        and marker not in UNSPECIFIED_NUMBER and marker.upper() not in UNSPECIFIED_CODE
        and UNRESOLVED_NUMBER.fullmatch(marker) is None
        and NUMBER_PROCESS_NOTE.search(value) is None
    )


def scan_text_fact(line: CandidateLine, *, hold_critical: bool = False) -> Fact | None:
    label, separator, value = line.text.partition(":")
    if not separator:
        return None
    label, value = label.strip(), value.strip().rstrip("。")
    reason = None
    if hold_critical:
        reason = quality_issue(line.sources) or "扫描件关键值须对照原件核准"
    if ends_with_contract_number_label(label):
        value = number_anchor_text(value)
        return fact(
            "contract_number", "合同编号", value if valid_contract_number(value) else None,
            line.sources, reason=reason,
        )
    if label in {"签订日期", "签署日期", "签订时间"}:
        token = DATE.fullmatch(value)
        return fact(
            "signed_date", "签订日期", calendar_value(token) if token else None,
            line.sources, reason=reason,
        )
    if field := DESCRIPTION_LABELS.get(label):
        valid = 1 <= len(value) <= 160 and not CRITICAL_TEXT.search(canonical_scan_text(value))
        return fact(
            field, label, value if valid else None, line.sources,
            reason=None if valid else "描述含关键值或缺少清晰文字，需对照原件核准",
            minimum_confidence=DESCRIPTION_CONFIDENCE,
        )
    return None


def calendar_value(match: re.Match[str]) -> str | None:
    try:
        return date(int(match["year"]), int(match["month"]), int(match["day"])).isoformat()
    except ValueError:
        return None


def explicit_due_date(text: str, token: re.Match[str], *, endpoint: bool) -> bool:
    before = text[: token.start()].strip()
    after = text[token.end() :].strip().rstrip("。.")
    # 自动提取只采纳明确日期标签、直接义务以及写明的全部供货截止。
    if re.fullmatch(r"(?:约定)?(?:交货|到货|交付|供货)(?:日期|时间|期限)\s*:", before):
        return after == ""
    action = r"(?:交货|交付|供货|到货|送达)(?:完毕|完成)?"
    party = r"(?:双方|甲方|乙方|买方|卖方|供方|承运人|供应商)"
    obligation = re.fullmatch(r"(.*?)\s*(?:应当?|须|必须|约定)(?:在|于)", before)
    if obligation and re.fullmatch(rf"(?:前\s*)?{action}", after):
        subject = re.sub(rf"^{party}\s*", "", obligation[1])
        if not subject or re.fullmatch(r"\s*(?:专用)?(?:备件|货物|设备|产品|材料|物料)", subject):
            return True
        # 具名主语应当以可识别的货物名词结尾，带条件的小句留给人工核对。
        named = SCOPED_GOODS.fullmatch(subject)
        return named is not None and QUALIFIED_GOODS.search(named["name"]) is None
    return endpoint and not before and re.fullmatch(rf"前\s*{action}", after) is not None


def delivery_fact(line: CandidateLine, title: SourceLine | None) -> Fact | None:
    text, sources = line.text, line.sources
    if DATE.search(text) and re.search(
        r"(?:实际|实到|已于).{0,18}(?:到货|送达)|(?:到货|送达).{0,12}实际", text
    ):
        return fact(
            "actual_arrival_date",
            LABELS["actual_arrival_date"],
            None,
            sources,
            reason="实际到货记录，需核对收货原文",
        )
    if not DELIVERY.search(text) or OTHER_DATE.search(text):
        return None
    context = [title] if title and title.page_no >= sources[0].page_no - 1 else []
    dates = list(DATE.finditer(text))
    if dates:
        endpoint = bool(END_ACTION.search(text))
        key = "completion_deadline" if endpoint else "delivery_date"
        value = calendar_value(dates[0])
        reason = None
        if (
            len(dates) != 1
            or len(DELIVERY.findall(text)) > 1
            or CONDITION_CONTEXT.search(text)
            or re.search(
                r"(?:否则|若|如(?:果|遇|需|有|经|因|能|未|不)|仅当|只有|一旦|倘|假如|必要时|按需"
                r"|是否|以前提|为前提|方可|才可|以.{1,30}为准|预计|暂定|计划|拟于|视.{0,20}而定"
                r"|或|除非|不少于|不低于"
                r"|无须|无需|不须|不必|不用|不应|不得|不能|免于|免除|取消|不再|不承担|不作为|不作承诺"
                r"|未.{0,5}(?:约定|确定|商定|承诺|确认|明确|决定)|不.{0,5}(?:约定|承诺|要求|适用)"
                r"|最早|最晚|不早于|不晚于|起算|之日起|以后|之后|起至|截至)",
                text,
            )
        ):
            reason = "交货条件或多项义务需按原文分别核对"
        elif not explicit_due_date(text, dates[0], endpoint=endpoint):
            reason = "尚不能确定该日期为约定交货时间"
        elif re.search(r"(?:第[二三四五六七八九十\d]+批|分别|各批|另行)", text):
            reason = "需确认批次与日期的对应关系"
        return fact(key, LABELS[key], value, sources, context=context, reason=reason)
    if END_ACTION.search(text):
        return fact(
            "completion_deadline",
            LABELS["completion_deadline"],
            None,
            sources,
            context=context,
            reason="已找到截止义务原行，日期未能完整识别",
        )
    if re.search(r"(?:分批|分期|首批|最后一批)", text):
        return fact("delivery_batches", LABELS["delivery_batches"], text, sources, context=context)
    place = re.fullmatch(r"(?:交货|供货|交付|到货)地点\s*:\s*(.+?)\s*[。.]?", text)
    if place:
        value = place[1]
        unambiguous = not re.search(
            r"[、，,;；/及或与和]|以.+为准|指定|通知|另行|清单|更换", value
        ) and re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9-]{2,40}(?:仓库|库房|车间|厂区|收货点)", value)
        return fact(
            "delivery_place",
            LABELS["delivery_place"],
            value,
            sources,
            reason=None if unambiguous else "交货地点或所对应货物需按原文核对",
        )
    return None


def adjacent_clause_lines(prior: SourceLine, current: SourceLine) -> bool:
    left, top, right, bottom = prior.bbox
    next_left, next_top, next_right, _ = current.bbox
    overlap = min(right, next_right) - max(left, next_left)
    return (
        prior.page_no == current.page_no
        and 0 <= next_top - bottom <= min(0.035, 1.25 * (bottom - top))
        and abs(left - next_left) <= 0.08
        and overlap >= 0.6 * min(right - left, next_right - next_left)
    )


def upper_yuan(text: str) -> int | None:
    parts = text.split("万")
    if len(parts) > 2 or not parts[0]:
        return None
    total = 0
    for part in parts:
        group = UPPER_AMOUNT_GROUP.fullmatch(part)
        if group is None:
            return None
        total = total * 10000 + sum(
            UPPER_DIGITS.index(digit[0]) * scale
            for digit, scale in zip(group.groups(), (1000, 100, 10, 1), strict=True)
            if digit
        )
    return total


def valid_delivery_scope(scope: re.Match[str], tail: str) -> bool:
    goods = scope["goods"].strip()
    amount = monetary_value(scope["amount"] + scope["unit"])
    if (
        amount is None
        or Decimal(amount) <= 0
        or QUALIFIED_GOODS.search(goods)
        or DELIVERY.search(goods)
        or UNCERTAIN_TARGET.search(goods)
        or not 0 < Decimal(scope["rate"].replace(",", "")) <= 100
    ):
        return False
    if scope["upper"] and upper_yuan(scope["upper"]) != Decimal(amount):
        return False

    same_goods = rf"(?:(?:上述|前述|该批)?货物|{re.escape(goods)})"
    location = re.fullmatch(
        rf"将{same_goods}(?:按{BUYER}要求)?{AFTER_PREPARATION}(?:在|送至|运至)"
        rf"(?P<place>{PLACE}){AFTER_PREPARATION}(?:交货|交付|移交|供货|送达)"
        rf"\s*[,，]\s*{USAGE_REQUIREMENT}",
        tail,
    )
    return location is not None and not re.search(
        r"交货|交付|供货|送达|移交|送至|运至|并将|再将|另外|[与和及或]", location["place"]
    )


def heading_text(text: str) -> str:
    prefix = SUBSECTION_START.match(text) or ITEM_START.match(text)
    return text[prefix.end() :] if prefix else text


def delivery_section_heading(text: str) -> bool:
    heading = heading_text(text)
    return bool(
        TITLE.fullmatch(heading) or PAYMENT_TITLE.fullmatch(heading) or is_section_heading(text)
    )


def restricts_delivery(text: str) -> bool:
    return bool(
        EXPLICIT_PREREQUISITE.search(text)
        or re.search(DIRECT_DELIVERY_LIMIT, text)
        or (DELIVERY_LIMIT_SUBJECT.search(text) and DELIVERY_LIMIT.search(text))
    )


def named_delivery_goods(text: str) -> str | None:
    subject = re.match(
        rf"(?:(?:同时|且|并|但)\s*[,，]?\s*)?(?:本项目|本合同)?"
        rf"(?P<goods>{DELIVERY_GOODS})"
        rf"(?:分批|分期|实际|实到|的?{DELIVERY_LIMIT_LABEL}"
        rf"|{DIRECT_DELIVERY_LIMIT})",
        heading_text(text),
    ) or re.search(rf"{DIRECT_DELIVERY_LIMIT}(?P<goods>{DELIVERY_GOODS})\s*(?:[,.，。;；]|$)", text)
    if subject:
        goods = re.sub(r"^(?:上述|前述|所述)\s*", "", subject["goods"])
        if not re.search(r"货物|上述|前述|[与和及或]", goods):
            return goods
    return None


def item_number(text: str) -> int | None:
    if text.isdecimal():
        return int(text)
    digits = "零一二三四五六七八九"
    if re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?", text):
        tens, units = text.split("十")
        return (digits.index(tens) if tens else 1) * 10 + (digits.index(units) if units else 0)
    return digits.index(text) if len(text) == 1 and text in digits else None


def limits_scoped_goods(
    line: CandidateLine, current: CandidateLine, goods: str, other_ref: re.Pattern[str]
) -> bool:
    if not restricts_delivery(line.text):
        return False
    # 按限制所在的分句核对主语，借用另一项的日期并不改变本句约束的货物。
    text = DELIVERY_ARTICLE_PREFIX.sub("", heading_text(line.text), count=1)
    clauses = [
        clause.strip()
        for sentence in DELIVERY_CLAUSE_BOUNDARY.split(text)
        for clause in delivery_condition_clauses(sentence)
        if restricts_delivery(clause)
    ]
    return any(
        limits_delivery_subject(clause, current.text, goods, other_ref)
        for clause in (clauses or [text])
    )


def delivery_condition_clauses(text: str) -> list[str]:
    # 「以……为准」内部的时间和条款编号只是依据，完整保留后再核对归属。
    bases = [match.span() for match in DATE_BASIS.finditer(text)]
    start = 0
    clauses = []
    for boundary in DELIVERY_CONDITION_BOUNDARY.finditer(text):
        if not any(left < boundary.start() < right for left, right in bases):
            clauses.append(text[start : boundary.start()])
            start = boundary.end()
    clauses.append(text[start:])
    return clauses


def limits_delivery_subject(
    text: str, current: str, goods: str, other_ref: re.Pattern[str]
) -> bool:
    item = ITEM_START.match(current)
    subject_ref = DELIVERY_ITEM_SUBJECT.match(text)
    if item and subject_ref:
        number = item_number(item[0].strip(" 、.()"))
        targets = {
            item_number(reference) for reference in DELIVERY_ITEM_REFERENCE.findall(subject_ref[0])
        }
        if number is not None and None not in targets:
            return number in targets
    subject = named_delivery_goods(text)
    if subject:
        return (
            goods in subject
            or subject in goods
            or re.search(r"(?:上述|前述|本条)(?:的)?(?:交期|交货期限)", text) is not None
        )
    return not (other_ref.match(text) or re.search(rf"{DELIVERY_MODAL}{other_ref.pattern}", text))


def preceding_clause_limits_delivery(
    line: CandidateLine, current: CandidateLine, section: SourceLine | None, goods: str
) -> bool:
    if restricts_delivery(line.text):
        return limits_scoped_goods(line, current, goods, PREVIOUS_ITEM_REFERENCE)
    if CONDITION_CONTEXT.search(line.text):
        return True
    if line.sources[0] is section:
        return False
    prior_item = ITEM_START.match(line.text)
    current_item = ITEM_START.match(current.text)
    if prior_item and current_item and prior_item[0].strip() != current_item[0].strip():
        return False
    # 独立字段的质量只决定该字段是否送核。
    return commercial_fact(line) is None and delivery_fact(line, None) is None


def delivery_limit_sources(line: CandidateLine) -> list[SourceLine]:
    if len(line.sources) == 1:
        return line.sources
    ending = re.split(r"[。！？;；]|(?<!\d)\.|\.(?!\d)", normalized(line.sources[0].text))[-1]
    independent_intro = re.search(
        r",\s*(?:(?:另外|另|此外)\s*,|另列|另行列出)\s*[^:]{1,32}(?:规格|参数|清单)如下\s*:$",
        ending,
    )
    if EXPLICIT_PREREQUISITE.search(ending) and independent_intro is None:
        return line.sources
    # 邻接框可能包含独立的量价字段，只引用组成当前限制的原框。
    return [
        source
        for source in line.sources
        if restricts_delivery(normalized(source.text))
        or commercial_fact(CandidateLine(normalized(source.text), [source])) is None
    ]


def delivery_paragraph(
    lines: list[CandidateLine], index: int, section: SourceLine | None
) -> tuple[Fact, int] | None:
    first = lines[index]
    if len(first.sources) != 1 or not PARTY_START.match(first.text):
        return None
    sources = list(first.sources)
    end = index + 1
    for next_index in range(end, len(lines)):
        line = lines[next_index]
        continues = CONTINUES_SENTENCE.match(line.text.removeprefix("同时").lstrip(" ,，"))
        restriction = restricts_delivery(line.text)
        if (
            len(line.sources) != 1
            or ITEM_START.match(line.text)
            or delivery_section_heading(line.text)
            or not adjacent_clause_lines(sources[-1], line.sources[0])
            or (continues is None and not restriction and commercial_fact(line) is not None)
        ):
            break
        prior = sources[-1]
        if normalized(prior.text).endswith(("。", ".")) or USAGE_END.search(
            normalized(sources[-2].text + prior.text if len(sources) > 1 else prior.text)
        ):
            independent = delivery_fact(line, None)
            if restriction and (
                named_delivery_goods(line.text)
                or DELIVERY_ITEM_REFERENCE.search(line.text)
                or NEXT_ITEM_REFERENCE.search(line.text)
            ):
                accumulated = normalized("".join(source.text.strip() for source in sources))
                current_opening = OBLIGATION_START.match(accumulated)
                if current_opening:
                    current_scope = DELIVERY_SCOPE.match(accumulated, current_opening.end())
                    if current_scope and not limits_scoped_goods(
                        line, first, current_scope["goods"].strip(), NEXT_ITEM_REFERENCE
                    ):
                        break
            if (
                independent
                and independent.field in {"delivery_batches", "actual_arrival_date"}
                and not line.text.startswith("否则")
            ):
                break
            if not restriction and continues is None:
                current = line.sources[0]
                # 句号后的重新缩进或明显加宽的行距是段落边界。
                if (
                    independent
                    or current.bbox[0] - prior.bbox[0] > 0.025
                    or (
                        len(sources) > 1
                        and current.bbox[1] - prior.bbox[1]
                        > 1.6 * (prior.bbox[1] - sources[-2].bbox[1])
                    )
                ):
                    break
        sources.append(line.sources[0])
        end += 1
    if len(sources) < 2:
        return None

    last_clause_source = sources[-1]
    quote = "".join(source.text.strip() for source in sources)
    # 只截去明确的违约后果。期限另行约定等句子仍须参与核对。
    remedy = re.search(r"。\s*否则", quote)
    if remedy and CONTRACT_REMEDY.fullmatch(normalized(quote[remedy.start() + 1 :])):
        quote = quote[: remedy.start() + 1]
        remaining = len(quote)
        quoted_sources = []
        for source in sources:
            text = source.text.strip()
            if len(text) >= remaining:
                quoted_sources.append(
                    source
                    if len(text) == remaining
                    else source.model_copy(update={"text": text[:remaining]})
                )
                break
            quoted_sources.append(source)
            remaining -= len(text)
        sources = quoted_sources

    text = normalized(quote)
    opening = OBLIGATION_START.match(text)
    if opening is None or not (END_ACTION.search(text) and "到货率" in text):
        return None
    context = [section] if section and DELIVERY.search(section.text) else []
    scope = DELIVERY_SCOPE.match(text, opening.end())
    reason = quality_issue(sources)
    if reason is None and (
        (section is not None and OTHER_DATE.search(section.text))
        or scope is None
        or not valid_delivery_scope(scope, text[scope.end() :])
    ):
        reason = "需按整段核对交货标的、期限和适用限制"
    if reason is None and scope is not None:
        goods = scope["goods"].strip()
        if index:
            prior = lines[index - 1]
            if adjacent_clause_lines(
                prior.sources[0], sources[0]
            ) and preceding_clause_limits_delivery(prior, first, section, goods):
                reason = "相邻原文包含交货前提，需核对完整条款"
                context.extend(delivery_limit_sources(prior))
        previous = last_clause_source
        following_index = end
        previous_is_other_item = False
        while following_index < len(lines):
            following = lines[following_index]
            following_index += 1
            if not adjacent_clause_lines(previous, following.sources[0]):
                break
            following_text = heading_text(following.text)
            article = DELIVERY_ARTICLE_PREFIX.match(following_text)
            if delivery_section_heading(following.text):
                if not article:
                    break
                text = following_text[article.end() :]
                if not (
                    restricts_delivery(text)
                    and (
                        named_delivery_goods(text)
                        or DELIVERY_ITEM_REFERENCE.search(text)
                        or OTHER_ITEM_REFERENCE.search(text)
                        or EXPLICIT_PREREQUISITE.search(text)
                    )
                ):
                    break
            if following_index < len(lines) and DELIVERY_LIMIT_LEAD.fullmatch(
                heading_text(following.text)
            ):
                tail = lines[following_index]
                if (
                    restricts_delivery(following.text + tail.text)
                    and not ITEM_START.match(tail.text)
                    and adjacent_clause_lines(following.sources[-1], tail.sources[0])
                ):
                    following = CandidateLine(
                        following.text + tail.text, following.sources + tail.sources
                    )
                    following_index += 1
            other_ref = OTHER_ITEM_REFERENCE if previous_is_other_item else NEXT_ITEM_REFERENCE
            if limits_scoped_goods(following, first, goods, other_ref):
                reason = reason or "后续条款限制了本段的交货期限，需核对"
                context.extend(delivery_limit_sources(following))
                if article or ITEM_START.match(following.text):
                    previous_is_other_item = False
            else:
                independent = delivery_fact(following, None)
                restriction = restricts_delivery(following.text)
                if independent is None and not restriction and commercial_fact(following) is None:
                    break
                previous_is_other_item = previous_is_other_item or bool(
                    (article or ITEM_START.match(following.text)) and (independent or restriction)
                )
            previous = following.sources[-1]
    return (
        fact(
            "completion_deadline",
            LABELS["completion_deadline"],
            calendar_value(opening),
            sources,
            context=context,
            reason=reason,
        ),
        end,
    )


def table_context(
    page: RecognitionPage, parameter: SourceLine, *, preceding: bool
) -> list[SourceLine]:
    for table in page.tables:
        matched = next(
            (
                cell
                for cell in table.cells
                if normalized(cell.text) == normalized(parameter.text)
                and cell.bbox
                and abs(cell.bbox[1] - parameter.bbox[1]) < 0.012
            ),
            None,
        )
        if matched is None:
            continue
        relevant = [
            cell
            for cell in table.cells
            if cell.bbox
            and (
                cell.header
                or (
                    cell.column_start < matched.column_start
                    and (
                        cell.row_start <= matched.row_start < cell.row_end
                        if preceding
                        else cell.row_start == matched.row_end
                    )
                )
            )
        ]
        return [
            line
            for line in page.lines
            for cell in relevant
            if cell.bbox
            and normalized(cell.text) == normalized(line.text)
            and abs(cell.bbox[1] - line.bbox[1]) < 0.012
            and abs(cell.bbox[0] - line.bbox[0]) < 0.012
        ]
    return []


def continuation(pages: list[RecognitionPage]) -> list[Fact]:
    rows = []
    last_header = None
    linked_section = None
    for prior, following in pairwise(pages):
        left = sorted(prior.lines, key=lambda line: (line.bbox[1], line.bbox[0]))
        right = sorted(following.lines, key=lambda line: (line.bbox[1], line.bbox[0]))
        last_header = next(
            (line for line in reversed(left) if HEADER.search(line.text)), last_header
        )
        if not last_header:
            linked_section = None
            continue
        prior_parameters = [(line, PARAMETER.match(line.text)) for line in left]
        next_parameters = [(line, PARAMETER.match(line.text)) for line in right]
        prior_row = next(((line, hit) for line, hit in reversed(prior_parameters) if hit), None)
        next_row = next(((line, hit) for line, hit in next_parameters if hit), None)
        if prior_row is None or next_row is None:
            linked_section = None
            continue
        before, before_hit = prior_row
        after, after_hit = next_row
        previous_section = last_section_before(left, before.bbox[1]) or linked_section
        if (
            int(after_hit[1]) != int(before_hit[1]) + 1
            or abs(before.bbox[0] - after.bbox[0]) > 0.08
            or annex_begins_after(left, before.bbox[3])
            or any(
                line.bbox[1] < after.bbox[1] and is_section_boundary(line.text, previous_section)
                for line in right
            )
        ):
            linked_section = None
            continue
        linked_section = last_section_before(right, after.bbox[1]) or previous_section
        previous_item = next(
            (
                line
                for line in reversed(left)
                if line.bbox[1] < before.bbox[1]
                and line.bbox[0] < before.bbox[0]
                and GOODS_ROW.match(line.text)
            ),
            None,
        )
        next_item = next(
            (line for line in right if line.bbox[0] < after.bbox[0] and GOODS_ROW.match(line.text)),
            None,
        )
        context = list(
            dict.fromkeys(
                line.model_dump_json()
                for line in (
                    before,
                    last_header,
                    previous_item,
                    next_item,
                    *table_context(prior, before, preceding=True),
                    *table_context(following, after, preceding=False),
                )
                if line is not None
            )
        )
        field = "parameter_continuation" if not rows else f"parameter_continuation_{prior.page_no}"
        rows.append(
            fact(
                field,
                LABELS["parameter_continuation"],
                None,
                [after],
                context=[SourceLine.model_validate_json(line) for line in context],
                reason="相邻页参数编号连续，需分别确认文字续接和货物归属",
            )
        )
    return rows


def extract(pages: list[RecognitionPage]) -> list[Fact]:
    occurrences: dict[str, list[Fact]] = defaultdict(list)
    delivery_limit_boxes: set[int] = set()
    title = None
    section = None
    for page in pages:
        lines = page_lines(page)
        paragraph_end = 0
        for index, line in enumerate(lines):
            if index < paragraph_end:
                continue
            delivery_title = TITLE.fullmatch(heading_text(line.text))
            if delivery_section_heading(line.text):
                section = line.sources[0]
            if delivery_title:
                title = line.sources[0]
                continue
            result = scan_text_fact(line, hold_critical=True) if page.source == "LOCAL_CPU" else None
            if result is None:
                result = commercial_fact(line)
            if result is None:
                paragraph = delivery_paragraph(lines, index, section)
                if paragraph is None:
                    result = delivery_fact(line, title)
                else:
                    result, paragraph_end = paragraph
                    delivery_limit_boxes.update(
                        id(source) for source in result.context if source is not section
                    )
            if result is None:
                continue
            if (
                index
                and result.status == "READY"
                and result.field in {"delivery_date", "completion_deadline"}
            ):
                prior = lines[index - 1]
                previous_box = prior.sources[0].bbox
                current_box = line.sources[0].bbox
                if (
                    0 <= current_box[1] - previous_box[3] <= 0.035
                    and abs(current_box[0] - previous_box[0]) <= 0.08
                    and CONDITION_LEAD.search(prior.text)
                ):
                    result = result.model_copy(
                        update={
                            "value": None,
                            "status": "PENDING",
                            "reason": "相邻原文包含交货前提，需核对完整条款",
                            "context": [*result.context, *prior.sources],
                        }
                    )
            occurrences[result.field].append(result)

    if title and "completion_deadline" not in occurrences:
        occurrences["completion_deadline"].append(
            fact(
                "completion_deadline",
                LABELS["completion_deadline"],
                None,
                [],
                context=[title],
                reason="只找到条款标题，尚未定位截止日期原文",
            )
        )
    facts = continuation(pages)
    for field, matches in occurrences.items():
        # 同一原框里的交期限制不能被逐行数量规则当成货物名称。
        if delivery_limit_boxes and field.startswith("goods_"):
            matches = [
                item
                for item in matches
                if all(id(source) not in delivery_limit_boxes for source in item.evidence)
            ]
            if not matches:
                continue
        first, *others = matches
        if any(
            (other.value, other.dependencies, other.status)
            != (first.value, first.dependencies, first.status)
            or [line.text for line in other.evidence] != [line.text for line in first.evidence]
            for other in others
        ):
            dependencies = list(dict.fromkeys(key for item in matches for key in item.dependencies))
            conflict = fact(
                field,
                first.label,
                None,
                [line for item in matches for line in item.evidence],
                context=[line for item in matches for line in item.context],
                reason=CONFLICTING_VALUES,
            )
            conflict.dependencies = dependencies
            conflict.conflicting_evidence = True
            if dependencies:
                conflict.calculation_conflict = True
                conflict.calculation_source = conflict.evidence
            facts.append(conflict)
        else:
            facts.append(first)
    return facts


def critical_field(field: str) -> bool:
    return field in DATE_FIELDS or field in {"contract_number", "signed_date", *AMOUNT_FIELDS} or (
        field.endswith(("_unit_price", "_subtotal", "_amount"))
    )


def numeric_field(field: str) -> bool:
    return field in AMOUNT_FIELDS or field.endswith(("_quantity", "_unit_price", "_subtotal"))


def correction_value(field: str, value: str) -> str:
    value = normalized(value).strip()
    if field == "signed_date" or field in DATE_FIELDS:
        return date.fromisoformat(value).isoformat()
    if field == "contract_number" and not valid_contract_number(value):
        raise ValueError("请填写可核对的合同编号")
    if not numeric_field(field):
        return value
    if not re.fullmatch(NUMBER, value):
        raise ValueError("数值须为十进制数字")
    amount = Decimal(value.replace(",", ""))
    if amount > Decimal(1000000000000000) or (field == "advance_rate" and amount > 1):
        raise ValueError("数值超出允许范围")
    return str(amount)


def selected_source_value(field: str, source: SourceLine) -> str | None:
    text = number_anchor_text(source.text)
    clean = source.model_copy(
        update={
            "confidence": 1, "red_ratio": 0, "crossed_out": False,
            "review_required": False, "from_scan": False, "scan_whole_line": False,
        },
    )
    line = CandidateLine(text, [clean])
    observed = scan_text_fact(line) or commercial_fact(line) or delivery_fact(line, None)
    if observed and observed.field == field and observed.value is not None:
        return observed.value
    if field == "contract_number":
        return text if valid_contract_number(text) else None
    if field == "signed_date" or field in DATE_FIELDS:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text).isoformat()
        hit = DATE.fullmatch(text)
        return calendar_value(hit) if hit else None
    if not numeric_field(field):
        return None
    if re.fullmatch(NUMBER, text):
        return correction_value(field, text)
    if field.endswith("_quantity"):
        quantity = re.fullmatch(rf"({NUMBER})\s*(?:台|件|套|只|个|箱|支|组|批|吨|千克|米)", text)
        return correction_value(field, quantity[1]) if quantity else None
    text = re.sub(r"\s*\((?:含税|不含税)\)\s*[。.;；]?$", "", text)
    return monetary_value(text.removeprefix("人民币"), percent=field == "advance_rate")


def recalculated(
    item: Fact, inputs: Sequence[Fact | None], *, reviewed_amount: bool = False
) -> Fact:
    item = item.model_copy(update={"evidence": item.calculation_source})
    if len(inputs) != 2 or any(source is None or source.value is None for source in inputs):
        return item.model_copy(
            update={"value": None, "status": "PENDING", "reason": "依赖字段尚未核准"}
        )
    operands = [source for source in inputs if source is not None and source.value is not None]
    try:
        amount = Decimal(operands[0].value or "") * Decimal(operands[1].value or "")
        amount = amount.quantize(MONEY_TOLERANCE, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return item.model_copy(
            update={"value": None, "status": "PENDING", "reason": "量价或比例无法核对"}
        )
    if item.calculation_conflict and not reviewed_amount:
        return item.model_copy(
            update={"value": None, "status": "PENDING", "reason": "同项算式或印刷金额存在冲突"}
        )
    if (
        not reviewed_amount
        and item.printed_value is not None
        and (
            quality_issue(item.evidence)
            or abs(amount - Decimal(item.printed_value)) > MONEY_TOLERANCE
        )
    ):
        return item.model_copy(
            update={"value": None, "status": "PENDING", "reason": "原印刷金额与量价需核对"}
        )
    if (not reviewed_amount or not item.evidence) and quality_issue(item.evidence):
        return item.model_copy(
            update={"value": None, "status": "PENDING", "reason": quality_issue(item.evidence)}
        )
    return item.model_copy(
        update={
            "value": str(amount),
            "status": "READY",
            "reason": "根据已核准的输入重算，可抽查",
            "evidence": [
                *item.evidence,
                *(line for source in operands for line in source.evidence),
            ],
        }
    )
