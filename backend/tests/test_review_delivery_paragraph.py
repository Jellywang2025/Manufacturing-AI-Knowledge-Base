from dataclasses import replace
from typing import Any, Literal

import pytest
from fastapi import FastAPI
from test_document_review_contract import (
    PageRecognition,
    ReviewCase,
    decide,
    formal,
    published_library,  # noqa: F401 - 复用已发布资料库夹具
    recognize,
    review_case,  # noqa: F401 - 复用冻结流程中的角色和上传入口
    review_items,
    user_access,
)
from test_system_contract import assert_status

from app.modules.knowledge.review_extraction import extract
from app.modules.knowledge.review_types import RecognitionPage, SourceLine


def source_lines(*texts: str, page_no: int = 2, top: float = 0.12) -> list[SourceLine]:
    return [
        SourceLine(
            page_no=page_no,
            text=text,
            bbox=(
                0.16 if index == 0 else 0.10,
                top + index * 0.028,
                0.83,
                top + index * 0.028 + 0.018,
            ),
            confidence=0.999,
        )
        for index, text in enumerate(texts)
    ]


class WrappedDeliveryRecognition(PageRecognition):
    def __init__(self, original: bytes, lines: list[SourceLine]) -> None:
        super().__init__(original)
        self.lines = lines

    def recognize_page(self, original: bytes, page_no: int, *, engine: str) -> list[dict[str, Any]]:
        assert original == self.original
        assert engine == "LOCAL_CPU"
        self.calls.append((page_no, engine))
        return [line.model_dump(mode="json") for line in self.lines if line.page_no == page_no]


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac05_wrapped_delivery_publishes_only_the_scoped_obligation(
    request: pytest.FixtureRequest,
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    recognize(initial)
    lines = source_lines(
        "4、供应商须在2038年5月19日之前完成本合同约定实洋42万元（大",
        "写：肆拾贰万元整）专用充电机的全部交付，并确保甲方指定清单专用充电机到货率不低于86%。",
        "将专用充电机按甲方要求在东区3号卸货月台移交，满足现场投用要求并具备使",
        "用条件。否则甲方有权解除合同。",
        "5、机动采购的维修工具在实际采购完成后交货。",
    )
    negatives = source_lines(
        "乙方实际于2038年5月3日到货。",
        "付款以前须完成验收。",
        "签署日期：2037年12月20日",
        page_no=3,
    )
    provider = WrappedDeliveryRecognition(initial.recognition.original, lines + negatives)
    app = initial.client.app
    assert isinstance(app, FastAPI)
    app.state.ocr_provider = provider
    case = replace(initial, recognition=provider)

    pages = recognize(case, force=True)

    assert pages[2]["lines"][3]["text"] == lines[3].text
    assert set(formal(case)) == {"completion_deadline"}
    deadline = formal(case)["completion_deadline"]
    assert deadline["value"] == "2038-05-19"
    assert [line["text"] for line in deadline["evidence"]] == [
        *(line.text for line in lines[:3]),
        "用条件。",
    ]
    assert [line["bbox"] for line in deadline["evidence"]] == [
        list(line.bbox) for line in lines[:4]
    ]
    assert {line["page_no"] for line in deadline["evidence"]} == {2}
    reference = case.get(f"formal-evidence/{deadline['id']}")
    assert isinstance(reference, dict)
    assert reference["evidence"] == deadline["evidence"]
    response = case.client.get(case.url("preview?page=2"), headers=case.reviewer.auth)
    assert response.status_code == 200
    assert response.headers["X-Page-Count"] == "3"
    assert review_items(case)["actual_arrival_date"]["status"] == "PENDING"


DEADLINE = "卖方应于2041年12月7日前完成价值18.5万元过滤装置的全部供货，"
RATE = "并保证买方指定清单过滤装置到货率≥92.5%。"
LOCATION = "将上述货物在收货方指定卸货月台清点完毕之后交付，"
REQUIREMENT = "符合现场使用要求，并具备使用条件。"


def wrapped_review_case(
    initial: ReviewCase, lines: list[SourceLine]
) -> tuple[ReviewCase, WrappedDeliveryRecognition]:
    recognize(initial)
    provider = WrappedDeliveryRecognition(initial.recognition.original, lines)
    app = initial.client.app
    assert isinstance(app, FastAPI)
    app.state.ocr_provider = provider
    case = replace(initial, recognition=provider)
    recognize(case, force=True)
    return case, provider


def test_ac07_confirming_the_wrapped_deadline_keeps_all_original_boxes(
    request: pytest.FixtureRequest,
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    case, provider = wrapped_review_case(
        initial, source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    )
    item = review_items(case)["completion_deadline"]
    original = formal(case)["completion_deadline"]
    calls = list(provider.calls)
    assert original["value"] == "2041-12-07"
    assert len(original["evidence"]) == 4

    assert_status(
        decide(case, [{"item_id": item["id"], "revision": item["revision"], "action": "CONFIRM"}]),
        204,
    )
    assert review_items(case)["completion_deadline"]["status"] == "CONFIRMED"
    assert formal(case)["completion_deadline"] == original
    assert provider.calls == calls


@pytest.mark.parametrize("split_date", [False, True], ids=["four-boxes", "date-on-two-lines"])
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac07_correcting_the_wrapped_deadline_keeps_the_full_obligation_and_old_reference(
    request: pytest.FixtureRequest, split_date: bool
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    if split_date:
        before_date = "卖方应于2041年12月"
        lines = source_lines(
            before_date, DEADLINE.removeprefix(before_date), RATE, LOCATION, REQUIREMENT
        )
        date_index = 1
        date_box = [0.10, 0.146, 0.17, 0.168]
    else:
        lines = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
        date_index = 0
        date_box = [0.24, 0.118, 0.43, 0.14]
    misread = lines.copy()
    misread[date_index] = lines[date_index].model_copy(
        update={"text": lines[date_index].text.replace("7日前", "9日前")}
    )
    case, provider = wrapped_review_case(initial, misread)
    item = review_items(case)["completion_deadline"]
    old = formal(case)["completion_deadline"]
    assert old["value"] == "2041-12-09"
    assert_status(case.client.get(case.url("preview?page=2"), headers=case.reviewer.auth), 200)

    provider.lines = lines
    provider.calls.clear()
    source = {"page_no": 2, "bbox": date_box, "text": "2041年12月7日"}
    assert_status(
        decide(
            case,
            [
                {
                    "item_id": item["id"],
                    "revision": item["revision"],
                    "action": "CORRECT",
                    "value": "2041-12-07",
                    "source": source,
                }
            ],
        ),
        204,
    )
    assert provider.calls == [(2, "LOCAL_CPU")]
    current = formal(case)["completion_deadline"]
    assert (current["value"], current["id"] != old["id"]) == ("2041-12-07", True)
    assert [line["text"] for line in current["evidence"] if not line["manual"]] == [
        line.text for line in lines
    ]
    manual = [line for line in current["evidence"] if line["manual"]]
    assert [(line["text"], line["bbox"]) for line in manual] == [(source["text"], date_box)]
    assert any("9日前" in line["text"] and not line["manual"] for line in current["context"])

    reference_path = f"formal-evidence/{old['id']}"
    reference = case.get(reference_path, case.reader)
    assert isinstance(reference, dict)
    assert reference["value"] == old["value"]
    assert reference["evidence"] == old["evidence"]
    assert reference["corrected"] is True and reference["eligible_for_formal"] is False
    assert reference["replacement"]["id"] == current["id"]
    replacement = case.get(f"formal-evidence/{current['id']}", case.reader)
    assert isinstance(replacement, dict)
    assert replacement["evidence"] == current["evidence"]
    approved_item = review_items(case)["completion_deadline"]
    logs = case.get("calibration-logs")
    revert = {
        "item_id": approved_item["id"],
        "revision": approved_item["revision"],
        "action": "CORRECT",
        "value": "2041-12-09",
    }
    for change in (revert, {**revert, "source": {**source, "text": "2041年12月9日"}}):
        assert_status(decide(case, [change]), 422)
        assert formal(case)["completion_deadline"] == current
        assert case.get("calibration-logs") == logs
    revoke = case.client.put(
        case.url("acl"),
        headers=case.admin,
        json={
            "scope_type": "USER",
            "user_grants": [
                user_access(case.uploader),
                user_access(case.reviewer),
                user_access(case.reader, "DISCOVER"),
            ],
            "department_grants": [],
        },
    )
    assert_status(revoke, 200, 204)
    assert_status(case.client.get(case.url(reference_path), headers=case.reader.auth), 404)


def test_ac07_wrapped_deadline_rejects_unrelated_boxes_and_preserves_the_batch(
    request: pytest.FixtureRequest,
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    wrong_boxes = source_lines(
        "合同总金额：18.5万元。",
        "叉车实际于2041年12月8日到货。",
        "交货日期：2041年12月10日。",
        "预付款比例：20%",
        top=0.52,
    )
    other_page = source_lines("交货日期：2041年12月11日。", page_no=3)[0]
    clause = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    case, _ = wrapped_review_case(initial, [*clause, *wrong_boxes, other_page])
    before = formal(case)
    items = review_items(case)
    logs = case.get("calibration-logs")
    for wrong in (wrong_boxes[0], clause[-1], *wrong_boxes[1:3], other_page):
        assert_status(
            decide(
                case,
                [
                    {"item_id": items["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
                    {
                        "item_id": items["completion_deadline"]["id"],
                        "revision": items["completion_deadline"]["revision"],
                        "action": "CORRECT",
                        "value": "2041-12-07",
                        "source": {
                            "page_no": wrong.page_no,
                            "bbox": wrong.bbox,
                            "text": "2041年12月7日",
                        },
                    },
                ],
            ),
            422,
        )
        assert formal(case) == before
        assert review_items(case) == items
        assert case.get("calibration-logs") == logs


@pytest.mark.parametrize(
    "phase, marker",
    [
        ("confirm", "作废"),
        ("correction", "待确认"),
        pytest.param("reread", "作废", marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
    ],
)
@pytest.mark.parametrize("right_neighbor", [False, True])
def test_ac07_wrapped_deadline_respects_the_original_date_status(
    request: pytest.FixtureRequest, phase: str, marker: str, right_neighbor: bool
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    status = SourceLine(
        page_no=2,
        text=f"交付截止日期：{marker}",
        bbox=(0.84, 0.118, 0.98, 0.136) if right_neighbor else (0.432, 0.118, 0.62, 0.136),
        confidence=0.999,
    )
    clause = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    amount = source_lines("预付款比例：20%", top=0.6)
    if phase == "reread":
        misread = clause[0].model_copy(update={"text": DEADLINE.replace("7日前", "9日前")})
        initial_lines = [misread, *clause[1:], *amount]
    else:
        initial_lines = [*clause, status, *amount]
    case, provider = wrapped_review_case(initial, initial_lines)
    before = formal(case)
    items = review_items(case)
    item = items["completion_deadline"]
    logs = case.get("calibration-logs")
    assert item["status"] == "READY"
    correction = {"item_id": item["id"], "revision": item["revision"], "action": "CONFIRM"}
    if phase != "confirm":
        correction.update(
            action="CORRECT",
            value="2041-12-07",
            source={"page_no": 2, "bbox": [0.24, 0.118, 0.43, 0.14], "text": "2041年12月7日"},
        )
    provider.lines = [*clause, status, *amount]
    provider.calls.clear()

    response = decide(
        case,
        [
            {"item_id": items["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
            correction,
        ],
    )

    assert_status(response, 422)
    assert "待核实或已作废" in response.json()["detail"]
    assert provider.calls == ([(2, "LOCAL_CPU")] if phase == "reread" else [])
    assert formal(case) == before
    assert review_items(case) == items
    assert case.get("calibration-logs") == logs
    if phase == "confirm":
        assert_status(
            decide(
                case,
                [{"item_id": item["id"], "revision": item["revision"], "action": "KEEP_PENDING"}],
            ),
            204,
        )
        assert review_items(case)["completion_deadline"]["status"] == "PENDING"
        assert "completion_deadline" not in formal(case)


def test_ac07_conflicting_deadlines_can_be_resolved_at_an_independent_original_line(
    request: pytest.FixtureRequest,
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    clause = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    independent = source_lines("2041年12月10日前供货完毕。", top=0.54)[0]
    case, provider = wrapped_review_case(initial, [*clause, independent])
    item = review_items(case)["completion_deadline"]
    assert item["status"] == "PENDING"
    assert "completion_deadline" not in formal(case)
    provider.calls.clear()

    assert_status(
        decide(
            case,
            [
                {
                    "item_id": item["id"],
                    "revision": item["revision"],
                    "action": "CORRECT",
                    "value": "2041-12-10",
                    "source": {
                        "page_no": independent.page_no,
                        "bbox": independent.bbox,
                        "text": independent.text,
                    },
                }
            ],
        ),
        204,
    )
    actual = formal(case)["completion_deadline"]
    assert actual["value"] == "2041-12-10"
    assert [line["text"] for line in actual["evidence"]] == [independent.text]
    assert any(
        line["text"] == independent.text and not line["manual"] for line in actual["context"]
    )
    assert provider.calls == []


@pytest.mark.parametrize(
    "original_goods,other_goods",
    [("过滤装置", "抽气装置"), ("AB 12过滤装置", "A B12过滤装置")],
    ids=["different-goods", "different-model-segments"],
)
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac07_wrapped_deadline_reread_cannot_replace_the_goods_in_the_same_box(
    request: pytest.FixtureRequest, original_goods: str, other_goods: str
) -> None:
    initial: ReviewCase = request.getfixturevalue("review_case")
    amount = source_lines("预付款比例：20%", top=0.6)
    case, provider = wrapped_review_case(
        initial,
        [
            *source_lines(
                DEADLINE.replace("7日前", "9日前").replace("过滤装置", original_goods),
                RATE.replace("过滤装置", original_goods),
                LOCATION,
                REQUIREMENT,
            ),
            *amount,
        ],
    )
    items = review_items(case)
    item = items["completion_deadline"]
    before = formal(case)
    logs = case.get("calibration-logs")
    provider.lines = [
        *source_lines(
            DEADLINE.replace("过滤装置", other_goods),
            RATE.replace("过滤装置", other_goods),
            LOCATION,
            REQUIREMENT,
        ),
        *amount,
    ]
    provider.calls.clear()
    assert_status(
        decide(
            case,
            [
                {"item_id": items["advance_rate"]["id"], "action": "CORRECT", "value": "0.30"},
                {
                    "item_id": item["id"],
                    "revision": item["revision"],
                    "action": "CORRECT",
                    "value": "2041-12-07",
                    "source": {
                        "page_no": 2,
                        "bbox": [0.24, 0.118, 0.43, 0.14],
                        "text": "2041年12月7日",
                    },
                },
            ],
        ),
        422,
    )
    assert provider.calls == [(2, "LOCAL_CPU")]
    assert formal(case) == before
    assert case.get("calibration-logs") == logs


@pytest.mark.parametrize("engine", ["ELECTRONIC", "LOCAL_CPU"])
def test_ac05_wrap_in_date_with_clear_same_goods_and_use_requirements(
    engine: Literal["ELECTRONIC", "LOCAL_CPU"],
) -> None:
    lines = source_lines(
        "卖方应于2041年12月",
        DEADLINE.removeprefix("卖方应于2041年12月") + RATE,
        LOCATION + REQUIREMENT,
    )
    [deadline] = extract([RecognitionPage(page_no=2, source=engine, lines=lines)])
    assert (deadline.field, deadline.status, deadline.value) == (
        "completion_deadline",
        "READY",
        "2041-12-07",
    )
    assert deadline.evidence == lines


def test_ac05_decimal_arrival_rate_can_begin_the_next_line() -> None:
    lines = source_lines(DEADLINE, RATE.removesuffix("92.5%。"), "92.5%。", LOCATION, REQUIREMENT)
    [deadline] = extract([RecognitionPage(page_no=2, source="LOCAL_CPU", lines=lines)])
    assert (deadline.status, deadline.value, deadline.evidence) == ("READY", "2041-12-07", lines)


@pytest.mark.parametrize(
    ("amount_clause", "rate_clause", "location_clause", "requirement"),
    [
        (
            DEADLINE.replace("价值18.5万元", "实洋18万元（大写：捌拾壹万元整）"),
            RATE,
            LOCATION,
            REQUIREMENT,
        ),
        (
            DEADLINE.replace("价值18.5万元", "实洋0万元（大写：万元整）"),
            RATE,
            LOCATION,
            REQUIREMENT,
        ),
        (DEADLINE, RATE.replace("过滤装置", "消毒设备"), LOCATION, REQUIREMENT),
        (
            DEADLINE.replace("过滤装置", "过滤装置或消毒设备"),
            RATE.replace("过滤装置", "过滤装置或消毒设备"),
            LOCATION,
            REQUIREMENT,
        ),
        (DEADLINE, RATE.replace("≥92.5%", "≥102%"), LOCATION, REQUIREMENT),
        (DEADLINE, RATE, LOCATION.replace("上述货物", "消毒设备"), REQUIREMENT),
        (DEADLINE, RATE, LOCATION.replace("交付，", "移交并将叉车送至二号库房，"), REQUIREMENT),
        (DEADLINE, RATE, LOCATION.replace("交付，", "交付，并将叉车送至二号库房，"), REQUIREMENT),
        (DEADLINE, RATE, LOCATION, REQUIREMENT + "还须将该装置送达中转库。"),
        (DEADLINE, RATE, LOCATION, REQUIREMENT + "否则交货期限由双方另行约定。"),
        (DEADLINE, RATE, LOCATION, REQUIREMENT + "否则上列交货义务不生效。"),
        (DEADLINE, RATE, LOCATION, "待通过验收才具备使用条件。"),
        (DEADLINE.replace("完成价值", "完成机动采购价值"), RATE, LOCATION, REQUIREMENT),
        (
            DEADLINE.replace("过滤装置", "第二批过滤装置"),
            RATE.replace("过滤装置", "第二批过滤装置"),
            LOCATION,
            REQUIREMENT,
        ),
    ],
)
def test_ac05_mixed_actions_subjects_or_terms_stay_out_of_formal_evidence(
    amount_clause: str, rate_clause: str, location_clause: str, requirement: str
) -> None:
    lines = source_lines(amount_clause, rate_clause, location_clause, requirement)
    facts = extract([RecognitionPage(page_no=2, source="LOCAL_CPU", lines=lines)])
    assert any(item.field == "completion_deadline" for item in facts)
    assert all(item.status == "PENDING" and item.value is None for item in facts)


@pytest.mark.parametrize(
    "opening",
    [DEADLINE.replace("应于", "实际于"), DEADLINE.replace("卖方", "若买方付款，卖方")],
)
def test_ac05_a_date_in_an_actual_or_conditional_statement_is_not_a_commitment(
    opening: str,
) -> None:
    lines = source_lines(opening, RATE, LOCATION, REQUIREMENT)
    assert extract([RecognitionPage(page_no=2, source="LOCAL_CPU", lines=lines)]) == []


@pytest.mark.parametrize(
    "quality", [{"confidence": 0.97999}, {"crossed_out": True}, {"red_ratio": 0.006}]
)
def test_ac05_any_compromised_line_keeps_the_complete_clause_pending(
    quality: dict[str, Any],
) -> None:
    lines = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    lines[2] = lines[2].model_copy(update=quality)
    [deadline] = extract([RecognitionPage(page_no=2, source="LOCAL_CPU", lines=lines)])
    assert (deadline.status, deadline.value, deadline.evidence) == ("PENDING", None, lines)


@pytest.mark.parametrize(
    "boundary",
    [
        "numbered",
        "indent",
        "blank_line",
        "page",
        "column",
        "payment",
        "payment_prior_page",
        "plain_payment_title",
    ],
)
def test_ac05_nearby_lines_do_not_lend_missing_restrictions(boundary: str) -> None:
    lines = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    if boundary == "numbered":
        lines[2] = lines[2].model_copy(update={"text": "2、" + lines[2].text})
    if boundary == "column":
        lines[2] = lines[2].model_copy(update={"bbox": (0.86, 0.176, 0.99, 0.194)})
    if boundary == "indent":
        lines[2] = lines[2].model_copy(update={"bbox": (0.16, 0.176, 0.83, 0.194)})
    if boundary == "blank_line":
        lines = [
            line.model_copy(update={"bbox": (line.bbox[0], y, 0.83, y + 0.025)})
            for line, y in zip(lines, (0.120, 0.147, 0.201, 0.228), strict=True)
        ]
    if boundary == "payment":
        lines.insert(0, source_lines("九、付款与交货验收", top=0.08)[0])
    pages = [RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)]
    if boundary in {"payment_prior_page", "plain_payment_title"}:
        heading = "九、付款方式" if boundary == "payment_prior_page" else "付款方式"
        pages.insert(
            0,
            RecognitionPage(page_no=1, source="ELECTRONIC", lines=source_lines(heading, page_no=1)),
        )
    if boundary == "page":
        pages = [
            RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines[:2]),
            RecognitionPage(
                page_no=3, source="ELECTRONIC", lines=source_lines(LOCATION, REQUIREMENT, page_no=3)
            ),
        ]
    facts = extract(pages)
    assert all(item.status == "PENDING" and item.value is None for item in facts)


@pytest.mark.parametrize(
    ("following", "field", "value", "status"),
    [
        ("乙方应于2041年10月7日交货。", "delivery_date", "2041-10-07", "READY"),
        ("交货地点：湖州南区仓库", "delivery_place", "湖州南区仓库", "READY"),
        ("乙方实际于2041年10月7日到货。", "actual_arrival_date", None, "PENDING"),
        (
            "设备分批交货，第一批为10台。",
            "delivery_batches",
            "设备分批交货,第一批为10台。",
            "READY",
        ),
        ("同时，乙方实际于2041年10月7日到货。", "actual_arrival_date", None, "PENDING"),
        (
            "同时，叉车实际于2041年10月7日到货，原叉车交期不再适用。",
            "actual_arrival_date",
            None,
            "PENDING",
        ),
        (
            "同时，叉车分批交货，叉车交货期限以采购订单为准。",
            "delivery_batches",
            "同时,叉车分批交货,叉车交货期限以采购订单为准。",
            "READY",
        ),
        ("但叉车实际于2041年10月7日到货。", "actual_arrival_date", None, "PENDING"),
        (
            "且叉车分批交货，第一批为10台。",
            "delivery_batches",
            "且叉车分批交货,第一批为10台。",
            "READY",
        ),
        (
            "本项目叉车分批交货，第一批为10台。",
            "delivery_batches",
            "本项目叉车分批交货,第一批为10台。",
            "READY",
        ),
        (
            "同时，叉车分批交货，第一批为10台。",
            "delivery_batches",
            "同时,叉车分批交货,第一批为10台。",
            "READY",
        ),
    ],
)
def test_ac05_independent_facts_keep_their_original_boxes(
    following: str,
    field: str,
    value: str | None,
    status: str,
) -> None:
    lines = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT, following)
    facts = extract([RecognitionPage(page_no=2, source="LOCAL_CPU", lines=lines)])
    clause, independent = facts
    assert (clause.status, clause.value, clause.evidence) == ("READY", "2041-12-07", lines[:4])
    assert (independent.field, independent.status, independent.value, independent.evidence) == (
        field,
        status,
        value,
        lines[4:],
    )


@pytest.mark.parametrize("condition", ["以甲方付清预付款为前提，", "乙方收到第二期款项后，"])
def test_ac05_wrapped_clause_preserves_preceding_prerequisite(condition: str) -> None:
    lines = source_lines(condition, DEADLINE, RATE, LOCATION, REQUIREMENT)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.status, deadline.value, deadline.context) == ("PENDING", None, lines[:1])


@pytest.mark.parametrize(
    "alternative", ["否则交货期限由双方另行约定。", "否则乙方应于2042年1月8日前交货。"]
)
def test_ac05_indented_otherwise_still_qualifies_the_previous_delivery_clause(
    alternative: str,
) -> None:
    lines = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT, alternative)
    lines[4] = lines[4].model_copy(update={"bbox": (0.16, 0.232, 0.83, 0.25)})
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.status, deadline.value, deadline.evidence) == ("PENDING", None, lines)


def test_ac05_distinct_completion_deadlines_keep_both_sources_and_require_review() -> None:
    lines = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT, "乙方应于2041年10月7日交货完毕。")
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.status, deadline.value, deadline.evidence, deadline.conflicting_evidence) == (
        "PENDING",
        None,
        lines,
        True,
    )


@pytest.mark.parametrize("new_heading", ["交货条款", "10、交货条款"])
def test_ac05_a_new_delivery_heading_ends_the_preceding_payment_section(new_heading: str) -> None:
    payment = source_lines("九、付款方式", page_no=1)
    heading = source_lines(new_heading, top=0.08)
    clause = source_lines(DEADLINE, RATE, LOCATION, REQUIREMENT)
    [deadline] = extract(
        [
            RecognitionPage(page_no=1, source="ELECTRONIC", lines=payment),
            RecognitionPage(page_no=2, source="ELECTRONIC", lines=heading + clause),
        ]
    )
    assert (deadline.status, deadline.value, deadline.evidence, deadline.context) == (
        "READY",
        "2041-12-07",
        clause,
        heading,
    )


@pytest.mark.parametrize(
    ("position", "text"),
    [
        ("heading", "9、付款方式"),
        ("heading", "9. 付款方式"),
        ("heading", "9、付款与交货验收"),
        ("heading", "9、合同价款及支付"),
        ("heading", "9.1 付款方式"),
        ("heading", "9.1付款方式"),
        ("heading", "付款及结算方式"),
        ("before", "交货前提：甲方已支付首期款。"),
        ("before", "以下交货期限以乙方收到甲方首期款为前提。"),
        ("before", "以下交货义务仅在卖方收到首期款后生效。"),
        ("before", "该过滤装置的交货期限另议且备件数量：10台。"),
        ("after", "否则备件数量：10台。"),
        ("after", "否则上述交期另议，备件数量：10台。"),
        ("after", "上述交货截止时间以双方确认的2042年1月8日为准。"),
        ("after", "上述交期另议，备件数量：10台。"),
        ("after", "同时，上述交期另议，备件数量：10台。"),
        ("after", "同时，本项目过滤装置分批交货，原约定交期仅适用于第一批。"),
        ("after", "同时，乙方实际于2041年10月7日到货，因此上述交期不再适用。"),
        ("after", "该过滤装置的交货期限由双方另行约定，备件数量：10台。"),
        ("subject", "前两批过滤装置"),
        ("subject", "待选定的过滤装置"),
        ("subject", "由买方任选一台过滤装置"),
        ("subject", "由买方任意挑选的一台过滤装置"),
        ("subject", "由买方后续选定的过滤装置"),
    ],
)
def test_ac05_specific_restrictions_prevent_unqualified_publication(
    position: str, text: str
) -> None:
    texts = [DEADLINE, RATE, LOCATION, REQUIREMENT]
    if position == "before":
        texts.insert(0, text)
    if position == "after":
        texts.append(text)
    if position == "subject":
        texts[:2] = [clause.replace("过滤装置", text) for clause in texts[:2]]
    pages = [RecognitionPage(page_no=2, source="ELECTRONIC", lines=source_lines(*texts))]
    if position == "heading":
        pages.insert(
            0, RecognitionPage(page_no=1, source="ELECTRONIC", lines=source_lines(text, page_no=1))
        )
    facts = {fact.field: fact for fact in extract(pages)}
    deadline = facts.pop("completion_deadline")
    assert (deadline.field, deadline.status, deadline.value) == (
        "completion_deadline",
        "PENDING",
        None,
    )
    if position == "after" and "分批" in text:
        assert facts["delivery_batches"].evidence == pages[-1].lines[-1:]
    elif position == "after" and "实际于" in text:
        assert facts["actual_arrival_date"].evidence == pages[-1].lines[-1:]
        assert facts["actual_arrival_date"].status == "PENDING"
    else:
        assert facts == {}


def test_ac05_preceding_numbered_obligation_does_not_condition_the_next_item() -> None:
    lines = source_lines("3、叉车保修期为三年。", "4、" + DEADLINE, RATE, LOCATION, REQUIREMENT)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence) == (
        "2041-12-07",
        "READY",
        lines[1:],
    )


@pytest.mark.parametrize(
    ("position", "restriction"),
    [
        ("before", "3、甲方付清首期款后，下款交货义务方可生效。"),
        ("before", "3、甲方付清首期款后，乙方方可开始下款交货。"),
        ("before", "3、下款交货须待甲方付清首期款。"),
        ("before", "3、甲方未付清首期款，乙方不得开始下款交货。"),
        ("before", "3、甲方未付清首期款，乙方不得交货。"),
        ("before", "3、甲方未付清首期款，乙方不得交付过滤装置。"),
        ("before", "3、首期款到账前，乙方不得向甲方交付过滤装置。"),
        ("after", "5、上述第4项的交货期限由双方另行约定。"),
        ("after", "5、上述第4项约定的日期仅适用于第一批过滤装置。"),
        ("after", "5、上述第4项约定的日期不适用于第二批过滤装置。"),
        ("after", "5、第4项仅适用于第一批过滤装置。"),
        ("after", "5、第4项交货以甲方付清首期款为条件。"),
        ("after", "5、经双方书面确认，第4项交期顺延三十日。"),
        ("after", "5、第3项和第4项交期均顺延三十日。"),
        ("after", "5、第3项约定的首期款未到账时，第4项交期顺延三十日。"),
        ("after", "5、第3项约定的首期款到账后第4项交期顺延三十日。"),
        ("after", "5、第3项约定的首期款到账后 第4项交期顺延三十日。"),
        ("after", "5、第3项约定的首期款到账后第4项交期由双方另行约定。"),
        ("after", "5、第3项交期顺延三十日且不得交付过滤装置。"),
        ("after", "5、第3项交期顺延三十日且不得交付上述过滤装置。"),
        ("after", "5、第3项交期顺延三十日且不得交付过滤装置及其配套货物。"),
        ("after", "5、第3项交期顺延三十日且不得开始第4项交货。"),
        ("after", "5、第五条 第4款交期顺延三十日。"),
        ("after", "5、交货前提：甲方已付清首期款。"),
        ("after", "5、第4项交货须在甲方付清首期款后执行。"),
        ("after", "5、如遇不可抗力，上款期限顺延三十日。"),
        ("after", "第五条 第4项的交货期限由双方另行约定。"),
        ("after", "第 五 条 第4项的交货期限由双方另行约定。"),
        ("after", "第五条 交货前提：甲方已付清首期款。"),
        ("after", "第六章 第4项交期顺延三十日。"),
        ("after", "5、上款交期顺延三十日并不得开始下款交货。"),
        ("after", "5、不得开始下款交货并上款交期顺延三十日。"),
        ("after", "5、叉车交货期限由甲方另行指定且过滤装置交货期限由双方另行约定。"),
        ("after", "5、叉车交货前提：甲方已付清首期款. 过滤装置交货期限由双方另行约定。"),
    ],
)
def test_ac05_numbered_term_referring_to_the_obligation_requires_review(
    position: str, restriction: str
) -> None:
    texts = ["4、" + DEADLINE, RATE, LOCATION, REQUIREMENT]
    if position == "before":
        texts.insert(0, restriction)
    else:
        texts.append(restriction)
    lines = source_lines(*texts)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    limits = lines[:1] if position == "before" else lines[-1:]
    assert (deadline.value, deadline.status, deadline.context) == (None, "PENDING", limits)


@pytest.mark.parametrize("prefix", ["", "5、"])
@pytest.mark.parametrize("goods", ["叉车", "图书"])
def test_ac05_following_deadline_for_different_goods_leaves_scope_intact(
    prefix: str, goods: str
) -> None:
    lines = source_lines(
        "4、" + DEADLINE, RATE, LOCATION, REQUIREMENT, f"{prefix}{goods}的交货期限以采购订单为准。"
    )
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence) == (
        "2041-12-07",
        "READY",
        lines[:-1],
    )


@pytest.mark.parametrize("prefix", ["", "5、"])
def test_ac05_different_item_number_does_not_restrict_current_obligation(prefix: str) -> None:
    lines = source_lines(
        "3、叉车保修期为三年。",
        "4、" + DEADLINE,
        RATE,
        LOCATION,
        REQUIREMENT,
        prefix + "第3项仅适用于叉车。",
    )
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        "2041-12-07",
        "READY",
        lines[1:5],
        [],
    )


@pytest.mark.parametrize(
    ("current", "restriction"),
    [
        ("4、", "5、经双方书面确认，第3项交期顺延三十日。"),
        ("4、", "5、第三项交期顺延三十日。"),
        ("（四）", "5、第3项交期顺延三十日。"),
    ],
)
def test_ac05_adjacent_reference_uses_corresponding_item_number(
    current: str, restriction: str
) -> None:
    lines = source_lines(current + DEADLINE, RATE, LOCATION, REQUIREMENT, restriction)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        "2041-12-07",
        "READY",
        lines[:4],
        [],
    )


@pytest.mark.parametrize(
    "restrictions",
    [
        ("5、第4项交货", "以甲方付清首期款为条件。"),
        ("5、第4项交货", "须在甲方付清首期款后执行。"),
        ("5、第4项交货以甲方付清首期款为条件。", "该过滤装置的交货期限另议且备件数量：10台。"),
    ],
)
def test_ac05_all_adjacent_restriction_frames_are_preserved(restrictions: tuple[str, ...]) -> None:
    lines = source_lines("4、" + DEADLINE, RATE, LOCATION, REQUIREMENT, *restrictions)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        None,
        "PENDING",
        lines[:4],
        lines[4:],
    )


@pytest.mark.parametrize("prefix", ["", "5、"])
def test_ac05_borrowed_date_changes_the_named_goods_deadline(prefix: str) -> None:
    lines = source_lines(
        "4、" + DEADLINE,
        RATE,
        LOCATION,
        REQUIREMENT,
        prefix + "该过滤装置的交货期限以第3项约定的日期为准。",
    )
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert deadline.status == "PENDING"
    assert deadline.value is None
    assert lines[-1] in deadline.evidence + deadline.context


@pytest.mark.parametrize(
    "restriction",
    [
        "5、第3项交期顺延三十日，第4项付款安排维持原约定。",
        "5、第3项叉车交期按第4项付款条款所列日期顺延三十日。",
        "5、叉车交货前提：甲方已付清叉车首期款。",
        "5、叉车交货前提：甲方已付清过滤装置首期款。",
        "5、甲乙双方同意将第3项交期顺延三十日。",
        "第六章 交货期限变更",
        "5、第3项交期以首期款到账后第4项交期为准。",
        "5、第3项交期顺延三十日且不得早于第4项约定的日期。",
        "5、第3项叉车交期顺延三十日且不得交付上述货物。",
        "5、第3项叉车交期顺延三十日且不得交付上述叉车。",
        "5、叉车交货期限另行约定且不得交付该批货物。",
        "5、叉车交货期限由甲方另行指定且不得开始交货。",
        "5、第3款交期顺延三十日。",
        "5、第五条 第3项交期顺延三十日。",
        "5、第3项交期以首期款到账后第4项交期顺延三十日后的日期为准。",
    ],
)
def test_ac05_other_item_using_current_clause_as_reference_keeps_deadline(restriction: str) -> None:
    lines = source_lines("4、" + DEADLINE, RATE, LOCATION, REQUIREMENT, restriction)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        "2041-12-07",
        "READY",
        lines[:4],
        [],
    )


@pytest.mark.parametrize(
    "intervening",
    ["5、乙方应于2041年10月7日交货。", "5、叉车的交货期限由双方另行约定。"],
)
def test_ac05_relative_next_limit_does_not_skip_the_intervening_item(intervening: str) -> None:
    lines = source_lines(
        "4、" + DEADLINE,
        RATE,
        LOCATION,
        REQUIREMENT,
        intervening,
        "6、如遇不可抗力，上款期限顺延三十日。",
    )
    facts = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    deadline = next(fact for fact in facts if fact.field == "completion_deadline")
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        "2041-12-07",
        "READY",
        lines[:4],
        [],
    )


@pytest.mark.parametrize(
    "tail",
    [
        ("5、如遇不可抗力，下款期限顺延三十日。", "6、叉车应交货。"),
        ("5、甲方未付清首期款，乙方不得开始下款交货。", "6、叉车应交货。"),
        ("第五条 叉车的交货期限由双方另行约定。", "第六条 如遇不可抗力，上款期限顺延三十日。"),
    ],
)
def test_ac05_relative_limit_respects_the_actual_adjacent_item(tail: tuple[str, str]) -> None:
    lines = source_lines("4、" + DEADLINE, RATE, LOCATION, REQUIREMENT, *tail)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        "2041-12-07",
        "READY",
        lines[:4],
        [],
    )


@pytest.mark.parametrize(
    "restriction_text",
    [
        "5、第4项交货以甲方付清首期款为条件。另，叉车规格如下：",
        "5、第4项交货前提：甲方已付清首期款，另外，叉车规格如下：",
        "5、第4项交货前提：甲方已付清首期款，另列叉车规格如下：",
    ],
)
def test_ac05_restriction_keeps_an_independent_quantity_box_available(
    restriction_text: str,
) -> None:
    lines = source_lines("4、" + DEADLINE, RATE, LOCATION, REQUIREMENT)
    top = lines[-1].bbox[1] + 0.025
    restriction = SourceLine(
        page_no=2,
        text=restriction_text,
        bbox=(0.1, top, 0.49, top + 0.018),
        confidence=0.999,
    )
    quantity = SourceLine(
        page_no=2,
        text="叉车数量：10台。",
        bbox=(0.5, top, 0.84, top + 0.018),
        confidence=0.999,
    )
    deadline, count = extract(
        [RecognitionPage(page_no=2, source="ELECTRONIC", lines=[*lines, restriction, quantity])]
    )
    assert (deadline.value, deadline.status, deadline.evidence) == (None, "PENDING", lines)
    assert deadline.context == [restriction]
    assert (count.value, count.status, count.evidence) == ("10", "READY", [quantity])


@pytest.mark.parametrize("quantity_text", ["过滤装置数量：10台。", "过滤装置数量：10台以上。"])
@pytest.mark.parametrize(
    "condition", ["5、第4项交货前提：", "5、第4项交货前提：订单须同时满足下列数量："]
)
def test_ac05_quantity_box_is_the_condition_introduced_by_preceding_box(
    condition: str, quantity_text: str
) -> None:
    lines = source_lines("4、" + DEADLINE, RATE, LOCATION, REQUIREMENT)
    top = lines[-1].bbox[1] + 0.025
    restriction = SourceLine(
        page_no=2,
        text=condition,
        bbox=(0.1, top, 0.49, top + 0.018),
        confidence=0.999,
    )
    quantity = SourceLine(
        page_no=2,
        text=quantity_text,
        bbox=(0.5, top, 0.84, top + 0.018),
        confidence=0.999,
    )
    [deadline] = extract(
        [RecognitionPage(page_no=2, source="ELECTRONIC", lines=[*lines, restriction, quantity])]
    )
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        None,
        "PENDING",
        lines,
        [restriction, quantity],
    )


@pytest.mark.parametrize(
    ("before", "restriction"),
    [
        (True, "3、甲方未付清叉车首期款，乙方不得交付叉车。"),
        (False, "叉车单独结算，叉车货款未付清前，乙方不得交付叉车。"),
    ],
)
def test_ac05_delivery_ban_for_other_goods_keeps_completed_obligation(
    before: bool, restriction: str
) -> None:
    texts = ["4、" + DEADLINE, RATE, LOCATION, REQUIREMENT]
    texts.insert(0 if before else len(texts), restriction)
    lines = source_lines(*texts)
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        "2041-12-07",
        "READY",
        lines[1:] if before else lines[:-1],
        [],
    )


@pytest.mark.parametrize(
    "remedy",
    [
        ("否则买方有权解除合同。",),
        ("否则买方有权要求拒收，由此产生的经济损失", "由卖方承担。"),
    ],
)
def test_ac05_lookahead_passes_all_lines_of_a_recognized_remedy(remedy: tuple[str, ...]) -> None:
    lines = source_lines(
        "4、" + DEADLINE,
        RATE,
        LOCATION,
        REQUIREMENT,
        *remedy,
        "5、第4项仅适用于第一批过滤装置。",
    )
    [deadline] = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.evidence, deadline.context) == (
        None,
        "PENDING",
        lines[:4],
        lines[-1:],
    )


def test_ac05_adjacent_independent_place_and_payment_title_keep_delivery_valid() -> None:
    lines = source_lines(
        "交货地点：湖州南区仓库", DEADLINE, RATE, LOCATION, REQUIREMENT, "付款方式"
    )
    facts = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    place, deadline = facts
    assert (place.value, place.status, place.evidence) == ("湖州南区仓库", "READY", lines[:1])
    assert (deadline.value, deadline.status, deadline.evidence) == (
        "2041-12-07",
        "READY",
        lines[1:5],
    )


def test_ac05_numbered_limit_after_an_independent_place_keeps_its_context() -> None:
    lines = source_lines(
        "4、" + DEADLINE,
        RATE,
        LOCATION,
        REQUIREMENT,
        "交货地点：湖州南区仓库",
        "5、上述第4项约定的日期仅适用于第一批过滤装置。",
    )
    deadline, place = extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    assert (deadline.value, deadline.status, deadline.context) == (None, "PENDING", lines[-1:])
    assert (place.value, place.status, place.evidence) == ("湖州南区仓库", "READY", lines[-2:-1])


@pytest.mark.parametrize("punctuation", ["", "；"])
@pytest.mark.parametrize(
    ("line", "field", "value", "status"),
    [
        ("乙方应于2041年10月7日交货。", "delivery_date", "2041-10-07", "READY"),
        ("交货地点：湖州南区仓库", "delivery_place", "湖州南区仓库", "READY"),
        ("叉车实际于2041年10月7日到货。", "actual_arrival_date", None, "PENDING"),
    ],
)
def test_ac05_missing_clause_period_does_not_hide_independent_facts(
    punctuation: str,
    line: str,
    field: str,
    value: str | None,
    status: str,
) -> None:
    lines = source_lines(
        DEADLINE, RATE, LOCATION, REQUIREMENT.removesuffix("。") + punctuation, line
    )
    facts = {
        fact.field: fact
        for fact in extract([RecognitionPage(page_no=2, source="ELECTRONIC", lines=lines)])
    }
    independent = facts[field]
    assert (independent.value, independent.status, independent.evidence) == (
        value,
        status,
        lines[-1:],
    )


@pytest.mark.parametrize(
    "preceding",
    ["合同总金额：18.5万元", "叉车实际于2041年10月7日到货。", "叉车的交货期限以采购订单为准。"],
)
def test_ac05_preceding_independent_uncertain_fields_keep_clear_delivery_usable(
    preceding: str,
) -> None:
    lines = source_lines(preceding, DEADLINE, RATE, LOCATION, REQUIREMENT)
    lines[0] = lines[0].model_copy(update={"red_ratio": 0.02})
    facts = {
        fact.field: fact
        for fact in extract([RecognitionPage(page_no=2, source="LOCAL_CPU", lines=lines)])
    }
    deadline = facts["completion_deadline"]
    assert (deadline.value, deadline.status, deadline.evidence) == (
        "2041-12-07",
        "READY",
        lines[1:],
    )
