"""定义扫描原文的关键值停放行与描述字段白名单。"""

import re
from unicodedata import normalize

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


def mark_scan_review(lines: list[SourceLine]) -> None:
    # 单次扫描读取数值时没有独立原件证据。保留原框供复核，并阻止通用取材绕开复核。
    for line in lines:
        line.review_required = bool(CRITICAL_TEXT.search(normalize("NFKC", line.text)))
