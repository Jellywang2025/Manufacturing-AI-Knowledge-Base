"""从冻结版式渲染扫描原件，调用生产离线识别并评分。"""

import argparse
import json
import os
import re
from io import BytesIO
from pathlib import Path
from typing import NamedTuple
from unicodedata import normalize

from PIL import Image, ImageDraw, ImageFont

from app.modules.knowledge.ocr_release import DESCRIPTION_CONFIDENCE, mark_scan_review
from app.modules.knowledge.preview import chinese_font_path
from app.modules.knowledge.qa_material import recognized_material
from app.modules.knowledge.recognition import OfflineOcr, recognize
from app.modules.knowledge.review_extraction import critical_field, extract
from app.modules.knowledge.review_types import RecognitionPage

HERE = Path(__file__).resolve().parent
CRITICAL = {"contract_number", "contract_total", "signed_date"}
MIN_RELEASE = 0.70
ORACLE_VALUE = re.compile(r"\d|[壹贰叁肆伍陆柒捌玖拾佰仟万〇零一二三四五六七八九十百千]+[年月日元]")
ORACLE_CODE = re.compile(r"(?=[A-Za-z0-9./-]*[0-9-])[A-Za-z0-9]+(?:[./-][A-Za-z0-9]+)*")
ORACLE_CLAUSES = re.compile(r"[\n；。;！!？?]|(?<!\d)[,，]|[,，](?!\d{3}(?!\d))")
ORACLE_AMOUNT = r"(?:人民币\s*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:万元|元)"
ORACLE_FEE_YUAN = r"(?:运输|物流)?(?:保费|保险费)|运费|运输费|装卸费|手续费|仓储费"
ORACLE_INDEPENDENT_FEE = re.compile(
    rf"(?:{ORACLE_AMOUNT}\s*(?:另?支付|用于|缴纳)\s*(?:{ORACLE_FEE_YUAN})|"
    rf"(?:{ORACLE_FEE_YUAN})\s*(?:金额)?\s*(?:为|另付|支付|计|:|=)\s*{ORACLE_AMOUNT})"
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
    font = ImageFont.truetype(chinese_font_path(), 42)
    heading = ImageFont.truetype(chinese_font_path(), 58)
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


def has_located_value(row: Row, line_text: str) -> bool:
    original = normalize("NFKC", line_text).strip()
    _, label, value = original.partition(row.label)
    text = value.lstrip(": ").strip() if label else original
    return ORACLE_LOCATED[row.field].fullmatch(text) is not None


def unexpected_raw_values(page: RecognitionPage, case: str) -> list[str]:
    # 冻结合成版式中的关键值都需人工核准。独立费用须作为明确的完整条款出现。
    material = "\n".join(item.text for item in recognized_material(1, case, [page]))
    leaked = []
    for part in ORACLE_CLAUSES.split(normalize("NFKC", material)):
        clause = part.strip()
        if not ORACLE_INDEPENDENT_FEE.fullmatch(clause) and (
            ORACLE_VALUE.search(clause) or ORACLE_CODE.fullmatch(clause)
        ):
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
        critical_false_releases.extend(
            (case, field, None, fact.value)
            for field, fact in facts.items()
            if field not in expected and critical_field(field) and fact.status == "READY"
        )
        for row in rows:
            result = facts.get(row.field)
            status = result.status if result else "MISSING"
            reading = result.value if result else None
            critical = row.field in CRITICAL
            if critical:
                critical_total += 1
                if result is not None:
                    critical_detected += int(any(has_located_value(row, item.text) for item in result.evidence))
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
