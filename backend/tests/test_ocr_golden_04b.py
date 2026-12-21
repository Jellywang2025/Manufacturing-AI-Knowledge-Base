import json
import os
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Any
from unicodedata import normalize
from unittest.mock import patch

import pytest
from PIL import Image, ImageFont, ImageSequence, features

from app.modules.knowledge.ocr_release import mark_scan_review
from app.modules.knowledge.qa_material import formal_source, recognized_material
from app.modules.knowledge.review_extraction import Fact, extract
from app.modules.knowledge.review_models import FormalEvidence
from app.modules.knowledge.review_service import (
    decision_value,
    wrapped_deadline_fact,
    wrapped_deadline_origin,
)
from app.modules.knowledge.review_types import RecognitionPage, ReviewDecision, SourceLine
from evals.ocr import replay
from evals.ocr.replay import HERE, evaluate, render_corpus
from tests.test_knowledge_library_contract import (
    SPACES,
    LibraryUsers,
    document_url,
    library,  # noqa: F401
    library_permission_case,  # noqa: F401
)


@pytest.mark.slow
def test_ac02_gate_replays_real_ocr_for_two_contract_layouts() -> None:
    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    result = evaluate([RecognitionPage.model_validate(record) for record in raw])
    assert result["critical_denominator"] == result["critical_located_candidates"] == 6
    assert result["critical_false_releases"] == []
    assert result["raw_critical_leaks"] == []
    assert result["noncritical_denominator"] == 8
    assert result["pass"], result


@pytest.mark.slow
def test_ac02_golden_renders_with_the_frozen_font_layout() -> None:
    font = replay.chinese_font_path()
    with patch.object(ImageFont, "truetype", wraps=ImageFont.truetype) as load_font:
        raw = render_corpus()

    # 本机排版默认值会随系统库变化。标题和正文必须始终显式使用同一排版引擎。
    assert [call.kwargs.get("layout_engine") for call in load_font.call_args_list] == [
        ImageFont.Layout.BASIC,
    ] * 4
    if (
        sha256(font.read_bytes()).hexdigest() == "2420e8078af796b19a3f6ef13de527a1a91c1e7171eea115926c614ced1009b3"
        and features.version("pil") == "12.3.0"
        and features.version("freetype2") == "2.14.3"
    ):
        with Image.open(BytesIO(raw)) as image:
            hashes = [sha256(frame.tobytes()).hexdigest() for frame in ImageSequence.Iterator(image)]
        assert hashes == [
            "8e65f721960d44c2c3ec8aea4f5cece1896c04f95a06a05cd00eff4cf1f22c6e",
            "60d22792924b0c65e8b18d77d5eb80528b7d67cb954db77b6eba7c0fc045e55c",
        ]


@pytest.mark.parametrize(
    "quality",
    [
        pytest.param({}, id="scan-release-only"),
        pytest.param({"review_required": True}, id="explicit-review"),
        pytest.param({"crossed_out": True}, id="crossed-out"),
        pytest.param({"red_ratio": 0.2}, id="seal"),
        pytest.param({"confidence": 0.6}, id="low-confidence"),
    ],
)
def test_ac02_wrapped_delivery_verification_preserves_scan_release_and_quality_gates(
    quality: dict[str, bool | float],
) -> None:
    texts = [
        "卖方应于2046年8月14日前完成价值27万元循环水泵的全部供货，",
        "并保证买方指定清单循环水泵到货率≥97%。",
        "将上述货物在收货方指定卸货月台清点完毕之后交付，",
        "符合现场使用要求，并具备使用条件。",
    ]
    page = RecognitionPage.model_validate({
        "page_no": 2, "source": "LOCAL_CPU",
        "lines": [
            {
                "page_no": 2,
                "text": text,
                "bbox": (0.16 if index == 0 else 0.10, 0.12 + index * 0.028, 0.83, 0.138 + index * 0.028),
                "confidence": 0.999,
            } | (quality if index == 0 else {})
            for index, text in enumerate(texts)
        ],
    })

    [pending] = extract([page])
    assert (pending.field, pending.status, pending.value) == ("completion_deadline", "PENDING", None)
    origin = wrapped_deadline_origin(pending)
    assert origin is not None

    if quality:
        with pytest.raises(ValueError, match="无法核验交付义务与原日期框"):
            wrapped_deadline_fact(origin, {2: page})
    else:
        verified, matched = wrapped_deadline_fact(origin, {2: page})
        assert verified.value == "2046-08-14"
        assert [(line.text, line.bbox) for line in verified.evidence] == [
            (line.text, line.bbox) for line in page.lines
        ]
        assert matched.goods == origin.goods

    assert page.lines[0].from_scan and page.lines[0].scan_whole_line
    assert extract([page])[0].status == "PENDING"
    assert all("2046年8月14日" not in item.text for item in recognized_material(1, "合成合同", [page]))


def test_ac02_legacy_scan_excludes_raw_critical_values_but_keeps_formal_evidence() -> None:
    lines: list[dict[str, Any]] = [
        {
            "page_no": 1, "bbox": [0.1, row * 0.1, 0.64, row * 0.1 + 0.04],
            "text": text, "confidence": 1,
        }
        for row, text in enumerate((
            "合同编号：", "HX-B", "本合同金额：780000元", "签订日期：2031年4月18日",
            "产品描述：耐用工业泵", "保留人工待核",
        ))
    ]
    lines[-1]["review_required"] = True
    # 合同号的值独立位于标签下一行，包含纯字母以覆盖仅按数字匹配的漏判。
    lines[1]["bbox"] = [0.1, 0.075, 0.3, 0.1]
    original = {"page_no": 1, "source": "LOCAL_CPU", "lines": lines}
    snapshot = json.dumps(original, ensure_ascii=False)
    page = RecognitionPage.model_validate(original)
    result = " ".join(item.text for item in recognized_material(1, "试验合同.pdf", [page]))
    for raw in ("HX-B", "合同编号", "780000", "2031年4月18日", "保留人工待核"):
        assert raw not in result
    assert "耐用工业泵" in result
    assert json.dumps(original, ensure_ascii=False) == snapshot

    electronic = RecognitionPage.model_validate(original | {"source": "ELECTRONIC"})
    electronic_result = " ".join(
        item.text for item in recognized_material(1, "电子合同.pdf", [electronic])
    )
    for raw in ("HX-B", "780000", "2031年4月18日", "耐用工业泵"):
        assert raw in electronic_result
    approved = formal_source(FormalEvidence(
        id=77, document_id=1, field="contract_total",
        data={"label": "合同总金额", "value": "180000", "evidence": [lines[2]]},
    ))
    assert approved is not None
    assert approved.excerpt == "合同总金额 180000元"
    assert approved.bbox == tuple(lines[2]["bbox"])


@pytest.mark.parametrize("value_box", [(0.1, 0.149, 0.33, 0.182), (0.297, 0.1, 0.5, 0.135)])
@pytest.mark.parametrize("value", ["AB-CD", "ABC。", "华兴甲。", "ＡＢＣ_Ｃ。"])
def test_ac02_scanned_labeled_value_survives_overlap_detection(
    value_box: tuple[float, float, float, float], value: str,
) -> None:
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [
            {"page_no": 1, "bbox": (0.1, 0.1, 0.3, 0.15), "text": "采购合同编号：", "confidence": 1},
            {"page_no": 1, "bbox": value_box, "text": value, "confidence": 1},
        ],
    })
    assert not list(recognized_material(1, "采购合同", [page]))

    [fact] = extract([page])
    assert fact.status == "PENDING"
    assert [source.text for source in fact.evidence] == ["采购合同编号：", value]
    assert fact.evidence[-1].bbox == value_box


@pytest.mark.parametrize("value_box", [
    (0.34, 0.10, 0.55, 0.15), (0.4, 0.10, 0.55, 0.15),
    (0.40, 0.11, 0.55, 0.13), (0.20, 0.21, 0.38, 0.25),
    (0.075, 0.144, 0.099, 0.153),
])
@pytest.mark.parametrize("stored", [True, False])
def test_ac02_associates_the_first_value_in_a_widely_spaced_scan_row(
    stored: bool, value_box: tuple[float, float, float, float],
) -> None:
    lines = [
        SourceLine(page_no=1, bbox=(0.1, 0.10, 0.28, 0.15), text="合同号码：", confidence=0.999),
        SourceLine(page_no=1, bbox=value_box, text="ABC。", confidence=0.999),
        SourceLine(page_no=1, bbox=(0.58, 0.10, 0.71, 0.15), text="产品描述：", confidence=0.999),
        SourceLine(page_no=1, bbox=(0.73, 0.10, 0.92, 0.15), text="工业泵", confidence=0.999),
    ]
    # 新页经正常扫描入口标记，旧页由 JSON 读入补判，均不改动原来的文本和原框。
    page = RecognitionPage(page_no=1, source="LOCAL_CPU", lines=lines)
    if stored:
        page = RecognitionPage.model_validate_json(page.model_dump_json())
    else:
        mark_scan_review(page.lines)
    result = " ".join(item.text for item in recognized_material(1, "合成合同", [page]))
    assert "ABC" not in result
    assert "工业泵" in result
    number = next(item for item in extract([page]) if item.field == "contract_number")
    assert number.status == "PENDING"
    assert [source.text for source in number.evidence] == ["合同号码：", "ABC。"]
    assert number.evidence[-1].bbox == lines[1].bbox


def test_ac02_different_field_in_the_same_row_interrupts_number_lookup() -> None:
    lines = [
        SourceLine(page_no=1, bbox=(0.10, 0.10, 0.28, 0.15), text="合同号码：", confidence=0.999),
        SourceLine(page_no=1, bbox=(0.33, 0.10, 0.50, 0.15), text="产品描述：", confidence=0.999),
        SourceLine(page_no=1, bbox=(0.52, 0.10, 0.80, 0.15), text="工业泵", confidence=0.999),
    ]
    page = RecognitionPage(page_no=1, source="LOCAL_CPU", lines=lines)
    mark_scan_review(page.lines)
    material_text = " ".join(item.text for item in recognized_material(1, "合成合同", [page]))
    assert "工业泵" in material_text
    number = next(item for item in extract([page]) if item.field == "contract_number")
    assert [source.text for source in number.evidence] == ["合同号码："]


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize(("label", "value"), [("合\u200b同号码：", "ABC。"), ("合同号码：", "A\u200bBC。")])
def test_ac02_split_scanned_number_ignores_formatting_without_rewriting_original(
    stored: bool, label: str, value: str,
) -> None:
    box = (0.40, 0.10, 0.55, 0.15)
    page = RecognitionPage(page_no=1, source="LOCAL_CPU", lines=[
        SourceLine(page_no=1, bbox=(0.10, 0.10, 0.28, 0.15), text=label, confidence=0.999),
        SourceLine(page_no=1, bbox=box, text=value, confidence=0.999),
    ])
    if stored:
        page = RecognitionPage.model_validate_json(page.model_dump_json())
    else:
        mark_scan_review(page.lines)
    assert not list(recognized_material(1, "合成合同", [page]))
    [number] = extract([page])
    assert number.field == "contract_number" and number.status == "PENDING"
    assert [(line.text, line.bbox) for line in number.evidence][-1] == (value, box)


@pytest.mark.parametrize("left", [0.24, 0.27, 0.285])
@pytest.mark.slow
def test_ac02_number_lookup_does_not_take_a_neighboring_columns_value(
    left: float, monkeypatch: pytest.MonkeyPatch,
) -> None:
    label = SourceLine(page_no=1, bbox=(0.10, 0.10, 0.28, 0.15), text="合同号码：", confidence=0.999)
    other_label = SourceLine(page_no=1, bbox=(0.27, 0.10, 0.44, 0.15), text="产品描述：", confidence=0.999)
    value = SourceLine(page_no=1, bbox=(left, 0.21, 0.45, 0.25), text="工业泵", confidence=0.999)
    page = RecognitionPage(page_no=1, source="LOCAL_CPU", lines=[label, other_label, value])
    mark_scan_review(page.lines)
    material_text = " ".join(item.text for item in recognized_material(1, "合成合同", [page]))
    assert "工业泵" in material_text
    number = next(item for item in extract([page]) if item.field == "contract_number")
    assert [source.text for source in number.evidence] == ["合同号码："]

    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    pages = [RecognitionPage.model_validate(item) for item in raw]
    existing = next(line for line in pages[0].lines if "HX-A407" in line.text)
    pages[0].lines.remove(existing)
    pages[0].lines.extend([label, other_label, value])
    result = evaluate(pages)
    assert result["critical_located_candidates"] == 5
    assert not result["pass"]

    def extraction_with_wrong_box(input_pages: list[RecognitionPage]) -> list[Fact]:
        return [
            fact.model_copy(update={"evidence": [label, value]})
            if fact.field == "contract_number" and input_pages[0] is pages[0] else fact
            for fact in extract(input_pages)
        ]

    # 注入一条故意错框的提取结果，只验证评分独立识别错框。
    monkeypatch.setattr(replay, "extract", extraction_with_wrong_box)
    wrong = evaluate(pages)
    assert wrong["critical_located_candidates"] == 5
    assert not wrong["pass"]


def test_ac02_unlabeled_independent_fee_is_not_a_number_cell() -> None:
    label = SourceLine(page_no=1, bbox=(0.10, 0.10, 0.28, 0.15), text="合同号码：", confidence=0.999)
    fee = SourceLine(page_no=1, bbox=(0.40, 0.10, 0.60, 0.15), text="运输保费300元", confidence=0.999)
    page = RecognitionPage.model_validate_json(
        RecognitionPage(page_no=1, source="LOCAL_CPU", lines=[label, fee]).model_dump_json()
    )
    [material] = recognized_material(1, "合成合同", [page])
    assert material.text == fee.text
    assert material.sources[0].bbox == fee.bbox
    [number] = extract([page])
    assert [source.text for source in number.evidence] == ["合同号码："]


def test_ac02_typed_scan_number_and_signed_date_require_review() -> None:
    page = RecognitionPage(
        page_no=1, source="LOCAL_CPU",
        lines=[
            SourceLine(page_no=1, bbox=(0.1, 0.1, 0.5, 0.14), text="合同编号：AB-CD", confidence=1),
            SourceLine(page_no=1, bbox=(0.1, 0.2, 0.5, 0.24), text="签订日期：2031年4月18日", confidence=1),
        ],
    )
    assert {(item.field, item.status) for item in extract([page])} == {
        ("contract_number", "PENDING"), ("signed_date", "PENDING"),
    }


@pytest.mark.parametrize("fee", [
    "人民币18000元支付运输保费",
    "运输保费为人民币18000元",
    "另付运输保费人民币18000元",
    "另行支付运输保费人民币18000元",
    "运输保费另计人民币18000元",
    "人民币18000元单独支付装卸费",
    "运输保费三百元",
    "履约保证金为人民币18000元",
    "门禁卡押金为人民币18000元",
    "另一份设备采购合同总金额为人民币780000元",
    "前一份服务采购合同总金额为人民币780000元",
    "另一采购合同总金额为人民币780000元",
    "前一份设备供应及安装合同总金额为人民币780000元",
    "前份服务采购合同总金额为人民币780000元",
    "前份目前已结清的采购合同总金额为人民币780000元",
    "前份目前已全部结清的采购合同总金额为人民币780000元",
    "前份目前已顺利办理结清的采购合同总金额为人民币780000元",
    "前份目前已经办理结清的采购合同总金额为人民币780000元",
    "另一份现在已归档的设备采购合同总金额为人民币780000元",
    "另一份切割及本色阳极氧化合同总金额为人民币780000元",
    "另一份装配与本地调试合同总金额为人民币780000元",
    "另一份设备采购和现场装配合同总金额为人民币780000元",
    "前份日本合同总金额为人民币780000元",
    "前份设备更新合同总金额为人民币780000元",
    "运输保费另行结算人民币18000元",
    "运输保费人民币18000元另行结算",
    "運輸保費為人民幣五百元",
])
@pytest.mark.slow
def test_ac02_gold_scoring_uses_clauses_instead_of_same_value_substrings(fee: str) -> None:
    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    pages = [RecognitionPage.model_validate(item) for item in raw]
    pages[0].lines.append(SourceLine(
        page_no=1, bbox=(0.1, 0.91, 0.9, 0.95), text=fee, confidence=1,
    ))
    assert any(fee in item.text for item in recognized_material(1, "合成合同", pages))
    assert evaluate(pages)["pass"]


@pytest.mark.parametrize(
    "label_only", [
        "合同编号：", "采购合同编号", "合同编号：待定", "合同编号：TBD", "合同编号：N-A",
        "合同编号：待填写。", "合同号码：待确认", "合同号码：待补录",
        "合同号码：待確認。", "合同号码：待補錄。", "合同号码：待确认／。",
        "合同号码：待-批准。", "合同号码：不適用。", "合同号码：等候編號。",
        "合同号码：尚無編號。", "合同号码：審批中。", "合同号码：核准待定。",
        "合同号码：尚無正式編號。", "合同号码：审批流程中。", "合同号码：等待主管批准。",
        "合同号码：尚无正式号码。", "合同号码：审批流程尚未结束。",
        "合同号码：暂缺正式号码。", "合同号码：审批流程还没结束。",
        "合同号码：正式号码暂缺。", "合同号码：审批流程还没全部完成。",
        "合同号码：号码尚未分配。",
        "合同号码：合同号暂未下发。",
        "合同号码：合同編碼仍待核發。",
        "合同号码：合约号码还没有分配。",
        "合同号码：正式合同号暂缺。",
        "合同号码：合同号尚在申请中。",
        "合同号码：合同号申请中。",
        "合同号码：正式号码仍在复核阶段。",
        "合同编号：尚在申请中。",
        "合同编号：申请中。",
        "合同编号：仍处于核发阶段。",
        "合同编号：申请尚未完成。",
        "合同编号：受理还未办结。",
        "合同编号：校验还在进行中。",
        "合同编号：处理中。",
        "合同编号：正在办理。",
        "合同编号：尚未受理。",
        "合同编号：申请未获批准。",
        "合同编号：申请已提出仍未返回核准结果。",
        "合同编号：待受理。",
        "合同编号：受理尚在排队。",
        "合同编号：申请已被驳回。",
        "合同编号：正在补填。",
        "合同编号：PROCESSING。",
        "合同编号：IN-PROGRESS。",
        "合同编号：受理排队。",
        "合同编号：QUEUED。",
        "合同编号：ON-HOLD。",
        "合同编号：核对候审。",
        "合同编号：已排队。",
        "合同编号：已挂起。",
        "合同编号：已经暂停。",
        "合同编号：已排队中。",
        "合同编号：已挂起状态。",
        "合同编号：已经暂停阶段。",
        "合同编号：已在排队中。",
        "合同编号：已处于挂起状态。",
        "合同编号：已经进入暂停流程。",
        "合同编号：已处于排队等待中。",
        "合同编号：已经进入挂起等待状态。",
        "合同编号：排队等候中。",
        "合同编号：挂起等待。",
        "合同编号：已处于排队等待。",
        "合同编号：已经进入挂起并等待。",
        "合同编号：稍候。",
        "合同编号：挂起等待批复。",
        "合同编号：已挂起等待审批。",
        "合同编号：排队等待上级批准。",
        "合同编号：暂停等候材料审核。",
        "合同编号：已挂起等待审批结果。",
        "合同编号：挂起等待领导批示。",
        "合同编号：排队等候另行通知。",
        "合同编号：挂起等待ERP反馈。",
        "合同编号：已处于排队等待3日再分配。",
        "合同编号：正在挂起等待ERP在3日内反馈。",
        "合同编号：正排队等候ERP在3日内反馈。",
        "合同编号：目前正处于排队等待ERP通知。",
        "合同编号：暂待排队等待ERP。",
        "合同编号：正在ERP中排队等待分配。",
        "合同编号：目前正在ERP中排队等候。",
        "合同编号：ERP已排队等待分配。",
        "合同编号：目前仍在流转平台内挂起等待核准。",
        "合同编号：OA正在挂起。",
        "合同编号：WMS排队待核发。",
        "合同编号：采购平台排队中。",
        "合同编号：MES正在工单平台内处理中。",
        "合同编号：CMMS已转为挂起等待同步。",
        "合同编号：OA挂起等待安排。",
        "合同编号：排队等候平台处理。",
        "合同编号：OA正在处理流程。",
        "合同编号：届时在项目平台内暂停等候复核。",
        "合同编号：WMS排队待下发。",
        "合同编号：采购平台排队待生成。",
        "合同编号：MES正在工单平台处理中。",
        "合同编号：Q-ERP正在Q-ERP处理中。",
        "合同编号：WMS排队处理中。",
        "合同编号：采购平台挂起后等待同步。",
        "合同编号：系統仍在SAP-B1分配中。",
        "合同编号：R2已排隊然後等候派號。",
        "合同编号：审批平台暂停随后进入待编制。",
        "合同编号：配送系统暂缓后开始核发。",
        "合同编号：WMS排队待财务下发。",
        "合同编号：OA正在工单中心排队中。",
        "合同编号：Q-ERP正在SAP-B1派号。",
        "合同编号：Q-ERP正在SAP-B1派号后下发。",
        "合同编号：采购平台排队中由财务复核。",
        "合同编号：对接系统正在由OA-2027.06复核。",
        "合同编号：仓储平台暂挂状态由管理员编制。",
        "合同编号：WMS排队中随后由法务确认。",
        "合同编号：ERP正在OA-B2/3同步生成。",
        "合同编号：采购平台排队中由OA-2027.06复核。",
        "合同编号：对接系统正在由采购平台复核。",
        "合同编号：Q-ERP正在SAP-B1-2027.06/3派号。",
        "合同编号：仓储平台暂挂状态由OA-B1编制。",
        "合同编号：WMS排队中随后由OA-B1确认。",
        "合同编号：工作台排队中经MRP-10/02转人工复核。",
    ],
)
@pytest.mark.slow
def test_ac02_golden_requires_a_located_value(label_only: str) -> None:
    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    pages = [RecognitionPage.model_validate(item) for item in raw]
    # 标签和缺值占位都不能算成找到值框，关键字段分母保持冻结。
    matching = next(item for item in pages[0].lines if "HX-A407" in item.text)
    matching.text = label_only
    number_without_value = evaluate(pages)
    assert number_without_value["critical_denominator"] == 6
    assert number_without_value["critical_located_candidates"] == 5
    assert not number_without_value["pass"]


@pytest.mark.parametrize(("label", "value"), [
    ("合同编号", "ABC"),
    ("合同号码", "ABC"),
    ("合同编码", "ABC"),
    ("合约编号", "ABC"),
    ("采购协议代号", "ABC"),
    ("合同号码", "ABC。"),
    ("合同号码", "ERP排队甲"),
    ("合同号码", "HX-挂起-A-07"),
    ("合同号码", "HX-华兴排队中心-A-07"),
    ("合同号码", "排队中心HX-07"),
    ("合同号码", "HX-华兴排队中文组-A-07"),
    ("合同号码", "Q-ERP-SAP-B1"),
    ("合同号码", "HX-华兴排队中控复核组-A-07"),
    ("合同号码", "华兴甲"),
    ("合同号码", "ＡＢＣ_Ｃ"),
])
@pytest.mark.slow
def test_ac02_golden_counts_a_located_code(label: str, value: str) -> None:
    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    pages = [RecognitionPage.model_validate(item) for item in raw]
    matching = next(item for item in pages[0].lines if "HX-A407" in item.text)
    matching.text = f"{label}：{value}"
    result = evaluate(pages)
    assert result["critical_denominator"] == result["critical_located_candidates"] == 6
    assert result["pass"]


@pytest.mark.parametrize("critical", [
    "合同价税总计人民币780000元（含运费）",
    "合同价款为三百美元",
    "货款为三百加元",
    "应付伍佰英镑",
    "本批货物应于二〇二七年底交付",
    "本批货物应于明年初交付",
    "本批货物应于六月交付",
    "本合同成交价为三百万越南盾",
    "设备价款为三百瑞士法郎",
    "设备售价为三百沙特里亚尔",
    "设备作价三百肯尼亚先令",
    "设备作价三百沙特里 亚尔",
    "本合同费用为二百博茨瓦纳普拉",
    "設備作價兩萬歐羅",
    "设备每台三百博茨瓦纳普拉",
    "前份采购连同当轮项目合同总金额为人民币780000元",
    "前份採購與本輪項目合同总金额为人民币780000元",
    "前份採購與本輪專案合同总金额为人民币780000元",
    "前份采购连同当轮的项目合同总金额为人民币780000元",
    "前份采购连同本部项目合同总金额为人民币780000元",
    "前份采购与目前项目合同总金额为人民币780000元",
    "前份采购与目前正在实施的项目合同总金额为人民币780000元",
    "前份采购与当前轮次的配套项目合同总金额为人民币780000元",
    "前份采购与当前配套项目合同总金额为人民币780000元",
    "前份采购与现阶段实施的工程合同总金额为人民币780000元",
    "前份采购与其它范围的项目合同总金额为人民币780000元",
    "前份采购连同不同范围的项目合同总金额为人民币780000元",
    "前份采购连同独立标段合同总金额为人民币780000元",
    "前份采购与不同区域的项目合同总金额为人民币780000元",
    "前份采购与本期的配套项目合同总金额为人民币780000元",
    "前份采购与本輪配套專案合同总金额为人民币780000元",
    "前份采购与本轮项目合同总金额为人民币780000元",
    "每臺新臺幣兩萬",
    "每臺美元兩萬",
    "每臺usd兩萬",
    "每臺美元約兩萬",
    "新西蘭元兩萬",
    "加拿大元兩萬",
    "哈萨克斯坦坚戈两万",
    "汤加潘加两万",
    "哈萨克斯坦坚戈约九",
    "汤加潘加约九",
    "汤加潘加约八左右",
    "阿尔巴尼亚列克约七整",
    "两昼夜即可到货",
    "半天即可抵达",
    "半天到货",
    "三天即可交货",
    "半天交货",
    "半周交货",
    "兩週後交貨",
    "兩週半後交貨",
    "半个工作日内交货",
    "設備總金額為兩萬",
    "設備每臺應付三百亞美尼亞德拉姆",
    "下週五交貨",
    "另一笔采购与本项目合同总金额为人民币780000元",
    "前一份合同与本采购合同总金额780000元",
    "另一份合同的副本按本合同总金额为人民币780000元",
    "合同签订于二〇二七年元月十八日",
    "本批货物应于二〇二七年一月底交付",
    "运输保费三百元于二千零二十七年一月十八日交货时结算",
    "前一份合同运费为500元并于二〇三一年七月二日完成本批交货",
    "交付地点：本地仓库（月底前交货）",
    "交付地点：本地仓库（半夜前抵达）",
    "交付地点：本地仓库（汤加潘加约九以内）",
    "交付地点：本地仓库（巴拿马巴波亚约三到五）",
    "前份采购连同剩余标段合同总金额为人民币780000元",
    "前份采购连同未说明范围的项目合同总金额为人民币780000元",
    "前份采购以及并入工程二次采购项目合同总金额为人民币780000元",
    "前份采购加上独立标段加上不同区域工程合同总金额为人民币780000元",
    "交付地点：买方仓库（汤加潘加八左右）",
    "交付地点：买方仓库（阿尔巴尼亚列克七整）",
    "承诺交期为半天",
    "前份采购加上异地安装工程合同总金额为人民币780000元",
    "前份采购另加剩余标段合同总金额为人民币780000元",
    "前份采购与本合同总金额为人民币780000元",
    "前份采购与本部合同总金额为人民币780000元",
    "前份采购连同该合同总金额为人民币780000元",
    "前份采购本合同总金额为人民币780000元",
    "交付地点：买方仓库（汤加潘加八至九）",
    "交付地点：买方仓库（阿尔巴尼亚列克七以上）",
    "交付地点：买方仓库（春节前交货）",
    "交付地点：买方仓库（春节前送到）",
    "交付地点：买方仓库（明晚到货）",
    "交付地点：买方仓库（明晚）",
    "交付地点：买方仓库（汤加潘加八点九）",
    "交付地点：东门仓库（汤加潘加八）",
    "交付地点：东门仓库（八汤加潘加）",
    "交付地点：东门仓库（尼日利亚奈拉九）",
    "交付地点：东门仓库（柒兹罗提）",
    "交付地点：东门仓库（八TOP）",
    "交付地点：东门仓库（ngn九）",
    "交付地点：东门仓库（汤加 潘加八）",
    "送达时限为半天",
    "交付周期约两小时",
    "前份安装工程并入本合同总金额为人民币780000元",
    "前份安装工程计入本合同总金额为人民币780000元",
    "交付地点：买方仓库（八至九汤加潘加）",
    "交付地点：买方仓库（阿尔巴尼亚列克七以上方可结算）",
    "交付地点：买方仓库（节日前交货）",
    "交付地点：买方仓库（交货不得晚于春节）",
    "交付地点：买方仓库（明晚截止）",
    "明晚",
    "前份安装工程划入本合同总金额为人民币780000元",
    "前份安装工程折抵到本合同总金额为人民币780000元",
    "交付地点：买方仓库（七以上ALL方可结算）",
    "交付地点：买方仓库（七以上阿尔巴尼亚列克方可结算）",
    "交付地点：买方仓库（交货截止为明晚）",
    "明晚为止",
    "交付地点：买方仓库（节前交货）",
    "交付地点：买方仓库（交付用时半天）",
    "前份安装工程抵扣本合同总金额为人民币780000元",
    "前份合同款迁改到本合同总金额为人民币780000元",
    "交付地点：买方仓库（七及以上ALL方可结算）",
    "交付地点：买方仓库（ALL不低于七方可结算）",
    "交付地点：买方仓库（付款需达到七以上ALL）",
    "交付地点：买方仓库（交货定在明晚）",
    "最晚明晚",
    "交付地点：买方仓库（送达安排在明晚）",
    "前份安装工程抵扣新合同总金额为人民币780000元",
    "前份安装工程转作我方合同总金额为人民币780000元",
    "交付地点：买方仓库（七或更高ALL方可结算）",
    "交付地点：买方仓库（ALL最低为七方可结算）",
    "交付地点：买方仓库（不低于七个ALL方可结算）",
    "交付地点：买方仓库（交货暂定在明晚）",
    "交付地点：买方仓库（交货预定明晚）",
    "交付地点：买方仓库（交货须于明晚）",
    "前份安装工程冲减设备更新合同总金额为人民币780000元",
    "前份安装工程扣除设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（ALL ≥ 七方可结算）",
    "交付地点：买方仓库（ALL <= 七方可结算）",
    "交付地点：买方仓库（交货预定在当晚）",
    "交付地点：买方仓库（收货预定在当日晚上）",
    "交付地点：买方仓库（验收窗口仅限明晚）",
    "交付地点：买方仓库（收货窗口为明晚）",
    "交付地点：买方仓库（验收窗口为当晚）",
    "交付地点：买方仓库（ALL）≥七方可结算",
    "交付地点：买方仓库（七≤（ALL））",
    "前份安装工程款抵销设备更新合同总金额为人民币780000元",
    "前份安装工程款充抵设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（验收窗口仅限在当晚）",
    "交付地点：买方仓库（收货窗口限期为明晚）",
    "交付地点：买方仓库（ALL实付七）",
    "交付地点：买方仓库（ALL（达到）七）",
    "交付地点：买方仓库（ALL已付七）",
    "前份设备尾款抵偿设备更新合同总金额为人民币780000元",
    "前份设备余款清偿设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（验收窗口限定在当晚）",
    "交付地点：买方仓库（收货窗口的限期为明晚）",
    "交付地点：买方仓库（ALL实收七）",
    "交付地点：买方仓库（ALL到账七）",
    "交付地点：买方仓库（ALL入账七）",
    "前份设备欠款用于结清设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（验收窗口限定 在当晚）",
    "交付地点：买方仓库（验 收 窗 口 的 限 定 在 当 晚）",
    "交付地点：买方仓库（实收七ALL 口径并已入账）",
    "交付地点：买方仓库（实 收 七 ALL 口 径 并 已 入 账）",
    "交付地点：买方仓库（实收七A LL口径并已入账）",
    "交付地点：买方仓库（实 收 七 A  L L 口 径 并 已 入 账）",
    "交付地点：买方仓库（A L L ≥ 七）",
    "交付地点：买方仓库（七 C N Y）",
    "交付地点：买方仓库（实收七 A\u200bLL 并已入账）",
    "交付地点：买方仓库（实 收 七 A\u2060 L L 口 径 并 已 入 账）",
    "交付地点：买方仓库（实收七 A\u200eLL 已入账）",
])
def test_ac02_scan_reserves_mixed_fee_and_critical_text_for_review(critical: str) -> None:
    ordinary = "运输保费为人民币500元"
    box = (0.1, 0.1, 0.9, 0.2)
    original = f"{critical}；{ordinary}"
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [{"page_no": 1, "bbox": box, "text": original, "confidence": 0.999}],
    })
    [material] = recognized_material(1, "合成合同", [page])
    assert material.text == ordinary
    assert material.sources[0].bbox == box
    assert page.lines[0].text == original


@pytest.mark.parametrize("unexpected", [
    "上一份合同总金额780000元而新合同为820000元",
    "合同价款为三百美元",
    "货款为三百加元",
    "应付伍佰英镑",
    "本批货物应于明年初交付",
    "本合同成交价为三百万越南盾",
    "设备价款为三百瑞士法郎",
    "设备售价为三百沙特里亚尔",
    "设备作价三百肯尼亚先令",
    "设备作价三百沙特里 亚尔",
    "本合同费用为二百博茨瓦纳普拉",
    "設備作價兩萬歐羅",
    "设备每台三百博茨瓦纳普拉",
    "前份采购连同当轮项目合同总金额为人民币780000元",
    "前份採購與本輪項目合同总金额为人民币780000元",
    "前份採購與本輪專案合同总金额为人民币780000元",
    "前份采购连同当轮的项目合同总金额为人民币780000元",
    "前份采购连同本部项目合同总金额为人民币780000元",
    "前份采购与目前项目合同总金额为人民币780000元",
    "前份采购与目前正在实施的项目合同总金额为人民币780000元",
    "前份采购与当前轮次的配套项目合同总金额为人民币780000元",
    "前份采购与当前配套项目合同总金额为人民币780000元",
    "前份采购与现阶段实施的工程合同总金额为人民币780000元",
    "前份采购与其它范围的项目合同总金额为人民币780000元",
    "前份采购连同不同范围的项目合同总金额为人民币780000元",
    "前份采购连同独立标段合同总金额为人民币780000元",
    "前份采购与不同区域的项目合同总金额为人民币780000元",
    "前份采购与本期的配套项目合同总金额为人民币780000元",
    "前份采购与本輪配套專案合同总金额为人民币780000元",
    "前份采购与本轮项目合同总金额为人民币780000元",
    "每臺新臺幣兩萬",
    "每臺美元兩萬",
    "每臺usd兩萬",
    "每臺美元約兩萬",
    "新西蘭元兩萬",
    "加拿大元兩萬",
    "哈萨克斯坦坚戈两万",
    "汤加潘加两万",
    "哈萨克斯坦坚戈约九",
    "汤加潘加约九",
    "汤加潘加约八左右",
    "阿尔巴尼亚列克约七整",
    "两昼夜即可到货",
    "半天即可抵达",
    "半天到货",
    "三天即可交货",
    "半天交货",
    "半周交货",
    "兩週後交貨",
    "兩週半後交貨",
    "半个工作日内交货",
    "設備總金額為兩萬",
    "設備每臺應付三百亞美尼亞德拉姆",
    "下週五交貨",
    "另一笔采购与本项目合同总金额为人民币780000元",
    "ABC",
    "交付地点：本地仓库（月底前交货）",
    "交付地点：本地仓库（半夜前抵达）",
    "交付地点：本地仓库（汤加潘加约九以内）",
    "交付地点：本地仓库（巴拿马巴波亚约三到五）",
    "前份采购连同剩余标段合同总金额为人民币780000元",
    "前份采购连同未说明范围的项目合同总金额为人民币780000元",
    "前份采购以及并入工程二次采购项目合同总金额为人民币780000元",
    "前份采购加上独立标段加上不同区域工程合同总金额为人民币780000元",
    "交付地点：买方仓库（汤加潘加八左右）",
    "交付地点：买方仓库（阿尔巴尼亚列克七整）",
    "承诺交期为半天",
    "前份采购加上异地安装工程合同总金额为人民币780000元",
    "前份采购另加剩余标段合同总金额为人民币780000元",
    "前份采购与本合同总金额为人民币780000元",
    "前份采购与本部合同总金额为人民币780000元",
    "前份采购连同该合同总金额为人民币780000元",
    "前份采购本合同总金额为人民币780000元",
    "交付地点：买方仓库（汤加潘加八至九）",
    "交付地点：买方仓库（阿尔巴尼亚列克七以上）",
    "交付地点：买方仓库（春节前交货）",
    "交付地点：买方仓库（春节前送到）",
    "交付地点：买方仓库（明晚到货）",
    "交付地点：买方仓库（明晚）",
    "交付地点：买方仓库（汤加潘加八点九）",
    "交付地点：东门仓库（汤加潘加八）",
    "交付地点：东门仓库（八汤加潘加）",
    "交付地点：东门仓库（尼日利亚奈拉九）",
    "交付地点：东门仓库（柒兹罗提）",
    "交付地点：东门仓库（八TOP）",
    "交付地点：东门仓库（ngn九）",
    "交付地点：东门仓库（汤加 潘加八）",
    "送达时限为半天",
    "交付周期约两小时",
    "前份安装工程并入本合同总金额为人民币780000元",
    "前份安装工程计入本合同总金额为人民币780000元",
    "交付地点：买方仓库（八至九汤加潘加）",
    "交付地点：买方仓库（阿尔巴尼亚列克七以上方可结算）",
    "交付地点：买方仓库（节日前交货）",
    "交付地点：买方仓库（交货不得晚于春节）",
    "交付地点：买方仓库（明晚截止）",
    "明晚",
    "前份安装工程划入本合同总金额为人民币780000元",
    "前份安装工程折抵到本合同总金额为人民币780000元",
    "交付地点：买方仓库（七以上ALL方可结算）",
    "交付地点：买方仓库（七以上阿尔巴尼亚列克方可结算）",
    "交付地点：买方仓库（交货截止为明晚）",
    "明晚为止",
    "交付地点：买方仓库（节前交货）",
    "交付地点：买方仓库（交付用时半天）",
    "前份安装工程抵扣本合同总金额为人民币780000元",
    "前份合同款迁改到本合同总金额为人民币780000元",
    "交付地点：买方仓库（七及以上ALL方可结算）",
    "交付地点：买方仓库（ALL不低于七方可结算）",
    "交付地点：买方仓库（付款需达到七以上ALL）",
    "交付地点：买方仓库（交货定在明晚）",
    "最晚明晚",
    "交付地点：买方仓库（送达安排在明晚）",
    "前份安装工程抵扣新合同总金额为人民币780000元",
    "前份安装工程转作我方合同总金额为人民币780000元",
    "交付地点：买方仓库（七或更高ALL方可结算）",
    "交付地点：买方仓库（ALL最低为七方可结算）",
    "交付地点：买方仓库（不低于七个ALL方可结算）",
    "交付地点：买方仓库（交货暂定在明晚）",
    "交付地点：买方仓库（交货预定明晚）",
    "交付地点：买方仓库（交货须于明晚）",
    "前份安装工程冲减设备更新合同总金额为人民币780000元",
    "前份安装工程扣除设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（ALL ≥ 七方可结算）",
    "交付地点：买方仓库（ALL <= 七方可结算）",
    "交付地点：买方仓库（交货预定在当晚）",
    "交付地点：买方仓库（收货预定在当日晚上）",
    "交付地点：买方仓库（验收窗口仅限明晚）",
    "交付地点：买方仓库（收货窗口为明晚）",
    "交付地点：买方仓库（验收窗口为当晚）",
    "交付地点：买方仓库（ALL）≥七方可结算",
    "交付地点：买方仓库（七≤（ALL））",
    "前份安装工程款抵销设备更新合同总金额为人民币780000元",
    "前份安装工程款充抵设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（验收窗口仅限在当晚）",
    "交付地点：买方仓库（收货窗口限期为明晚）",
    "交付地点：买方仓库（ALL实付七）",
    "交付地点：买方仓库（ALL（达到）七）",
    "交付地点：买方仓库（ALL已付七）",
    "前份设备尾款抵偿设备更新合同总金额为人民币780000元",
    "前份设备余款清偿设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（验收窗口限定在当晚）",
    "交付地点：买方仓库（收货窗口的限期为明晚）",
    "交付地点：买方仓库（ALL实收七）",
    "交付地点：买方仓库（ALL到账七）",
    "交付地点：买方仓库（ALL入账七）",
    "前份设备欠款用于结清设备更新合同总金额为人民币780000元",
    "交付地点：买方仓库（验收窗口限定 在当晚）",
    "交付地点：买方仓库（验 收 窗 口 的 限 定 在 当 晚）",
    "交付地点：买方仓库（实收七ALL 口径并已入账）",
    "交付地点：买方仓库（实 收 七 ALL 口 径 并 已 入 账）",
    "交付地点：买方仓库（实收七A LL口径并已入账）",
    "交付地点：买方仓库（实 收 七 A  L L 口 径 并 已 入 账）",
    "交付地点：买方仓库（A L L ≥ 七）",
    "交付地点：买方仓库（七 C N Y）",
    "交付地点：买方仓库（实收七 A\u200bLL 并已入账）",
    "交付地点：买方仓库（实 收 七 A\u2060 L L 口 径 并 已 入 账）",
    "交付地点：买方仓库（实收七 A\u200eLL 已入账）",
])
@pytest.mark.slow
def test_ac02_golden_flags_an_unexpected_raw_amount_in_material(
    monkeypatch: pytest.MonkeyPatch, unexpected: str,
) -> None:
    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    pages = [RecognitionPage.model_validate(item) for item in raw]
    # 仅向评分入口注入一条误取材，验证原冻结分母之外的漏项会报错。
    monkeypatch.setattr(
        "evals.ocr.replay.recognized_material",
        lambda *_args: [SimpleNamespace(text=unexpected)],
    )
    result = evaluate(pages)
    assert result["critical_denominator"] == 6
    leaks = result["raw_critical_leaks"]
    assert isinstance(leaks, list)
    assert any(entry[2] == normalize("NFKC", unexpected) for entry in leaks)
    assert not result["pass"]


@pytest.mark.slow
def test_ac02_golden_detects_unexpected_formal_description(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = json.loads((HERE / "native-capture.json").read_text(encoding="utf-8"))
    pages = [RecognitionPage.model_validate(item) for item in raw]
    leaked_value = "买方仓库（汤加潘加八左右）"

    def leaking_extract(scans: list[RecognitionPage]) -> list[Fact]:
        facts = extract(scans)
        if scans[0].page_no == pages[0].page_no:
            facts.append(Fact(
                field="inspection_notes", label="验收说明", status="READY",
                reason="模拟未经过描述校验的正式出口", value=leaked_value,
            ))
        return facts

    # 仅向评分器的正式结果入口注入漏项；原生识别页及通用取材保持原样。
    monkeypatch.setattr("evals.ocr.replay.extract", leaking_extract)
    result = evaluate(pages)
    assert result["critical_denominator"] == 6 and result["noncritical_denominator"] == 8
    assert result["raw_critical_leaks"] == []
    assert result["noncritical_false_releases"] == [("采购合同-单栏", "inspection_notes", None, leaked_value)]
    assert not result["pass"]


@pytest.mark.parametrize("text", [
    "交付地点：六月交付至客户仓库",
    "交付地点：买方仓库（设备售价为三百沙特里亚尔）",
    "交付地点：买方仓库（设备作价三百肯尼亚先令）",
    "交付地点：买方仓库（设备作价三百沙特里 亚尔）",
    "交付地点：买方仓库（設備作價兩萬歐羅）",
    "交付地点：买方仓库（设备每台三百博茨瓦纳普拉）",
    "交付地点：买方仓库（每臺新臺幣兩萬）",
    "交付地点：买方仓库（每臺美元兩萬）",
    "交付地点：买方仓库（每臺美元約兩萬）",
    "交付地点：买方仓库（新西蘭元兩萬）",
    "交付地点：买方仓库（加拿大元兩萬）",
    "交付地点：买方仓库（哈萨克斯坦坚戈两万）",
    "交付地点：买方仓库（汤加潘加两万）",
    "交付地点：买方仓库（哈萨克斯坦坚戈约九）",
    "交付地点：买方仓库（汤加潘加约九）",
    "交付地点：买方仓库（汤加潘加约八左右）",
    "交付地点：买方仓库（阿尔巴尼亚列克约七整）",
    "交付地点：买方仓库（两昼夜即可到货）",
    "交付地点：买方仓库（半天即可抵达）",
    "交付地点：买方仓库（半天到货）",
    "交付地点：买方仓库（三天即可交货）",
    "交付地点：买方仓库（半天交货）",
    "交付地点：买方仓库（半周交货）",
    "交付地点：买方仓库（兩週後交貨）",
    "交付地点：买方仓库（兩週半後交貨）",
    "交付地点：买方仓库（半个工作日内交货）",
    "交付地点：买方仓库（設備總金額為兩萬）",
    "交付地点：买方仓库（設備每臺應付三百亞美尼亞德拉姆）",
    "交付地点：买方仓库（下週五交貨）",
    "交付地点：本地仓库（月底前交货）",
    "交付地点：本地仓库（半夜前抵达）",
    "交付地点：本地仓库（汤加潘加约九以内）",
    "交付地点：本地仓库（巴拿马巴波亚约三到五）",
    "交付地点：买方仓库（汤加潘加八左右）",
    "交付地点：买方仓库（阿尔巴尼亚列克七整）",
    "交付地点：买方仓库，承诺交期为半天",
    "交付地点：买方仓库（汤加潘加八至九）",
    "交付地点：买方仓库（阿尔巴尼亚列克七以上）",
    "交付地点：买方仓库（春节前交货）",
    "交付地点：买方仓库（春节前送到）",
    "交付地点：买方仓库（明晚到货）",
    "交付地点：买方仓库（明晚）",
    "交付地点：买方仓库（汤加潘加八点九）",
    "交付地点：东门仓库（汤加潘加八）",
    "交付地点：东门仓库（八汤加潘加）",
    "交付地点：东门仓库（尼日利亚奈拉九）",
    "交付地点：东门仓库（柒兹罗提）",
    "交付地点：东门仓库（八TOP）",
    "交付地点：东门仓库（ngn九）",
    "交付地点：东门仓库（汤加 潘加八）",
    "交付地点：买方仓库，送达时限为半天",
    "交付地点：买方仓库，交付周期约两小时",
    "交付地点：买方仓库（八至九汤加潘加）",
    "交付地点：买方仓库（阿尔巴尼亚列克七以上方可结算）",
    "交付地点：买方仓库（节日前交货）",
    "交付地点：买方仓库（交货不得晚于春节）",
    "交付地点：买方仓库（明晚截止）",
    "交付地点：买方仓库，明晚",
    "交付地点：买方仓库（七以上ALL方可结算）",
    "交付地点：买方仓库（七以上阿尔巴尼亚列克方可结算）",
    "交付地点：买方仓库（交货截止为明晚）",
    "交付地点：买方仓库，明晚为止",
    "交付地点：买方仓库；明晚",
    "交付地点：买方仓库（节前交货）",
    "交付地点：买方仓库（交付用时半天）",
    "交付地点：买方仓库（七及以上ALL方可结算）",
    "交付地点：买方仓库（ALL不低于七方可结算）",
    "交付地点：买方仓库（付款需达到七以上ALL）",
    "交付地点：买方仓库（交货定在明晚）",
    "交付地点：买方仓库，最晚明晚",
    "交付地点：买方仓库（送达安排在明晚）",
    "交付地点：买方仓库（七或更高ALL方可结算）",
    "交付地点：买方仓库（ALL最低为七方可结算）",
    "交付地点：买方仓库（不低于七个ALL方可结算）",
    "交付地点：买方仓库（交货暂定在明晚）",
    "交付地点：买方仓库（交货预定明晚）",
    "交付地点：买方仓库（交货须于明晚）",
    "交付地点：买方仓库（ALL ≥ 七方可结算）",
    "交付地点：买方仓库（ALL <= 七方可结算）",
    "交付地点：买方仓库（交货预定在当晚）",
    "交付地点：买方仓库（收货预定在当日晚上）",
    "交付地点：买方仓库（验收窗口仅限明晚）",
    "交付地点：买方仓库（收货窗口为明晚）",
    "交付地点：买方仓库（验收窗口为当晚）",
    "交付地点：买方仓库（ALL）≥七方可结算",
    "交付地点：买方仓库（七≤（ALL））",
    "交付地点：买方仓库（验收窗口仅限在当晚）",
    "交付地点：买方仓库（收货窗口限期为明晚）",
    "交付地点：买方仓库（ALL实付七）",
    "交付地点：买方仓库（ALL（达到）七）",
    "交付地点：买方仓库（ALL已付七）",
    "交付地点：买方仓库（验收窗口限定在当晚）",
    "交付地点：买方仓库（收货窗口的限期为明晚）",
    "交付地点：买方仓库（ALL实收七）",
    "交付地点：买方仓库（ALL到账七）",
    "交付地点：买方仓库（ALL入账七）",
    "交付地点：买方仓库（验收窗口限定 在当晚）",
    "交付地点：买方仓库（验 收 窗 口 的 限 定 在 当 晚）",
    "交付地点：买方仓库（实收七ALL 口径并已入账）",
    "交付地点：买方仓库（实 收 七 ALL 口 径 并 已 入 账）",
    "交付地点：买方仓库（实收七A LL口径并已入账）",
    "交付地点：买方仓库（实 收 七 A  L L 口 径 并 已 入 账）",
    "交付地点：买方仓库（A L L ≥ 七）",
    "交付地点：买方仓库（七 C N Y）",
    "交付地点：买方仓库（实收七 A\u200bLL 并已入账）",
    "交付地点：买方仓库（实 收 七 A\u2060 L L 口 径 并 已 入 账）",
    "交付地点：买方仓库（实收七 A\u200eLL 已入账）",
])
def test_ac02_description_cannot_release_unverified_critical_values(text: str) -> None:
    box = (0.1, 0.1, 0.9, 0.2)
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [{"page_no": 1, "bbox": box, "text": text, "confidence": 0.999}],
    })
    [fact] = extract([page])
    assert fact.field == "delivery_location"
    assert fact.status == "PENDING" and fact.value is None
    assert fact.evidence[0].text == text and fact.evidence[0].bbox == box
    separator = next((candidate for candidate in "，；" if candidate in text), None)
    if separator:
        [material] = recognized_material(1, "合成合同", [page])
        assert material.text.rstrip(separator) == text.partition(separator)[0]
    else:
        assert not list(recognized_material(1, "合成合同", [page]))


@pytest.mark.parametrize(("number", "approved"), [
    ("N-A", None), ("TBD", None), ("待补", None), ("未定", None),
    ("待填写", None), ("待确认", None), ("待补录", None), ("尚未分配", None),
    ("待確認", None), ("待補錄", None), ("待确认／", None),
    ("待-批准", None), ("不適用", None), ("等候編號", None), ("待覆核", None), ("暫待生成", None),
    ("尚無編號", None), ("審批中", None), ("核准待定", None),
    ("尚無正式編號", None), ("审批流程中", None), ("等待主管批准", None),
    ("尚无正式号码", None), ("审批流程尚未结束", None),
    ("暂缺正式号码", None), ("审批流程还没结束", None),
    ("正式号码暂缺", None), ("审批流程还没全部完成", None),
    ("号码尚未分配", None),
    ("合同号暂未下发", None),
    ("合同編碼仍待核發", None),
    ("合约号码还没有分配", None),
    ("正式合同号暂缺", None),
    ("合同号尚在申请中", None),
    ("合同号申请中", None),
    ("正式号码仍在复核阶段", None),
    ("尚在申请中", None),
    ("申请中", None),
    ("仍处于核发阶段", None),
    ("申请尚未完成", None),
    ("受理还未办结", None),
    ("校验还在进行中", None),
    ("处理中", None),
    ("正在办理", None),
    ("尚未受理", None),
    ("申请未获批准", None),
    ("申请已提出仍未返回核准结果", None),
    ("待受理", None),
    ("受理尚在排队", None),
    ("申请已被驳回", None),
    ("正在补填", None),
    ("PROCESSING", None),
    ("IN-PROGRESS", None),
    ("受理排队", None),
    ("QUEUED", None),
    ("ON-HOLD", None),
    ("核对候审", None),
    ("已排队", None),
    ("已挂起", None),
    ("已经暂停", None),
    ("已排队中", None),
    ("已挂起状态", None),
    ("已经暂停阶段", None),
    ("已在排队中", None),
    ("已处于挂起状态", None),
    ("已经进入暂停流程", None),
    ("已处于排队等待中", None),
    ("已经进入挂起等待状态", None),
    ("排队等候中", None),
    ("挂起等待", None),
    ("已处于排队等待", None),
    ("已经进入挂起并等待", None),
    ("稍候", None),
    ("挂起等待批复", None),
    ("已挂起等待审批", None),
    ("排队等待上级批准", None),
    ("暂停等候材料审核", None),
    ("已挂起等待审批结果", None),
    ("挂起等待领导批示", None),
    ("排队等候另行通知", None),
    ("挂起等待ERP反馈", None),
    ("已处于排队等待3日再分配", None),
    ("正在挂起等待ERP在3日内反馈", None),
    ("正排队等候ERP在3日内反馈", None),
    ("目前正处于排队等待ERP通知", None),
    ("暂待排队等待ERP", None),
    ("正在ERP中排队等待分配", None),
    ("目前正在ERP中排队等候", None),
    ("ERP已排队等待分配", None),
    ("目前仍在流转平台内挂起等待核准", None),
    ("OA正在挂起", None),
    ("WMS排队待核发", None),
    ("采购平台排队中", None),
    ("MES正在工单平台内处理中", None),
    ("CMMS已转为挂起等待同步", None),
    ("OA挂起等待安排", None),
    ("排队等候平台处理", None),
    ("OA正在处理流程", None),
    ("届时在项目平台内暂停等候复核", None),
    ("WMS排队待下发", None),
    ("采购平台排队待生成", None),
    ("MES正在工单平台处理中", None),
    ("Q-ERP正在Q-ERP处理中", None),
    ("WMS排队处理中", None),
    ("采购平台挂起后等待同步", None),
    ("系統仍在SAP-B1分配中", None),
    ("R2已排隊然後等候派號", None),
    ("审批平台暂停随后进入待编制", None),
    ("配送系统暂缓后开始核发", None),
    ("WMS排队待财务下发", None),
    ("OA正在工单中心排队中", None),
    ("Q-ERP正在SAP-B1派号", None),
    ("Q-ERP正在SAP-B1派号后下发", None),
    ("采购平台排队中由财务复核", None),
    ("对接系统正在由OA-2027.06复核", None),
    ("仓储平台暂挂状态由管理员编制", None),
    ("WMS排队中随后由法务确认", None),
    ("ERP正在OA-B2/3同步生成", None),
    ("采购平台排队中由OA-2027.06复核", None),
    ("对接系统正在由采购平台复核", None),
    ("Q-ERP正在SAP-B1-2027.06/3派号", None),
    ("仓储平台暂挂状态由OA-B1编制", None),
    ("WMS排队中随后由OA-B1确认", None),
    ("工作台排队中经MRP-10/02转人工复核", None),
    ("HX-华兴排队中控复核组-A-07", "HX-华兴排队中控复核组-A-07"),
    ("HX-华兴排队中文组-A-07", "HX-华兴排队中文组-A-07"),
    ("Q-ERP-SAP-B1", "Q-ERP-SAP-B1"),
    ("HX-华兴排队中心-A-07", "HX-华兴排队中心-A-07"),
    ("排队中心HX-07", "排队中心HX-07"),
    ("ERP排队甲", "ERP排队甲"),
    ("HX-挂起-A-07", "HX-挂起-A-07"),
    ("正达甲", "正达甲"),
    ("华兴排队甲", "华兴排队甲"),
    ("未央甲", "未央甲"),
    ("ABC", "ABC"), ("华兴甲", "华兴甲"), ("ＡＢＣ_Ｃ", "ABC_C"),
])
def test_ac02_review_rejects_placeholder_contract_numbers(
    number: str, approved: str | None,
) -> None:
    source = SourceLine(
        page_no=1, bbox=(0.1, 0.1, 0.9, 0.2), text=f"合同号码：{number}。", confidence=0.999,
    )
    [candidate] = extract([RecognitionPage(page_no=1, source="LOCAL_CPU", lines=[source])])
    assert candidate.status == "PENDING"
    correction = ReviewDecision.model_validate({
        "item_id": 1, "action": "CORRECT", "value": number,
        "source": {"page_no": 1, "bbox": source.bbox, "text": source.text},
    })
    if approved is None:
        with pytest.raises(ValueError, match="请填写可核对的合同编号"):
            decision_value(candidate, correction)
    else:
        result = decision_value(candidate, correction)
        assert result.status == "CONFIRMED" and result.value == approved
        assert result.evidence[0].text == source.text
        assert result.evidence[0].bbox == source.bbox


@pytest.mark.parametrize("placeholder", [
    "正式合同号暂缺", "合同号尚在申请中", "尚在申请中", "申请中", "申请尚未完成",
    "正在办理", "尚未受理", "申请未获批准", "受理尚在排队", "申请已被驳回", "受理排队", "QUEUED",
    "已排队", "已挂起", "已排队中", "已挂起状态", "已在排队中", "已处于挂起状态",
    "已处于排队等待中", "已经进入挂起等待状态", "挂起等待", "已处于排队等待",
    "挂起等待批复", "已挂起等待审批", "已挂起等待审批结果", "挂起等待领导批示",
    "正在挂起等待ERP在3日内反馈", "正排队等候ERP在3日内反馈",
    "正在ERP中排队等待分配",
    "目前正在ERP中排队等候",
    "ERP已排队等待分配",
    "目前仍在流转平台内挂起等待核准",
    "OA正在挂起",
    "WMS排队待核发",
    "采购平台排队中",
    "MES正在工单平台内处理中",
    "WMS排队待下发",
    "采购平台排队待生成",
    "MES正在工单平台处理中",
    "Q-ERP正在Q-ERP处理中",
    "WMS排队处理中",
    "采购平台挂起后等待同步",
    "系統仍在SAP-B1分配中",
    "R2已排隊然後等候派號",
    "Q-ERP正在SAP-B1派号",
    "Q-ERP正在SAP-B1派号后下发",
    "采购平台排队中由财务复核",
    "对接系统正在由OA-2027.06复核",
    "仓储平台暂挂状态由管理员编制",
    "采购平台排队中由OA-2027.06复核",
    "对接系统正在由采购平台复核",
    "Q-ERP正在SAP-B1-2027.06/3派号",
    "仓储平台暂挂状态由OA-B1编制",
])
def test_ac02_review_rejects_unassigned_number_in_an_adjoining_box(placeholder: str) -> None:
    value = SourceLine(
        page_no=1, bbox=(0.4, 0.1, 0.8, 0.15), text=f"{placeholder}。", confidence=0.999,
    )
    label = SourceLine(
        page_no=1, bbox=(0.1, 0.1, 0.4, 0.15), text="合同号码：", confidence=0.999,
    )
    [candidate] = extract([RecognitionPage(page_no=1, source="LOCAL_CPU", lines=[label, value])])
    assert candidate.status == "PENDING" and candidate.evidence == [label, value]
    correction = ReviewDecision.model_validate({
        "item_id": 1, "action": "CORRECT", "value": placeholder,
        "source": {"page_no": 1, "bbox": value.bbox, "text": value.text},
    })
    with pytest.raises(ValueError, match="请填写可核对的合同编号"):
        decision_value(candidate, correction)


@pytest.mark.parametrize(("label", "field", "description"), [
    ("产品描述", "product_description", "仓储单元一体化设计"),
    ("产品描述", "product_description", "一體化倉儲單元"),
    ("包装要求", "packaging", "万万不可倒置"),
    ("包装要求", "packaging", "萬萬不可倒置"),
    ("交付地点", "delivery_location", "靠近东门"),
    ("交付地点", "delivery_location", "到货后走东门"),
    ("交付地点", "delivery_location", "买方仓库（每天上午半天开放）"),
    ("交付地点", "delivery_location", "买方仓库（清明期间照常开放）"),
    ("交付地点", "delivery_location", "东门仓库（分库一）"),
    ("交付地点", "delivery_location", "位于欧元大道东侧"),
    ("交付地点", "delivery_location", "位于欧元大道一号库"),
    ("交付地点", "delivery_location", "买方仓库（明晚延长开放）"),
    ("交付地点", "delivery_location", "买方仓库（收货区明晚正常开放）"),
    ("交付地点", "delivery_location", "买方仓库（验收窗口明晚继续开放）"),
    ("交付地点", "delivery_location", "买方仓库（验收柜台明晚继续开放）"),
    ("交付地点", "delivery_location", "CAD/CAM车间一号库"),
    ("交付地点", "delivery_location", "CAD制图工作间一号库"),
    ("交付地点", "delivery_location", "CAD制图工作间（靠近结算柜台一号库）"),
    ("交付地点", "delivery_location", "CAD一号库"),
    ("交付地点", "delivery_location", "CAD一单元库"),
    ("交付地点", "delivery_location", "C A D 一单元库"),
    ("交付地点", "delivery_location", "C A D 三排货架旁"),
    ("交付地点", "delivery_location", "CAD 两列货位之间"),
    ("交付地点", "delivery_location", "CAD车间（另从结算服务柜台进入二分库）"),
    ("交付地点", "delivery_location", "位于计算中心二分库"),
    ("交付地点", "delivery_location", "买方仓库（验 收 柜 台 明 晚 继续开放）"),
    ("交付地点", "delivery_location", "买方仓库（节日照常开放）"),
    ("交付地点", "delivery_location", "买方仓库（节前照常开放）"),
    ("交付地点", "delivery_location", "月底结账资料请送东门接待室"),
])
def test_ac02_description_uses_number_words_in_context(
    label: str, field: str, description: str,
) -> None:
    box = (0.1, 0.1, 0.9, 0.2)
    text = f"{label}：{description}"
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [{"page_no": 1, "bbox": box, "text": text, "confidence": 0.999}],
    })
    [fact] = extract([page])
    assert fact.field == field
    assert fact.status == "READY" and fact.value == normalize("NFKC", description)
    [material] = recognized_material(1, "合成合同", [page])
    assert material.text == text
    assert material.sources[0].bbox == box


def test_ac02_scanned_clauses_use_context_and_keep_the_original_box() -> None:
    raw = (
        "另一份设备采购合同总金额为人民币780000元；本合同总金额为人民币780000元（转入旧合同余额）；"
        "暂按人民币柒拾捌万元计列；人民币780000元支付运输保费；付款日期为2031年4月18日。"
        "本合同含运费共计人民币770000元；本协议款项890000元（含运费）；"
        "上一份合同总金额780000元而新合同为820000元；"
        "运输保费三百元于二〇二七年一月十八日交货时结算。"
    )
    box = (0.1, 0.1, 0.9, 0.2)
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [{"page_no": 1, "bbox": box, "text": raw, "confidence": 0.999}],
    })
    [material] = recognized_material(1, "合成合同.pdf", [page])
    assert material.sources[0].bbox == box
    assert "另一份设备采购合同总金额为人民币780000元" in material.text
    assert all(value not in material.text for value in ("770000", "820000", "890000", "二〇二七"))
    assert "人民币780000元支付运输保费" in material.text
    assert "本合同总金额" not in material.text
    assert "柒拾捌万元" not in material.text
    assert "2031年4月18日" not in material.text
    assert page.lines[0].text == raw


@pytest.mark.slow
@pytest.mark.sqlite_slow
@pytest.mark.case_account_logins("parent")
def test_ac02_live_scans_publish_only_after_last_page(users: LibraryUsers) -> None:
    if os.getenv("MAKB_OCR_GOLDEN_LIVE") != "1":
        pytest.skip("本用例须使用装有冻结离线模型的 Worker 运行环境")
    assert Path(os.environ["OCR_PYTHON"]).is_file() and Path(os.environ["OCR_MODELS_DIR"]).is_dir()
    uploaded = users.client.post(
        f"{SPACES}/{users.space_id}/documents", headers=users.admin,
        files={"file": ("合成合同扫描.tiff", render_corpus())},
        data={"metadata": json.dumps({"scope_type": "COMPANY", "version": "1", "status": "ACTIVE"})},
    )
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["id"]
    path = document_url(document_id, "recognition")
    statuses = set()
    # 对齐生产子进程首进度 240 秒与续页 90 秒的容错窗口。
    deadline = monotonic() + 360
    while True:
        response = users.client.get(path, headers=users.parent.auth)
        assert response.status_code == 200, response.text
        current = response.json()
        progress = (current["current_page"], current["total_pages"])
        statuses.add((current["status"], progress))
        if current["status"] == "READY":
            break
        assert current["status"] in {"QUEUED", "PROCESSING"} and monotonic() < deadline, current
        sleep(0.15)
    # 两份合同放在同一上传中时，重名字段冲突不得发布成正式结果。
    assert ("PROCESSING", (1, 2)) in statuses, statuses
    assert progress == (2, 2)
    assert current["critical_pending"] == 3
    assert current["noncritical_released"] == 0
    assert all(page["source"] == "LOCAL_CPU" and page["lines"] for page in current["pages"])
    assert evaluate([RecognitionPage.model_validate(page) for page in current["pages"]])["pass"]
    evidence = users.client.get(
        document_url(document_id, "formal-evidence"), headers=users.parent.auth,
    )
    assert evidence.status_code == 200 and evidence.json() == []
    print("公开接口状态", sorted(statuses))
