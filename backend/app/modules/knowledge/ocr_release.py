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
CRITICAL_TEXT = re.compile(
    r"[\d￥¥%]|合同\s*(?:编号|号码|号)|(?:金|数)额|总价|单价|小计|预付款|人民币|"
    r"(?:签订|签署|付款|验收|交付|交货|供货)(?:日期|时间|期限)|"
    r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}\s*[元圆角分]|"
    r"[一二三四五六七八九〇零十百千万]{2,}\s*[年月日元圆]"
)


STANDALONE_CODE = re.compile(r"[^\W_][\w./\-]{0,119}")
CLAUSE_SEPARATOR = re.compile(r"([；。;！!？?]|(?<!\d)[,，]|[,，](?!\d{3}(?!\d)))")
AMOUNT_LABEL = re.compile(
    r"(?:合同|协议)\s*(?:的\s*)?(?:总?价款|款项|总?金额|总价|总额|汇总|(?:不)?含税价(?:格)?)|"
    r"总价款|总金额|总价|总额|含税价|价税合计|共计|合计|预付(?:款|金额|比例)|"
    r"首付(?:款|金额|比例|占比)|单价|小计"
)
DATE_LABEL = re.compile(r"(?:签订|签署|付款|验收|交付|交货|供货)(?:日期|时间|期限)")
OTHER_AGREEMENT = re.compile(
    r"(?:上一|另一|前一)(?:份|笔|宗|个)?[^:，,。；;]{0,12}?合同|(?:历史|既往|旧)合同"
)
CURRENT_AGREEMENT = re.compile(r"(?:本|当前|该|新)(?:合同|协议)")
INCIDENTAL_CHARGE = re.compile(r"押金|保证金|保险费|保费|运输费|运费|装卸费|手续费|仓储费")
AMOUNT_TOKEN = re.compile(
    r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|"
    r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿]+\s*[元圆角分]"
)
CALENDAR_TOKEN = re.compile(
    r"(?:\d{4}|[〇○零一二三四五六七八九两壹贰叁肆伍陆柒捌玖]{4})\s*年.{1,15}[月日号]|"
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}"
)


def is_critical_clause(text: str) -> bool:
    if CONTRACT_NUMBER.search(text) or DATE_LABEL.search(text):
        return True
    amounts = list(AMOUNT_LABEL.finditer(text))
    if amounts:
        other = OTHER_AGREEMENT.search(text)
        return not (
            len(amounts) == 1 and other is not None and other.start() <= amounts[0].start()
            and len(AMOUNT_TOKEN.findall(text[amounts[0].end():])) == 1
            and not CURRENT_AGREEMENT.search(text)
        )
    if (
        INCIDENTAL_CHARGE.search(text) and not CALENDAR_TOKEN.search(text)
        and not CURRENT_AGREEMENT.search(text)
    ):
        # 一个金额与独立费用可对应。金额并列或夹带日期时保留复核。
        return len(AMOUNT_TOKEN.findall(text)) > 1
    return CRITICAL_TEXT.search(text) is not None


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
