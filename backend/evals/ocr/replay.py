"""从冻结版式渲染扫描原件，调用生产离线识别并评分。"""

import argparse
import json
import os
import re
from io import BytesIO
from pathlib import Path
from typing import NamedTuple
from unicodedata import category, normalize

from PIL import Image, ImageDraw, ImageFont

from app.modules.knowledge.ocr_currency import CHINESE_CURRENCY_NAMES, ISO_CURRENCY_CODES
from app.modules.knowledge.ocr_release import DESCRIPTION_CONFIDENCE, mark_scan_review
from app.modules.knowledge.preview import chinese_font_path
from app.modules.knowledge.qa_material import recognized_material
from app.modules.knowledge.recognition import OfflineOcr, recognize
from app.modules.knowledge.review_extraction import critical_field, extract
from app.modules.knowledge.review_types import RecognitionPage, SourceLine

HERE = Path(__file__).resolve().parent
CRITICAL = {"contract_number", "contract_total", "signed_date"}
MIN_RELEASE = 0.70
ORACLE_DIGIT = "壹贰貳叁參肆伍陆陸柒捌玖〇零一二三四五六七八九两兩"
ORACLE_NUMERAL = rf"[{ORACLE_DIGIT}拾佰仟万萬亿億十百千廿卅]"
ORACLE_STANDARD_CURRENCIES = "|".join(r"[ \t]*".join(name) for name in CHINESE_CURRENCY_NAMES)
ORACLE_ISO_CODES = "|".join(r"[ \t]*".join(code) for code in (*ISO_CURRENCY_CODES, "RMB"))
ORACLE_CURRENCY = (
    rf"(?:{ORACLE_STANDARD_CURRENCIES}|(?<![A-Za-z])(?i:{ORACLE_ISO_CODES})(?![A-Za-z])|"
    r"人民[币幣]|(?:美[国國]?|加(?:拿大)?|澳(?:大利[亚亞]|洲|[门門])?|[纽紐](?:西[兰蘭])?|"
    r"新(?:西[兰蘭]|加坡|[台臺])?|香?港|[欧歐]|日(?:本)?|[台臺][湾灣]?|[韩韓][国國]?)[元圆圓币幣]|美金|"
    r"[\u3400-\u9fff]{0,5}(?:[盾镑鎊铢銖]|法郎|卢布|盧布|卢比|盧比|比索|克朗|"
    r"令吉|先令|[欧歐][罗羅]|普拉|里\s*[亚亞]\s*[尔爾]|第纳尔|第納爾|迪拉姆))"
)
ORACLE_APPROXIMATION = (
    r"(?:大?[约約]|大概|差不多|[将將]近|近乎|接近|超[过過]|逾|至少|至多|不到|不足|近|[≈~]|"
    r"(?:不(?:得|能|可)?)?[低高大小多少][于於]|[达達]到?|[<>≤≥]=?)"
)
ORACLE_APPROXIMATE = rf"(?:{ORACLE_APPROXIMATION}\s*)?"
ORACLE_DURATION = (
    rf"(?:{ORACLE_NUMERAL}{{1,8}}|半)\s*[个個]?\s*半?\s*"
    r"(?:年|月|[周週天日夜]|工作日|星期|[礼禮]拜|季度|小[时時]|[昼晝]夜)\s*半?"
)
ORACLE_CALENDAR_PERIOD = (
    r"(?:月|季|年|[周週])(?:底|初|末|中旬)|"
    r"(?:今|明|昨|次|翌|[后後当當]|同|隔)(?:[日天]?(?:早|晨|午|晚|夜)|[日天])|"
    r"(?:上|中|下|正)午|午夜|凌晨|黎明|傍晚|"
    r"(?:元旦|除夕|春[节節]|元宵|清明|端午|中秋|[国國][庆慶]|"
    r"[劳勞][动動][节節]|[圣聖][诞誕]|[节節]假?日|假日|假期)(?:假期)?|"
    r"[节節](?=[前后後]|期[间間]|当[天日])"
)
ORACLE_TRANSACTION_ACTION = (
    r"(?:送[达達]|[交供到发發提取收][货貨]|交付|[抵到][达達]|[运運送][抵到至]|到[仓倉]|"
    r"交接|移交|完工|[签簽][订訂署约約]|付款|[验驗]收)"
)
ORACLE_PLACE_WORD = (
    r"(?:服[务務])?(?:地[点點]|地址|[仓倉][库庫]|[区區]|[场場]所|[点點]|[站口]|窗口|[柜櫃][台臺]|"
    r"中心|通道|月[台臺]|[车車][间間]|工作[间間]|[厂廠]区)"
)
ORACLE_TIMED_ACTION = rf"{ORACLE_TRANSACTION_ACTION}(?!\s*{ORACLE_PLACE_WORD})"
ORACLE_CUTOFF = r"(?:截止|到期|[届屆][满滿]|[为為]止)"
ORACLE_CLAUSE_BOUNDARY = r"[()（）,，;；。!！?？、\n]"
ORACLE_SCHEDULING = r"(?:(?!(?:[开開]放|[营營][业業]|接待))[^。；;!?！？,，\n]){0,14}"
ORACLE_TIME_VALUE = rf"(?:{ORACLE_DURATION}|{ORACLE_CALENDAR_PERIOD})"
ORACLE_DIGITS = rf"{ORACLE_NUMERAL}{{1,40}}"
ORACLE_SPAN = rf"{ORACLE_DIGITS}\s*[-~－—到至]\s*{ORACLE_DIGITS}"
ORACLE_BOUND = r"(?:左右|上下|正|整|[余餘]|多|不等|起|(?:以及|[及或]其?)?(?:以|之)[上下前后後内內外])"
ORACLE_DECIMAL = rf"{ORACLE_DIGITS}\s*[点點]\s*[{ORACLE_DIGIT}]{{1,40}}"
ORACLE_MONEY_VALUE = rf"{ORACLE_APPROXIMATE}(?:{ORACLE_SPAN}|{ORACLE_DECIMAL}|{ORACLE_DIGITS})\s*{ORACLE_BOUND}?"
ORACLE_CURRENCY_VENUE = r"(?:大[道街厦廈]|街道|路|街|巷|广场|廣場|[园園厂廠]区|[车車][间間]|工作[间間]|[仓倉][库庫]|[柜櫃][台臺])"
ORACLE_CURRENCY_TOKEN = rf"{ORACLE_CURRENCY}(?![ \t]*{ORACLE_CURRENCY_VENUE})"
ORACLE_SETTLEMENT = r"(?:[实實已应應需待拟擬][付收入]|支付|付款|收款|[到入退出进進记記][账帳賬帐]|入[款金]|[货貨][币幣][收付])"
ORACLE_PRICE_MARKER = (
    r"(?:[<>≤≥≦≧=≈±]|最[高低]|更[高低多少]|[低高少多大小][于於]|超[过過]|不[超足]|"
    rf"[约約]|至少|至多|[达達]到|{ORACLE_SETTLEMENT}|折合|[换換]算|"
    rf"(?:[结結]算|[报報][价價])(?!\s*{ORACLE_PLACE_WORD}))"
)
ORACLE_PRICE_LINK = r"[^,，;；。!?！？\n/\\]{0,16}"
ORACLE_PRICE_CONTEXT = rf"(?:\s*(?:[个個]|[单單]位)\s*|{ORACLE_PRICE_LINK}{ORACLE_PRICE_MARKER}{ORACLE_PRICE_LINK})"
ORACLE_INVENTORY_POSITION = "(?:[号號楼樓层層栋棟]|[单單]元|(?:[分主子])?[库庫仓倉]|(?:[排列组組个個])?(?:[货貨][架位]|[储儲]位|[柜櫃][架位]|工位|[车車]位))"
ORACLE_NUMERIC_END = rf"(?!{ORACLE_NUMERAL}|\s*{ORACLE_INVENTORY_POSITION})"
ORACLE_VALUE = re.compile(
    rf"\d|[€£$]|{ORACLE_DIGITS}\s*[年月日]|{ORACLE_MONEY_VALUE}\s*(?:[元圆圓]|{ORACLE_CURRENCY_TOKEN})|"
    rf"{ORACLE_SETTLEMENT}\s*{ORACLE_MONEY_VALUE}\s*{ORACLE_CURRENCY}|"
    rf"{ORACLE_CURRENCY_TOKEN}\s*{ORACLE_MONEY_VALUE}{ORACLE_NUMERIC_END}|"
    rf"{ORACLE_DIGITS}{ORACLE_PRICE_CONTEXT}{ORACLE_CURRENCY_TOKEN}|"
    rf"{ORACLE_CURRENCY_TOKEN}{ORACLE_PRICE_CONTEXT}{ORACLE_DIGITS}{ORACLE_NUMERIC_END}|"
    rf"(?<!第)(?:[{ORACLE_DIGIT}几幾数數]\s*[十拾百佰千仟万萬亿億]|"
    rf"[十拾]\s*[{ORACLE_DIGIT}]|[十拾百佰千仟]\s*[万萬亿億]|[万萬]\s*[亿億])|"
    rf"(?:{ORACLE_SPAN}|{ORACLE_DECIMAL}|{ORACLE_DIGITS}\s*{ORACLE_BOUND}|"
    rf"{ORACLE_APPROXIMATION}\s*(?:{ORACLE_SPAN}|{ORACLE_DIGITS})"
    rf"\s*(?:{ORACLE_BOUND}|[内內外])?)(?=\s*(?:$|[)）。，,；;!！？?]))|"
    rf"(?<![单單])[元圆圓币幣]\s*{ORACLE_APPROXIMATE}{ORACLE_NUMERAL}{{2,40}}|"
    r"合同(?:的)?款[项項]|[金数數][额額]|[总總][额額价價]|(?:[预預]|[应應]|首)付|"
    r"[货貨]款|材料款|工程款|[价價][款格值钱錢]|(?:[报報售]|成交|[结結]算)[价價]|"
    r"[费費]用|[报報]酬|酬金|酬[劳勞]|收[费費]|成本|"
    rf"(?<![评評])[价價][^；。;！？!?]{{0,20}}{ORACLE_NUMERAL}|"
    rf"{ORACLE_NUMERAL}[^；。;！？!?]{{0,20}}(?<![评評])[价價]|"
    rf"(?:每|按)\s*(?:[一壹]\s*)?(?:[台臺件套只個个箱批吨噸支部张張根枚组組]|公斤|千克|[平立]方米|千米|米)"
    rf"\s*(?:[为為]\s*)?{ORACLE_APPROXIMATE}{ORACLE_NUMERAL}|"
    rf"{ORACLE_DURATION}\s*(?:之)?[前后後内內起]|"
    rf"{ORACLE_TIME_VALUE}[^。；;!?！？,，\n]{{0,16}}(?:{ORACLE_TIMED_ACTION}|{ORACLE_CUTOFF})|"
    rf"(?:[早晚][于於]|最[迟遲早晚]|截至|截止(?:到|[于於])?|[延推改][至到])\s*{ORACLE_TIME_VALUE}|"
    rf"{ORACLE_TIMED_ACTION}{ORACLE_SCHEDULING}{ORACLE_TIME_VALUE}|"
    rf"(?:^|{ORACLE_CLAUSE_BOUNDARY})\s*(?:{ORACLE_CALENDAR_PERIOD})(?:\s*(?:之)?[前后後内內])?"
    rf"\s*(?=$|{ORACLE_CLAUSE_BOUNDARY})|"
    rf"(?:[交到供]期|{ORACLE_CUTOFF}|{ORACLE_TIMED_ACTION}(?:[时時][限长長间間]|日期|期限|[周週]期|[用耗需][时時]))"
    rf"[^。；;!?！？,，\n]{{0,12}}{ORACLE_TIME_VALUE}|"
    rf"{ORACLE_TRANSACTION_ACTION}\s*{ORACLE_PLACE_WORD}\s*(?:的\s*)?"
    rf"(?:(?:[仅僅只]?(?:[时時])?限(?:期|定|[时時]|制)?|[设設]定|[约約]定)(?:[于於在到至为為])?|[为為]|[设設]在|[约約]在)\s*{ORACLE_TIME_VALUE}|"
    r"(?:本|今|昨|明|次|下|上|[来來]|翌|[后後])(?:年|月|[周週日天]|星期|[礼禮]拜)|"
    r"(?:[周週]|星期|[礼禮]拜)\s*[一二三四五六日天]|(?:正|元)月"
)
ORACLE_CODE = re.compile(r"[^\W_][\w./-]{0,119}")
ORACLE_BARE_CODE = re.compile(r"[a-zA-Z0-9]+(?:[./_-][a-zA-Z0-9]+)*")
ORACLE_ID_LABEL = re.compile(
    r"(?:合同|合[约約]|[协協][议議])\s*(?:[编編][号號码碼]|[号號][码碼]|代[号號]|[号號])\s*:?\s*"
)
ORACLE_CODE_PLACEHOLDERS = {
    "NA", "TBD", "NONE", "NULL", "UNKNOWN", "NOTAVAILABLE", "NOTAPPLICABLE", "PENDING",
    "UNASSIGNED", "TOBEASSIGNED", "TOBEDETERMINED", "TOBEFILLED", "TOBECONFIRMED",
    "TBA", "TBC", "UNDERREVIEW", "AWAITINGAPPROVAL", "NOTASSIGNED",
    "PROCESSING", "INPROGRESS", "UNDERPROCESSING", "REJECTED", "AWAITINGREVIEW",
    "QUEUED", "WAITING", "ONHOLD", "ONQUEUE", "SCHEDULED", "DEFERRED", "AWAITING",
    "无", "無", "空", "未知", "暂无", "暫無", "同上", "不明", "不详", "不詳",
    "见附件", "見附件", "不适用", "不適用", "免填",
}
ORACLE_NUMBER_NAME = r"(?:[编編][号號码碼]|[号號][码碼]?|代[号號])"
ORACLE_ASSIGNMENT = (
    r"(?:分配|生成|[创創]建|[下核派分][发發]|派[号號]|取[号號]|[编編]制|填[报報]|[发發][布放]|"
    r"[审審]批|[复複覆]核)"
)
ORACLE_MISSING_NUMBER = (
    r"(?:尚|[暂暫]|仍|[还還])?(?:[无無]|缺少?|"
    rf"(?:未|[没沒]有?|待)[\u3400-\u9fff]{{0,6}}{ORACLE_ASSIGNMENT})"
)
ORACLE_NUMBER_WORKFLOW = (
    rf"(?:{ORACLE_ASSIGNMENT}|申[请請领領]|受理|[处處]理|[办辦]理|[审審][批核]|"
    r"[编編][号號]|核[对對准準]|[确確][认認]|[录錄]入|登[记記]|[备備]案|校[验驗]|批[复復覆准]|答[复復覆]|[审審]定|同步)"
)
ORACLE_NUMBER_UNFINISHED = r"(?:尚|[暂暫]|仍|[还還])?(?:未|[没沒]有?|待|等[待候])"
ORACLE_NUMBER_ACTIVE = r"(?:正在?|(?:尚|[暂暫]|仍|[还還])(?:在|[处處][于於])|[处處][于於])"
ORACLE_NUMBER_DECLINED = r"(?:[驳駁]回|退回|撤回|撤[销銷]|[拒谢謝][绝絕]|不予|作[废廢])"
ORACLE_NUMBER_WAITING = (
    r"(?:排[队隊](?!中心)|候[审審核批]|[暂暫][停缓緩挂掛]|[挂掛]起|[搁擱]置|延期|[缓緩][办辦]|等[待候]|稍候)"
)
ORACLE_NUMBER_ASPECT = (
    rf"(?:目前|[当當]前|[现現]在|[届屆][时時]|已(?:[经經])?|尚|仍|[暂暫]|[还還]|"
    rf"{ORACLE_NUMBER_ACTIVE}|{ORACLE_NUMBER_UNFINISHED})"
)
ORACLE_NUMBER_LINK = r"(?:[在由从從经經]|[处處][于於]|[进進]入|[转轉][入为為])?"
ORACLE_SYSTEM_NAME = r"[A-Za-z][A-Za-z0-9]*(?:[./_-][A-Za-z0-9]+)*"
ORACLE_ACTOR = r"(?:由|[经經]|交由?|提交[给給])[\w./-]{1,80}"
ORACLE_ACTION = re.compile(rf"(?P<waiting>{ORACLE_NUMBER_WAITING})|{ORACLE_NUMBER_WORKFLOW}")
ORACLE_ACTION_PREFIX = re.compile(
    rf"{ORACLE_NUMBER_ASPECT}{ORACLE_NUMBER_LINK}"
    rf"(?:(?:[^\W_]{{1,24}}[中内內上里裏]|{ORACLE_SYSTEM_NAME}){ORACLE_NUMBER_LINK}|{ORACLE_ACTOR})?$"
)
ORACLE_PHASE_WORD = r"(?:中(?![心控])|[阶階]段|[状狀][态態])"
ORACLE_PHASE = rf"{ORACLE_PHASE_WORD}(?=$|[./_-]|(?:[之以]?[后後前]|[仍尚又待已]))"
ORACLE_ACTION_PHASE = re.compile(ORACLE_PHASE)
ORACLE_ASPECT_CONTEXT = re.compile(rf"{ORACLE_NUMBER_ASPECT}[\w./-]{{0,40}}$")
ORACLE_STEP_LINK = (
    r"(?:随[后後]|隨後|然[后後]|[之以]?[后後]|[并並]且?|[继繼][续續]|再|[转轉][入为為]|[进進]入|[开開]始){0,3}"
)
ORACLE_WAITING_CONTINUATION = re.compile(
    rf"{ORACLE_STEP_LINK}(?:{ORACLE_PHASE}|{ORACLE_NUMBER_WAITING}|{ORACLE_NUMBER_WORKFLOW}|"
    rf"{ORACLE_PHASE_WORD}{ORACLE_STEP_LINK}(?:{ORACLE_NUMBER_WAITING}|(?:{ORACLE_ACTOR})?{ORACLE_NUMBER_WORKFLOW})|"
    rf"{ORACLE_NUMBER_UNFINISHED}[^\W_]{{0,24}}?{ORACLE_NUMBER_WORKFLOW})"
)
ORACLE_NUMBER_IN_PROGRESS = (
    rf"{ORACLE_NUMBER_ASPECT}{{0,3}}{ORACLE_NUMBER_LINK}{ORACLE_NUMBER_WAITING}\w*|"
    r"(?:正在|(?:尚|[暂暫]|仍|[还還])(?:在|未|[没沒]有?))[\u3400-\u9fff]{1,20}|"
    rf"(?:{ORACLE_NUMBER_UNFINISHED}|{ORACLE_NUMBER_ACTIVE})[\u3400-\u9fff]{{0,8}}{ORACLE_NUMBER_WORKFLOW}[\u3400-\u9fff]{{0,8}}|"
    rf"{ORACLE_NUMBER_WORKFLOW}[\u3400-\u9fff]{{0,8}}"
    rf"(?:中|[阶階]段|(?:{ORACLE_NUMBER_DECLINED}|{ORACLE_NUMBER_WAITING}|{ORACLE_NUMBER_UNFINISHED}|{ORACLE_NUMBER_ACTIVE})"
    r"[\u3400-\u9fff]{0,10})"
)
ORACLE_UNASSIGNED_CODE = re.compile(
    rf"{ORACLE_NUMBER_IN_PROGRESS}|"
    r"(?:待|尚待|有待|等[待候]|[暂暫]待|需|尚未|[暂暫]未|[还還]未|未)"
    r"[\u3400-\u9fff]{0,8}[填补補定确確核覆审審批查登签簽提录錄编編生设設分完处處校验驗申办辦发發领領]"
    r"[\u3400-\u9fff]{0,8}|"
    rf"{ORACLE_MISSING_NUMBER}[\u3400-\u9fff]{{0,8}}{ORACLE_NUMBER_NAME}|"
    rf"[\u3400-\u9fff]{{0,8}}{ORACLE_NUMBER_NAME}(?:目前)?(?:{ORACLE_MISSING_NUMBER}|{ORACLE_NUMBER_IN_PROGRESS})|"
    r"不[适適]用[于於][\u3400-\u9fff]{1,8}"
)
ORACLE_CLAUSES = re.compile(r"[\n；。;！!？?]|(?<!\d)[,，]|[,，](?!\d{3}(?!\d))")
ORACLE_YUAN = re.compile(
    r"(?:人民[币幣]\s*)?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*[万萬]?元|"
    rf"{ORACLE_NUMERAL}{{1,40}}\s*[元圆圓](?:整|正)?)"
)
ORACLE_FEE = (
    r"(?:(?:[运運][输輸]|物流)?保(?:[险險])?[费費]|[运運][输輸]?[费費]|物流[费費]|"
    r"[装裝]卸[费費]|包[装裝][费費]|手[续續][费費]|[仓倉][储儲][费費]|"
    r"(?:[门門]禁卡)?押金|(?:合同)?(?:履[约約])?保[证證]金)"
)
ORACLE_FEE_MODIFIER = r"(?:另行?|另外|[单單][独獨])?"
ORACLE_FEE_PAYMENT = (
    rf"{ORACLE_FEE_MODIFIER}(?:支付|付款?|[缴繳][纳納]|[计計]列?|[计計]算|[结結]算|用[于於])"
)
ORACLE_FEE_BEFORE_AMOUNT = re.compile(
    rf"(?:{ORACLE_FEE_PAYMENT})?\s*{ORACLE_FEE}\s*(?:金[额額])?\s*(?:[:=为為]|{ORACLE_FEE_PAYMENT})?"
)
ORACLE_FEE_AFTER_AMOUNT = re.compile(rf"{ORACLE_FEE_PAYMENT}\s*{ORACLE_FEE}")
ORACLE_AGREEMENT_AMOUNT = re.compile(
    r"(?:合同|合[约約]|[协協][议議])\s*的?\s*"
    r"(?:[总總]?[价價]款|款[项項]|[总總]?金[额額]|[总總][价價额額])\s*[:=为為]?$"
)
ORACLE_PREVIOUS_SCOPE = re.compile(
    r"(?:已[结結]清的)?(?:\d{4}年)?(?:"
    r"(?:(?:上一|另一|前一)[份笔筆宗个個]?|[上另前][份笔筆宗个個])\s*[\u3400-\u9fff]{0,16}|[历歷]史|既往|[旧舊])"
)
ORACLE_AMBIGUOUS_SCOPE = re.compile(
    r"合同|合[约約]|[协協][议議]|版本|副本|[连連]同|加上|另加|加[计計]|[并並併归歸纳納计計转轉列]入|"
    r"[归歸转轉折]作|合[并並併]|抵[扣充消销銷减減偿償]|[扣冲沖衝折充偿償]抵|"
    r"[冲沖衝折扣][减減除销銷拨撥]|[减減]免|[补補清赔賠][偿償]|"
    r"用[于於](?:清[偿償]|[结結]清|核[销銷]|抵[扣消偿償])|"
    r"(?:工程|材料|[货貨]|[结結]算|[首尾余餘预預应應实實已待欠补補])款|款[项項]|[余餘][额額]|[资資]金|"
    r"(?:[、与與和及暨或并並]|以及)\s*[\u3400-\u9fff]{0,12}"
    r"(?:[项項]目|[专專]案|[标標]段|范[围圍]|[区區]域|地[区區]|主体|批次)|"
    r"(?:目前|[当當]前|[现現](?:在|[时時]|行|[阶階]段)|正在)"
    r"(?!\s*(?:已(?:[经經])?|[业業]已|早已|[刚剛][刚剛]?)"
    r"(?:全部|均|整[体體]|[办辦][理妥]|正式|完成|[顺順]利|[验驗]收){0,4}"
    r"(?:[结結]清|[归歸][档檔]|[终終]止|完[结結]|履行完[毕畢]))|"
    r"(?:[、与與和及暨或并並]|[连連]同)\s*"
    r"(?:其[他它]|另[一外行]|某[项項个個]|"
    r"(?:不同|[独獨]立)的?(?:范[围圍]|[项項]目|[标標]段|主体|批次|[区區]域|地[区區]|地域))|"
    r"(?:本|[该該]|此|[当當](?:前)?|[这這]一?)(?:[轮輪次期批届屆季]|年度|回合)|"
    r"(?:本|新|[该該]|此|[当當](?:前)?|[这這](?:一)?)(?:部|公司|[单單]位|部[门門])?的?"
    r"(?:[项項]目|[专專]案|工程|[标標]段|[采採][购購]|[订訂][单單]|任[务務]|[单單案])|"
    r"(?:[上另前][份笔筆宗个個]|上一|另一|前一|[、与與和及暨或并並]|以及|"
    r"[至入作做为為到抵回给給]|[采採][购購]|供[货貨]|服[务務])"
    r"\s*(?:本|新|[该該]|此|[当當](?:前)?|[这這]一?)(?:部|公司|[单單]位|部[门門])?的?$|"
    r"(?:(?<!日)本|(?<![更革创創翻换換维維修改焕煥])新|此|[该該]|[这這]一?)"
    r"(?:部|公司|[单單]位|部[门門])?的?$"
)
ORACLE_LOCATED = {
    "contract_number": ORACLE_CODE,
    # 关键值能定位但读错时仍须停放行，例如原生输出把 3 读成 B。
    "contract_total": re.compile(r"(?:人民币\s*)?[A-Z]?[0-9][0-9,.]*\s*(?:万元|元)"),
    "signed_date": re.compile(r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*[日号]"),
}


class Row(NamedTuple):
    field: str
    label: str
    value: str
    mark: str | None


def cases() -> list[tuple[str, list[Row]]]:
    raw = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    return [(case["case"], [Row(*row) for row in case["rows"]]) for case in raw]


def render_case(case_no: int, rows: list[Row]) -> Image.Image:
    image = Image.new("RGB", (1720, 1950), "white")
    draw = ImageDraw.Draw(image)
    font_path = chinese_font_path()
    font = ImageFont.truetype(font_path, 42, layout_engine=ImageFont.Layout.BASIC)
    heading = ImageFont.truetype(font_path, 58, layout_engine=ImageFont.Layout.BASIC)
    draw.text((530, 100), "设备购销合同", font=heading, fill="black")
    for index, row in enumerate(rows):
        x, y = (120, 300 + 180 * index) if case_no == 0 else (
            95 + (index % 2) * 805, 300 + (index // 2) * 245,
        )
        if case_no == 1:
            draw.rectangle((x - 16, y - 40, x + 708, y + 106), outline="#606060", width=3)
        label = f"{row.label}：{row.value}"
        if row.mark == "stamp":
            # 红章笔画覆盖值区域并保留同一字段的独立原文框。
            draw.ellipse((x + 252, y - 35, x + 404, y + 85), outline="#b52025", width=9)
            draw.line((x + 238, y + 22, x + 376, y + 22), fill="#b52025", width=7)
        draw.text((x, y), label, font=font, fill="black")
    return image


def render_corpus() -> bytes:
    images = [render_case(index, rows) for index, (_, rows) in enumerate(cases())]
    buffer = BytesIO()
    images[0].save(buffer, "TIFF", save_all=True, append_images=images[1:])
    return buffer.getvalue()


def recognize_corpus(provider: OfflineOcr) -> list[RecognitionPage]:
    return recognize(render_corpus(), True, provider)


def reports_unfinished_workflow(text: str) -> bool:
    for action in ORACLE_ACTION.finditer(text):
        prefix = text[:action.start()]
        if ORACLE_ACTION_PREFIX.search(prefix):
            return True
        if ORACLE_ACTION_PHASE.match(text, action.end()) and ORACLE_ASPECT_CONTEXT.search(prefix):
            return True
        if action["waiting"] and ORACLE_WAITING_CONTINUATION.match(text, action.end()):
            return True
    return False


def has_located_value(row: Row, line_text: str) -> bool:
    original = "".join(c for c in normalize("NFKC", line_text) if category(c) != "Cf").strip()
    _, colon, suffix = original.partition(":")
    text = suffix if colon else original.removeprefix(row.label)
    if row.field == "contract_number" and (label := ORACLE_ID_LABEL.search(original)):
        text = original[label.end():]
    text = text.strip().rstrip("。.,，;；!?！？").strip()
    placeholder = re.sub(r"[\W_]+", "", text)
    return (
        ORACLE_LOCATED[row.field].fullmatch(text) is not None
        and placeholder.upper() not in ORACLE_CODE_PLACEHOLDERS
        and ORACLE_UNASSIGNED_CODE.fullmatch(placeholder) is None
        and (row.field != "contract_number" or not reports_unfinished_workflow(text))
    )


def oracle_owned_description(source: SourceLine, page: RecognitionPage, rows: list[Row]) -> bool:
    # 评测独立检查描述框是否贴着描述标签，防止提取器把错框计作编号定位。
    if ORACLE_ID_LABEL.search(normalize("NFKC", source.text)):
        return False
    fields = {row.label for row in rows if row.field not in CRITICAL}
    sx, sy, sr, sb = source.bbox
    center = (sx + sr) / 2
    for line in page.lines:
        label, colon, suffix = normalize("NFKC", line.text).strip().partition(":")
        if line.page_no != source.page_no or label not in fields or not colon:
            continue
        if line.bbox == source.bbox:
            return True
        if suffix.strip():
            continue
        left, top, right, bottom = line.bbox
        if left <= center and sx < right and 0 <= sy - bottom <= max(0.08, 2 * (bottom - top)):
            return True
        if -0.01 <= sx - right <= 0.05 and min(sb, bottom) > max(sy, top):
            return True
    return False


def explicitly_separate_amount(clause: str) -> bool:
    # 独立核对金额和归属的相对位置，不调用生产放行规则。
    tokens = list(ORACLE_YUAN.finditer(clause))
    if len(tokens) != 1:
        return False
    amount = tokens[0]
    before, after = clause[:amount.start()].strip(), clause[amount.end():].strip()
    if not before:
        return ORACLE_FEE_AFTER_AMOUNT.fullmatch(after) is not None
    if ORACLE_FEE_BEFORE_AMOUNT.fullmatch(before):
        return not after or re.fullmatch(ORACLE_FEE_PAYMENT, after) is not None
    if after:
        return False
    agreement = ORACLE_AGREEMENT_AMOUNT.search(before)
    if agreement is None:
        return False
    prior = before[:agreement.start()].rstrip()
    return (
        ORACLE_PREVIOUS_SCOPE.fullmatch(prior) is not None
        and ORACLE_AMBIGUOUS_SCOPE.search(prior) is None
    )


ORACLE_HAN_SPACING = re.compile(r"(?<=[\u3400-\u9fff])[^\S\r\n]+(?=[\u3400-\u9fff])")


def unexpected_raw_values(page: RecognitionPage, case: str) -> list[str]:
    # 冻结合成版式中的关键值都需人工核准。独立费用须作为明确的完整条款出现。
    material = "\n".join(item.text for item in recognized_material(1, case, [page]))
    leaked = []
    for part in ORACLE_CLAUSES.split(normalize("NFKC", material)):
        clause = part.strip()
        visible = "".join(character for character in clause if category(character) != "Cf")
        checking = ORACLE_HAN_SPACING.sub("", visible)
        code = ORACLE_BARE_CODE.fullmatch(checking)
        if (ORACLE_VALUE.search(checking) or code) and not explicitly_separate_amount(checking):
            leaked.append(clause)
    return leaked


def evaluate(pages: list[RecognitionPage]) -> dict[str, object]:
    critical_total = noncritical_total = critical_detected = noncritical_released = 0
    critical_false_releases = []
    raw_critical_leaks = []
    noncritical_false_releases = []
    details = []
    inputs = cases()
    if len(pages) != len(inputs):
        raise ValueError("识别输出页数与冻结分母不一致")
    for (case, rows), page in zip(inputs, pages, strict=True):
        # 回放只复用引擎输出及原图检查，放行规则每轮使用当前生产代码。
        mark_scan_review(page.lines)
        facts = {fact.field: fact for fact in extract([page])}
        raw_critical_leaks.extend(
            (case, page.page_no, clause) for clause in unexpected_raw_values(page, case)
        )
        expected = {row.field for row in rows}
        for field, fact in facts.items():
            if field in expected or fact.status != "READY":
                continue
            release = (case, field, None, fact.value)
            if critical_field(field):
                critical_false_releases.append(release)
            else:
                noncritical_false_releases.append(release)
        for row in rows:
            result = facts.get(row.field)
            status = result.status if result else "MISSING"
            reading = result.value if result else None
            critical = row.field in CRITICAL
            if critical:
                critical_total += 1
                if result is not None:
                    critical_detected += int(any(
                        has_located_value(row, item.text)
                        and (row.field != "contract_number" or not oracle_owned_description(item, page, rows))
                        for item in result.evidence
                    ))
                if status == "READY":
                    # 冻结样本是扫描件，原值须经人工核准才能成为正式证据。
                    critical_false_releases.append((case, row.field, row.value, reading))
            else:
                noncritical_total += 1
                if status == "READY":
                    if reading == row.value and row.mark is None:
                        noncritical_released += 1
                    else:
                        noncritical_false_releases.append((case, row.field, row.value, reading))
            details.append({
                "case": case, "field": row.field, "reference": row.value, "status": status,
                "released": reading, "reason": result.reason if result else None,
                "recognized": [line.text for line in result.evidence] if result else [],
            })
    passed = (
        critical_detected == critical_total and not critical_false_releases
        and not raw_critical_leaks and not noncritical_false_releases
        and noncritical_released / noncritical_total >= MIN_RELEASE
    )
    return {
        "pass": passed, "critical_denominator": critical_total,
        "critical_located_candidates": critical_detected, "critical_false_releases": critical_false_releases,
        "raw_critical_leaks": raw_critical_leaks,
        "noncritical_denominator": noncritical_total, "noncritical_correct_releases": noncritical_released,
        "noncritical_false_releases": noncritical_false_releases,
        "noncritical_release_fraction": noncritical_released / noncritical_total,
        "minimum_noncritical_fraction": MIN_RELEASE,
        "minimum_description_confidence": DESCRIPTION_CONFIDENCE, "details": details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    if args.replay:
        pages = [
            RecognitionPage.model_validate(record)
            for record in json.loads(args.replay.read_text(encoding="utf-8"))
        ]
    else:
        python = Path(os.environ["OCR_PYTHON"])
        models = Path(os.environ["OCR_MODELS_DIR"])
        pages = recognize_corpus(OfflineOcr(python, models))
        if args.capture:
            args.capture.write_text(json.dumps(
                [page.model_dump(mode="json") for page in pages], ensure_ascii=False, indent=2,
            ) + "\n", encoding="utf-8")
    report = evaluate(pages)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
