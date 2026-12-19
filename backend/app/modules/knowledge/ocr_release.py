"""定义扫描原文的关键值停放行与描述字段白名单。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from unicodedata import normalize

if TYPE_CHECKING:
    from app.modules.knowledge.review_types import SourceLine

DESCRIPTION_CONFIDENCE = 0.85
DESCRIPTION_LABELS = {
    "产品描述": "product_description",
    "货物描述": "product_description",
    "包装要求": "packaging",
    "运输方式": "shipping_method",
    "交付地点": "delivery_location",
    "验收说明": "inspection_notes",
    "质量要求": "quality_requirements",
}
DESCRIPTION_FIELDS = frozenset(DESCRIPTION_LABELS.values())
CONTRACT_NUMBER = re.compile(r"(?:本)?合同\s*(?:编号|号码|号)\s*[:：]?")
CALENDAR_NUMBER = r"[〇○零一二三四五六七八九两十百千廿卅壹贰叁肆伍陆柒捌玖拾佰仟\d]"
CRITICAL_TEXT = re.compile(
    r"[\d￥¥%]|合同\s*(?:编号|号码|号)|(?:金|数)额|总价|总额|单价|价税(?:总|合)计|共计|小计|预付款|人民币|"
    r"(?:签订|签署|付款|验收|交付|交货|供货)(?:日期|时间|期限)|"
    r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿]+\s*[元圆角分]|"
    r"[一二三四五六七八九十百千万两]+\s*[元圆]|"
    rf"{CALENDAR_NUMBER}+\s*月\s*{CALENDAR_NUMBER}+\s*[日号]"
)
STANDALONE_CODE = re.compile(r"[^\W_][\w./\-]{0,119}")
CODE_WITH_SEPARATOR = re.compile(r"[A-Za-z]{1,16}(?:[./-][A-Za-z0-9]+)+")
CLAUSE_SEPARATOR = re.compile(r"([；。;！!？?]|(?<!\d)[,，]|[,，](?!\d{3}(?!\d)))")
AMOUNT = r"(?:人民币\s*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:万元|元)"
FEE_LABEL = (
    r"(?:(?:门禁卡)?押金|(?:合同)?(?:履约)?保证金|"
    r"(?:运输|物流)?(?:保险费|保费)|运输费|运费|装卸费|手续费|仓储费)"
)
INDEPENDENT_FEE = re.compile(
    rf"(?:{FEE_LABEL}\s*(?:金额)?\s*(?:为|另付|支付|计|:|=)\s*{AMOUNT}|"
    rf"{AMOUNT}\s*(?:另?支付|用于|缴纳)\s*{FEE_LABEL})"
)
OTHER_AGREEMENT_AMOUNT = re.compile(
    r"(?:已结清的)?(?:\d{4}年)?"
    r"(?:(?:上一|另一|前一)(?:份|笔|宗|个)?(?:设备|物料|货物)?(?:采购|供货|购销)?|历史|既往|旧)"
    r"合同\s*(?:的\s*)?(?:总?价款|款项|总?金额|总价|总额)\s*(?:为|:|=)?\s*"
    rf"{AMOUNT}"
)


def is_critical_clause(text: str) -> bool:
    # 只有完整、独立的费用或前合同金额能越过扫描关键值门槛。夹带文字保留原框待核。
    if INDEPENDENT_FEE.fullmatch(text) or OTHER_AGREEMENT_AMOUNT.fullmatch(text):
        return False
    return CRITICAL_TEXT.search(text) is not None or CODE_WITH_SEPARATOR.fullmatch(text) is not None


def scan_material_text(text: str) -> str:
    """现有复核排除后，再隔离原框中余下的关键原值。"""
    clauses = CLAUSE_SEPARATOR.split(text)
    retained = []
    for index in range(0, len(clauses), 2):
        clause = normalize("NFKC", clauses[index]).strip()
        if clause and not is_critical_clause(clause):
            retained.append("".join(clauses[index:index + 2]))
    return "".join(retained).strip()


def line_text(line: SourceLine) -> str:
    return normalize("NFKC", line.text).strip()


def ends_with_contract_number_label(text: str) -> bool:
    tag = CONTRACT_NUMBER.search(text)
    return tag is not None and tag.end() == len(text)


def adjoining_code(label: SourceLine, line: SourceLine) -> bool:
    if label is line or label.page_no != line.page_no or not STANDALONE_CODE.fullmatch(line_text(line)):
        return False
    x1, y1, x2, y2 = label.bbox
    left, top, _, bottom = line.bbox
    side_by_side = (
        left > x1 and -0.02 <= left - x2 <= 0.05
        and min(y2, bottom) - max(y1, top) >= (y2 - y1) * 0.55
    )
    next_line = top > y1 and -0.01 <= top - y2 <= 0.05 and abs(left - x1) <= 0.05
    return side_by_side or next_line


def mark_scan_review(lines: list[SourceLine]) -> None:
    # 单次扫描读取数值时没有独立原件证据。保留原框供复核，并阻止通用取材绕开复核。
    for line in lines:
        line.from_scan = True
        line.scan_whole_line = line.scan_whole_line or not scan_material_text(line.text)
    for label in lines:
        if ends_with_contract_number_label(line_text(label)):
            for candidate in lines:
                if adjoining_code(label, candidate):
                    candidate.scan_whole_line = True
