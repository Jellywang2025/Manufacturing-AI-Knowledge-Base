"""定义扫描原文的关键值停放行与描述字段白名单。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from unicodedata import category, normalize

from app.modules.knowledge.ocr_currency import CHINESE_CURRENCY_NAMES, ISO_CURRENCY_CODES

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
AGREEMENT = r"(?:合同|合[约約]|[协協][议議])"
CONTRACT_NUMBER = re.compile(rf"{AGREEMENT}\s*(?:[编編][号號码碼]|[号號][码碼]|[号號]|代[号號])\s*[:：]?")
CHINESE_DIGITS = "〇○零一二三四五六七八九两兩壹贰貳叁參肆伍陆陸柒捌玖"
CHINESE_NUMBER = rf"[{CHINESE_DIGITS}十拾廿卅百佰千仟万萬亿億]"
MONTH = rf"(?:{CHINESE_NUMBER}{{1,3}}|元|正)\s*月"
CURRENCY_REGION = (
    r"(?:美[国國]?|加(?:拿大)?|澳(?:大利[亚亞]|洲|[门門])?|[纽紐](?:西[兰蘭])?|"
    r"新(?:西[兰蘭]|加坡|[台臺])?|香?港|[欧歐]|日(?:本)?|[台臺][湾灣]?|[韩韓][国國]?)"
)
STANDARD_CURRENCY_NAMES = "|".join(r"[ \t]*".join(name) for name in CHINESE_CURRENCY_NAMES)
NAMED_CURRENCY = (
    rf"(?:{STANDARD_CURRENCY_NAMES}|人民[币幣]|{CURRENCY_REGION}[元圆圓币幣]|美金|"
    r"[\u3400-\u9fff]{0,5}(?:[盾镑鎊铢銖]|法郎|卢布|盧布|卢比|盧比|比索|克朗|"
    r"令吉|先令|[欧歐][罗羅]|普拉|里\s*[亚亞]\s*[尔爾]|第纳尔|第納爾|迪拉姆))"
)
MONEY_LABEL = (
    rf"{AGREEMENT}\s*(?:的\s*)?(?:[总總]?[价價](?:款|格)?|款[项項]|[汇匯][总總]|(?:不)?含[税稅][价價])|"
    r"[金数數][额額]|[总總][额額价價]|含[税稅][价價]|[单單][价價]|"
    r"[价價][税稅](?:[总總]|合)[计計]|(?:共|合|小)[计計]|"
    r"[预預]付|首付|[应應]付|[货貨]款|材料款|工程款|[价價][款格值钱錢]|(?:[报報售]|成交|[结結]算)[价價]|"
    r"[费費]用|[报報]酬|酬金|酬[劳勞]|收[费費]|成本"
)
PRICE_MARKER = r"(?<![评評])[价價]"
SPOKEN_QUANTITY = (
    rf"(?<!第)(?:[{CHINESE_DIGITS}几幾数數]\s*[十拾百佰千仟万萬亿億]|"
    rf"[十拾]\s*[{CHINESE_DIGITS}]|[十拾百佰千仟]\s*[万萬亿億]|[万萬]\s*[亿億])"
)
# OCR 可能在同一币种代码的字母间插入空白，仍保持代码两端的字母边界。
ISO_CURRENCY_PATTERN = "|".join(r"[ \t]*".join(code) for code in (*ISO_CURRENCY_CODES, "RMB"))
CURRENCY_MARKER = rf"(?:{NAMED_CURRENCY}|(?<![A-Za-z])(?i:{ISO_CURRENCY_PATTERN})(?![A-Za-z]))"
APPROXIMATION_WORD = (
    r"(?:大?[约約]|大概|差不多|[将將]近|近乎|接近|超[过過]|逾|至少|至多|不到|不足|近|[≈~]|"
    r"(?:不(?:得|能|可)?)?[低高大小多少][于於]|[达達]到?|[<>≤≥]=?)"
)
APPROXIMATE = rf"(?:{APPROXIMATION_WORD}\s*)?"
SPOKEN_NUMBER = rf"{CHINESE_NUMBER}{{1,40}}"
NUMERIC_INTERVAL = rf"{SPOKEN_NUMBER}\s*[到至~－—-]\s*{SPOKEN_NUMBER}"
SPOKEN_DECIMAL = rf"{SPOKEN_NUMBER}\s*[点點]\s*[{CHINESE_DIGITS}]{{1,40}}"
NUMERIC_BOUND = r"(?:左右|上下|正|整|[余餘]|多|不等|起|(?:以及|[及或]其?)?(?:以|之)[上下前後后内內外])"
MONEY_QUANTITY = rf"{APPROXIMATE}(?:{NUMERIC_INTERVAL}|{SPOKEN_DECIMAL}|{SPOKEN_NUMBER})\s*{NUMERIC_BOUND}?"
LOCATION_TERM = (
    r"(?:服[务務])?(?:地[点點]|地址|[仓倉][库庫]|[区區]|[场場]所|[点點]|[站口]|窗口|[柜櫃][台臺]|"
    r"中心|通道|月[台臺]|[车車][间間]|工作[间間]|[厂廠]区)"
)
# 街道和建筑名可包含币名，库位数字也可与币名相同。
CURRENCY_VENUE = r"(?:大[道街厦廈]|街道|路|街|巷|广场|廣場|[园園厂廠]区|[车車][间間]|工作[间間]|[仓倉][库庫]|[柜櫃][台臺])"
CURRENCY_AS_VALUE = rf"{CURRENCY_MARKER}(?![ \t]*{CURRENCY_VENUE})"
MONEY_RECORD = r"(?:[实實已应應需待拟擬][付收入]|支付|付款|收款|[到入退出进進记記][账帳賬帐]|入[款金]|[货貨][币幣][收付])"
MONEY_RELATION = (
    r"(?:[<>≤≥≦≧=≈±]|最[高低]|更[高低多少]|[低高少多大小][于於]|超[过過]|不[超足]|"
    rf"[约約]|至少|至多|[达達]到|{MONEY_RECORD}|折合|[换換]算|"
    rf"(?:[结結]算|[报報][价價])(?!\s*{LOCATION_TERM}))"
)
MONEY_LINK = r"[^,，;；。!?！？\n/\\]{0,16}"
CURRENCY_CONTEXT = rf"(?:\s*(?:[个個]|[单單]位)\s*|{MONEY_LINK}{MONEY_RELATION}{MONEY_LINK})"
STORAGE_LOCATION_NUMBER = "(?:[号號楼樓层層栋棟]|[单單]元|(?:[分主子])?[库庫仓倉]|(?:[排列组組个個])?(?:[货貨][架位]|[储儲]位|[柜櫃][架位]|工位|[车車]位))"
CURRENCY_NUMBER_END = rf"(?!{CHINESE_NUMBER}|\s*{STORAGE_LOCATION_NUMBER})"
APPROXIMATE_VALUE = (
    rf"(?:{APPROXIMATION_WORD}\s*(?:{NUMERIC_INTERVAL}|{SPOKEN_NUMBER})\s*(?:{NUMERIC_BOUND}|[内內外])?|"
    rf"{NUMERIC_INTERVAL}|{SPOKEN_NUMBER}\s*{NUMERIC_BOUND}|{SPOKEN_DECIMAL})(?=\s*(?:$|[)）。，,；;!！？?]))"
)
PER_UNIT = (
    r"(?:每|按)\s*(?:[一壹]\s*)?(?:[台臺件套只個个箱批吨噸支部张張根枚组組]|"
    r"公斤|千克|[平立]方米|千米|米)"
)
DURATION = (
    rf"(?:{CHINESE_NUMBER}{{1,8}}|半)\s*[个個]?\s*半?\s*"
    r"(?:年|月|[周週天日夜]|工作日|星期|[礼禮]拜|季度|小[时時]|[昼晝]夜)\s*半?"
)
CALENDAR_BOUNDARY = (
    r"(?:[年月季]|[周週])(?:[底初末]|中旬)|"
    r"(?:今|明|昨|次|翌|[后後当當]|同|隔)(?:[日天]?(?:早|晨|午|晚|夜)|[日天])|"
    r"(?:上|中|下|正)午|午夜|凌晨|黎明|傍晚|"
    r"(?:元旦|除夕|春[节節]|元宵|清明|端午|中秋|[国國][庆慶]|"
    r"[劳勞][动動][节節]|[圣聖][诞誕]|[节節]假?日|假日|假期)(?:假期)?|"
    r"[节節](?=[前后後]|期[间間]|当[天日])"
)
TRANSACTION_ACTION = (
    r"(?:[交供到发發提取收][货貨]|交付|[送抵到][达達]|[送运運][抵到至]|到[仓倉]|"
    r"交接|移交|完工|[签簽][订訂署约約]|付款|[验驗]收)"
)
TIMED_ACTION = rf"{TRANSACTION_ACTION}(?!\s*{LOCATION_TERM})"
CUTOFF = r"(?:截止|到期|[届屆][满滿]|[为為]止)"
TIME_ORDER = r"(?:[早晚][于於]|最[迟遲早晚]|截至|截止(?:到|[于於])?|[延推改][至到])"
SCHEDULE_CONTEXT = r"(?:(?!(?:[开開]放|[营營][业業]|接待))[^。；;!?！？,，\n]){0,14}"
TIME_EXPRESSION = rf"(?:{DURATION}|{CALENDAR_BOUNDARY})"
CLAUSE_BREAK = r"[()（）,，;；。!！?？、\n]"
RELATIVE_TIMING = (
    rf"{DURATION}\s*(?:之)?[前后後内內起]|"
    rf"{TIME_EXPRESSION}[^。；;!?！？,，\n]{{0,16}}(?:{TIMED_ACTION}|{CUTOFF})|"
    rf"{TIME_ORDER}\s*{TIME_EXPRESSION}|{TIMED_ACTION}{SCHEDULE_CONTEXT}{TIME_EXPRESSION}|"
    rf"(?:^|{CLAUSE_BREAK})\s*(?:{CALENDAR_BOUNDARY})(?:\s*(?:之)?[前后後内內])?\s*(?=$|{CLAUSE_BREAK})"
)
TIMING_CONSTRAINT = (
    rf"(?:[交到供]期|{CUTOFF}|{TIMED_ACTION}(?:日期|[时時][限长長间間]|期限|[周週]期|[用耗需][时時]))"
    rf"[^。；;!?！？,，\n]{{0,12}}{TIME_EXPRESSION}|"
    rf"{TRANSACTION_ACTION}\s*{LOCATION_TERM}\s*(?:的\s*)?(?:(?:[仅僅只]?(?:[时時])?限(?:期|定|[时時]|制)?|[设設]定|[约約]定)(?:[于於在到至为為])?|[为為]|[设設]在|[约約]在)"
    rf"\s*{TIME_EXPRESSION}"
)
CRITICAL_TEXT = re.compile(
    rf"[\d￥¥%€£$]|{CONTRACT_NUMBER.pattern}|{MONEY_LABEL}|{SPOKEN_QUANTITY}|{APPROXIMATE_VALUE}|人民币|"
    rf"{PRICE_MARKER}[^；。;！？!?]{{0,20}}{CHINESE_NUMBER}|"
    rf"{CHINESE_NUMBER}[^；。;！？!?]{{0,20}}{PRICE_MARKER}|"
    rf"{PER_UNIT}\s*(?:[为為]\s*)?{APPROXIMATE}{CHINESE_NUMBER}|"
    r"(?:[签簽][订訂署]|付款|[验驗]收|交付|[交供到][货貨])(?:日期|[时時][间間]|期限)|"
    rf"{MONEY_RECORD}\s*{MONEY_QUANTITY}\s*{CURRENCY_MARKER}|"
    rf"{MONEY_QUANTITY}\s*(?:[元圆圓]|{CURRENCY_AS_VALUE})|"
    rf"{CURRENCY_AS_VALUE}\s*{MONEY_QUANTITY}{CURRENCY_NUMBER_END}|"
    rf"{SPOKEN_NUMBER}{CURRENCY_CONTEXT}{CURRENCY_AS_VALUE}|"
    rf"{CURRENCY_AS_VALUE}{CURRENCY_CONTEXT}{SPOKEN_NUMBER}{CURRENCY_NUMBER_END}|"
    rf"(?<![单單])[元圆圓币幣]\s*{APPROXIMATE}{CHINESE_NUMBER}{{2,40}}|"
    rf"{RELATIVE_TIMING}|{TIMING_CONSTRAINT}|"
    r"[零壹贰貳叁參肆伍陆陸柒捌玖拾佰仟万萬亿億]{1,40}\s*[角分]|"
    rf"{CHINESE_NUMBER}{{1,12}}\s*年|{MONTH}|"
    r"(?:本|今|昨|明|次|下|上|[来來]|翌|[后後])(?:年|月|[周週日天]|星期|[礼禮]拜)|"
    r"(?:[周週]|星期|[礼禮]拜)\s*[一二三四五六日天]|"
    rf"{CHINESE_NUMBER}{{1,4}}\s*[个個](?:月|季度|星期|[礼禮]拜)"
)
STANDALONE_CODE = re.compile(r"[^\W_][\w./\-]{0,119}")
CODE_WITH_SEPARATOR = re.compile(r"[A-Za-z]{1,16}(?:[./-][A-Za-z0-9]+)+")
CLAUSE_SEPARATOR = re.compile(r"([；。;！!？?]|(?<!\d)[,，]|[,，](?!\d{3}(?!\d)))")
AMOUNT = (
    r"(?:人民[币幣]\s*)?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:[万萬]?元)|"
    rf"{CHINESE_NUMBER}{{1,40}}\s*[元圆圓](?:整|正)?)"
)
FEE_LABEL = (
    r"(?:(?:[门門]禁卡)?押金|(?:合同)?(?:履[约約])?保[证證]金|(?:[运運][输輸]|物流)?保(?:[险險])?[费費]|"
    r"[运運][输輸]?[费費]|物流[费費]|[装裝]卸[费費]|包[装裝][费費]|手[续續][费費]|[仓倉][储儲][费費])"
)
FEE_ACTION = (
    r"(?:(?:另(?:行|外)?|[单單][独獨])?(?:付款?|支付|[缴繳][纳納]|[计計](?:列|算)?|[结結]算)|用[于於])"
)
INDEPENDENT_FEE = re.compile(
    rf"(?:{FEE_ACTION}?\s*{FEE_LABEL}\s*(?:金[额額])?\s*(?:[为為]|:|=|{FEE_ACTION})?\s*{AMOUNT}\s*{FEE_ACTION}?|"
    rf"{AMOUNT}\s*{FEE_ACTION}\s*{FEE_LABEL})"
)
PREVIOUS_REFERENCE = r"(?:(?:上一|另一|前一)[份笔筆宗个個]?|[上另前][份笔筆宗个個])"
STRONG_SCOPE_JOIN = (
    r"(?:[连連]同|加上|另加|加[计計]|[并並併归歸纳納计計转轉列]入|[归歸转轉折]作|合[并並併]|"
    r"抵[扣充消销銷减減偿償]|[扣冲沖衝折充偿償]抵|[冲沖衝折扣][减減除销銷拨撥]|[减減]免|[补補清赔賠][偿償]|"
    r"用[于於](?:清[偿償]|[结結]清|核[销銷]|抵[扣消偿償]))"
)
SCOPE_JOIN = rf"(?:[、与與和及暨或并並]|以及|{STRONG_SCOPE_JOIN})"
CURRENT_REFERENCE = r"(?:本|新|[该該]|此|[当當](?:前)?|[这這](?:一)?)(?:部|公司|[单單]位|部[门門])?的?"
CURRENT_SCOPE = (
    # 现在的结清或归档状态可以描述前合同。并列指向当前或不同范围时，金额继续待核。
    r"(?:目前|[当當]前|[现現](?:在|[时時]|行|[阶階]段)|正在)"
    r"(?!\s*(?:已(?:[经經])?|[业業]已|早已|[刚剛][刚剛]?)"
    r"(?:全部|均|整[体體]|[办辦][理妥]|正式|完成|[顺順]利|[验驗]收){0,4}"
    r"(?:[结結]清|[归歸][档檔]|[终終]止|完[结結]|履行完[毕畢]))|"
    r"(?:[、与與和及暨或并並]|[连連]同)\s*"
    r"(?:其[他它]|另[一外行]|某[项項个個]|"
    r"(?:不同|[独獨]立)的?(?:范[围圍]|[项項]目|[标標]段|主体|批次|[区區]域|地[区區]|地域))|"
    r"(?:本|[该該]|此|[当當](?:前)?|[这這]一?)(?:[轮輪次期批届屆季]|年度|回合)|"
    rf"{CURRENT_REFERENCE}"
    r"(?:[项項]目|[专專]案|工程|[标標]段|[采採][购購]|[订訂][单單]|任[务務]|[单單案])"
)
AMBIGUOUS_TITLE = re.compile(
    rf"{AGREEMENT}|版本|副本|{CURRENT_SCOPE}|{STRONG_SCOPE_JOIN}|"
    r"(?:工程|材料|[货貨]|[结結]算|[首尾余餘预預应應实實已待欠补補])款|款[项項]|[余餘][额額]|[资資]金|"
    rf"{SCOPE_JOIN}\s*[\u3400-\u9fff]{{0,12}}"
    r"(?:[项項]目|[专專]案|[标標]段|范[围圍]|[区區]域|地[区區]|主体|批次)|"
    # 最后的合同字样不在标题组中，因此显式判断紧挨它的指示词。
    rf"(?:{PREVIOUS_REFERENCE}|{SCOPE_JOIN}|[至入作做为為到抵回给給]|[采採][购購]|供[货貨]|服[务務])"
    rf"\s*{CURRENT_REFERENCE}$|"
    # 贴着合同的指示词可改变归属。地名和「更新」「改新」等定语保留原语义。
    r"(?:(?<!日)本|(?<![更革创創翻换換维維修改焕煥])新|[该該]|此|[这這]一?)"
    r"(?:部|公司|[单單]位|部[门門])?的?$"
)
OTHER_AGREEMENT_AMOUNT = re.compile(
    r"(?:已[结結]清的)?(?:\d{4}年)?"
    rf"(?P<title>{PREVIOUS_REFERENCE}\s*[\u3400-\u9fff]{{0,16}}|[历歷]史|既往|[旧舊])"
    rf"{AGREEMENT}\s*(?:的\s*)?(?:[总總]?[价價]款|款[项項]|[总總]?金[额額]|[总總][价價额額])"
    rf"\s*(?:[为為]|:|=)?\s*{AMOUNT}"
)


HAN_SPACING = re.compile(r"(?<=[\u3400-\u9fff])[^\S\r\n]+(?=[\u3400-\u9fff])")


def canonical_scan_text(value: str) -> str:
    """只规范判断用字串，保留识别结果中的扫描间距和原框。"""
    visible = "".join(character for character in normalize("NFKC", value) if category(character) != "Cf")
    return HAN_SPACING.sub("", visible).strip()


def is_critical_clause(text: str) -> bool:
    # 只有完整、独立的费用或前合同金额能越过扫描关键值门槛。夹带文字保留原框待核。
    previous = OTHER_AGREEMENT_AMOUNT.fullmatch(text)
    if INDEPENDENT_FEE.fullmatch(text) or (previous and not AMBIGUOUS_TITLE.search(previous["title"])):
        return False
    return CRITICAL_TEXT.search(text) is not None or CODE_WITH_SEPARATOR.fullmatch(text) is not None


def scan_material_text(text: str) -> str:
    """现有复核排除后，再隔离原框中余下的关键原值。"""
    clauses = CLAUSE_SEPARATOR.split(text)
    retained = []
    for index in range(0, len(clauses), 2):
        clause = canonical_scan_text(clauses[index])
        if clause and not is_critical_clause(clause):
            retained.append("".join(clauses[index:index + 2]))
    return "".join(retained).strip()


def ends_with_contract_number_label(text: str) -> bool:
    text = number_anchor_text(text)
    tag = CONTRACT_NUMBER.search(text)
    return tag is not None and tag.end() == len(text)


def number_anchor_text(text: str) -> str:
    # 只规范用于判断的文本，原文和原框仍完整保留。
    return canonical_scan_text(text).rstrip("。,.，;；!！?？").rstrip()


def explicit_field_label(line: SourceLine) -> str:
    name, colon, _ = canonical_scan_text(line.text).partition(":")
    return name.strip() if colon else ""


def adjoining_field_boxes(label: SourceLine, lines: list[SourceLine]) -> list[SourceLine]:
    x1, y1, x2, y2 = label.bbox
    height = y2 - y1
    on_right = []
    below = []
    peer_columns = []
    for line in lines:
        if label is line or label.page_no != line.page_no:
            continue
        left, top, _, bottom = line.bbox
        overlap = min(y2, bottom) - max(y1, top)
        same_row = overlap >= min(height, bottom - top) * 0.55
        if same_row and left != x1 and explicit_field_label(line):
            peer_columns.append(left)
        if same_row and left > x1 and left >= x2 - 0.02:
            on_right.append(line)
        elif (
            top > y1 and -0.01 <= top - y2 <= max(0.05, 2 * height)
            and x1 - 0.05 <= left <= max(x2, x1 + 0.05)
        ):
            below.append(line)

    # 框界可能轻微伸入相邻列。以值框中心判断归属，空白仍采用同排标签划列。
    column_start = x1 if any(left < x1 for left in peer_columns) else 0.0
    column_end = min((left for left in peer_columns if left > x1), default=1.0)
    below = [line for line in below if column_start <= (line.bbox[0] + line.bbox[2]) / 2 < column_end]
    for axis, candidates in enumerate((on_right, below)):
        if candidates:
            nearest = min(line.bbox[axis] for line in candidates)
            leading = [line for line in candidates if line.bbox[axis] - nearest <= 0.01]
            if not any(explicit_field_label(line) for line in leading):
                return leading
    return []


def adjoining_number_values(label: SourceLine, lines: list[SourceLine]) -> list[SourceLine]:
    candidates = adjoining_field_boxes(label, lines)
    for line in candidates:
        value = number_anchor_text(line.text)
        if not STANDALONE_CODE.fullmatch(value) or INDEPENDENT_FEE.fullmatch(value):
            return []
    return candidates


def other_labeled_field_lines(lines: list[SourceLine]) -> list[SourceLine]:
    result = []
    for line in lines:
        name = explicit_field_label(line)
        if name and not ends_with_contract_number_label(name):
            result.append(line)
            if canonical_scan_text(line.text).endswith(":"):
                result.extend(adjoining_field_boxes(line, lines))
    return result


def mark_scan_review(lines: list[SourceLine]) -> None:
    # 单次扫描读取数值时没有独立原件证据。保留原框供复核，并阻止通用取材绕开复核。
    for line in lines:
        line.from_scan = True
        line.scan_whole_line = line.scan_whole_line or not scan_material_text(line.text)
    for label in lines:
        if ends_with_contract_number_label(label.text):
            for candidate in adjoining_number_values(label, lines):
                candidate.scan_whole_line = True
