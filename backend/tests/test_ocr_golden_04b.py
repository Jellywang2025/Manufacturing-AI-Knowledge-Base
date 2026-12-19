import json
import os
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import pytest

from app.modules.knowledge.qa_material import formal_source, recognized_material
from app.modules.knowledge.review_models import FormalEvidence
from app.modules.knowledge.review_types import RecognitionPage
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
def test_ac02_scanned_labeled_value_survives_overlap_detection(
    value_box: tuple[float, float, float, float],
) -> None:
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [
            {"page_no": 1, "bbox": (0.1, 0.1, 0.3, 0.15), "text": "采购合同编号：", "confidence": 1},
            {"page_no": 1, "bbox": value_box, "text": "AB-CD", "confidence": 1},
        ],
    })
    assert not list(recognized_material(1, "采购合同", [page]))


def test_ac02_scanned_clauses_use_context_and_keep_the_original_box() -> None:
    raw = (
        "另一份设备采购合同总金额为人民币780000元；本合同总金额为人民币780000元（转入旧合同余额）；"
        "暂按人民币柒拾捌万元计列；人民币780000元支付运输保费；付款日期为2031年4月18日。"
        "总价人民币770000元含运费；上一份合同总金额780000元而新合同总金额820000元。"
    )
    box = (0.1, 0.1, 0.9, 0.2)
    page = RecognitionPage.model_validate({
        "page_no": 1, "source": "LOCAL_CPU",
        "lines": [{"page_no": 1, "bbox": box, "text": raw, "confidence": 0.999}],
    })
    [material] = recognized_material(1, "合成合同.pdf", [page])
    assert material.sources[0].bbox == box
    assert "另一份设备采购合同总金额为人民币780000元" in material.text
    assert "770000" not in material.text and "820000" not in material.text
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
