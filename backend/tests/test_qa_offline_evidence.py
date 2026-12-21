"""用同编号不同事实验证本地问答只引用能作答的已授权证据。"""

from collections.abc import Iterator
from os import environ
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.infra.model_gateway import ModelConfig
from app.modules.knowledge import qa_index, qa_material, qa_router
from tests.knowledge_qa_support import recognized, upload_original
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_04b_qa_security_contract import (
    assert_history,
    questions,
    stream_answer,
    sync_answer,
)
from tests.test_knowledge_library_contract import (
    LibrarySeed,
    LibraryUsers,
    library_users,
    provision_library,
    user_access,
)
from tests.test_system_contract import JsonObject, ObjectId, OpenClient


@pytest.fixture
def offline_library(
    request: pytest.FixtureRequest, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[LibraryUsers]:
    monkeypatch.setenv("LLM_MOCK_MODE", "true")
    logins = frozenset({"parent", "child"})

    def provision(client: TestClient) -> LibraryUsers:
        token, workspace = provision_library(client, isolated_env)
        return library_users((client, token, workspace), logins)

    database_url = f"sqlite+pysqlite:///{(tmp_path / 'test.db').as_posix()}"
    standard = (
        request.node.get_closest_marker("slow") is None
        and environ.get("DATABASE_URL") == isolated_env["DATABASE_URL"] == database_url
        and isolated_env["STORAGE_BACKEND"] == "local"
        and Path(isolated_env["STORAGE_LOCAL_ROOT"]) == tmp_path / "storage"
        and Path(isolated_env["DUCKDB_DATA_DIR"]) == tmp_path / "duckdb"
        and not Path(".env").exists()
        and all(
            # 镜像的前端静态目录不参与资料库建档。
            key.casefold() == "frontend_dist_dir"
            or key.casefold() not in Settings.model_fields
            or value == isolated_env.get(key.upper())
            for key, value in environ.items()
        )
    )
    if not standard:
        with open_client() as client:
            yield provision(client)
        return

    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates,
        "qa_offline_evidence", provision, LibrarySeed.capture,
        lambda client, seed: seed.open(client, isolated_env, logins),
    ) as users:
        yield users


def upload(
    users: LibraryUsers, name: str, text: str, *, restricted: bool = False,
) -> ObjectId:
    document = upload_original(
        users.client, users.admin, users.space_id, name, text.encode(),
        scope_type="USER" if restricted else "COMPANY",
        user_grants=[user_access(users.child)] if restricted else [],
    )
    recognized(users.client, users.child.auth if restricted else users.parent.auth, document)
    return document


def documents(result: JsonObject) -> set[ObjectId]:
    return {item["document_id"] for item in result["citations"]}


def test_demo_chooses_two_responsive_facts_over_the_same_code(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(users, "装箱.md", "MT-7184 设备装箱规格：双层木箱。")
    deviation = upload(users, "校准.md", "MT-7184 校准偏差：0.25 毫米。")
    interval = upload(users, "巡检.md", "MT-7184 复检间隔：每隔 46 天[1]。")
    upload(users, "邻号巡检.md", "MT-7185 校准偏差：9.99 毫米。复检间隔：每隔 99 天。")
    query = "MT-7184 的校准偏差是多少？复检间隔多少天？"

    comparable: tuple[object, object] | None = None
    for streaming in (False, True):
        if streaming:
            result = stream_answer(users.client.post(
                questions(users.space_id, True), headers=users.parent.auth, json={"question": query},
            ))
        else:
            result = sync_answer(users.client, users.space_id, users.parent.auth, query)
        sources = [
            {key: value for key, value in citation.items() if key != "id"}
            for citation in result["citations"]
        ]
        payload = (result["answer"], sources)
        if comparable is None:
            comparable = payload
        else:
            assert payload == comparable
        assert "［1］" in result["answer"] and "[1]" not in result["answer"]
        assert documents(result) == {deviation, interval}
        assert "MT-7184" in result["answer"] and "0.25" in result["answer"] and "46" in result["answer"]
        assert all(value not in result["answer"] for value in ("双层木箱", "MT-7185", "9.99"))
        assert any("0.25" in citation["excerpt"] for citation in result["citations"])
        assert any("46" in citation["excerpt"] for citation in result["citations"])

        followup = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth,
            json={"question": "刚才提到的复检间隔再确认一下。", "parent_question_id": result["id"]},
        ))
        assert documents(followup) == {interval}
        assert "46" in followup["answer"] and "0.25" not in followup["answer"]


    listed = sync_answer(
        users.client, users.space_id, users.parent.auth, "MT-7184 的校准偏差和复检间隔分别是多少？",
    )
    assert documents(listed) == {deviation, interval}


def test_demo_refuses_an_inaccessible_fact_despite_a_shared_code(offline_library: LibraryUsers) -> None:
    users = offline_library
    visible = upload(users, "装卸.md", "SD-3852 卸车月台：北区七号。")
    hidden = upload(users, "保管.md", "SD-3852 样本保管地点：独立恒温柜。", restricted=True)
    process = upload(users, "流程.md", "SD-3852 样本保管流程：每周巡查。")
    missing = upload(users, "未记载.md", "SD-3852 样本保管地点由双方确认。")
    upload(users, "另一批记录.md", "SD-3853 样本保管地点：中心档案室，关联工单 SD-3852。")

    query = "SD-3852 样本保管地点在哪里？"
    denied = sync_answer(users.client, users.space_id, users.parent.auth, query)
    sse = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": query},
    ), require_delta=False)
    allowed = sync_answer(users.client, users.space_id, users.child.auth, query)
    lookup = sync_answer(users.client, users.space_id, users.parent.auth, "SD-3852")

    short = sync_answer(users.client, users.space_id, users.parent.auth, "SD-3852 的月台是什么？")

    for refusal in (denied, sse):
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []
    assert documents(allowed) == {hidden} and "独立恒温柜" in allowed["answer"]
    assert documents(lookup) == {visible, process, missing} and "SD-3852" in lookup["answer"]
    assert "SD-3853" not in lookup["answer"]
    assert documents(short) == {visible} and "北区七号" in short["answer"]


def test_demo_keeps_the_cited_subject_when_asking_about_a_mixed_document(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    doc = upload(
        users, "分批校准.md",
        "工单 KT-4208 调试周期：18 天。调试周期须经班组批准。负载：300 千克。\n"
        "工单 KT-4209 调试周期：71 天，关联工单 KT-4208。负载：1,250 千克。",
    )
    parent = sync_answer(users.client, users.space_id, users.parent.auth, "KT-4208 调试周期是多少？")
    followup = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth,
        json={"question": "刚才提到的调试周期再确认一下。", "parent_question_id": parent["id"]},
    ))
    combined = sync_answer(
        users.client, users.space_id, users.parent.auth, "KT-4208 的调试周期是多少？KT-4209 的负载是多少？",
    )
    assert documents(combined) == {doc}
    assert "18 天" in combined["answer"] and "1,250 千克" in combined["answer"]
    assert "71 天" not in combined["answer"] and "300 千克" not in combined["answer"]
    for answer in (parent, followup):
        assert documents(answer) == {doc}
        assert "18 天" in answer["answer"] and "71 天" not in answer["answer"]
        assert "批准" not in answer["answer"]


def test_demo_does_not_treat_a_referenced_standard_as_the_record_identifier(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    upload(users, "样本保管记录.md", "适用标准 ISO9001。")
    upload(users, "样本保管记录附页.md", "设备型号 ZX-65。")
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "样本保管记录的编号是什么？")
    assert answer["answer"] == "当前空间没有可用于回答这个问题的资料。"
    assert answer["citations"] == []

    upload(users, "设备验收单.md", "批次编号 QX-108。")
    upload(users, "设备验收单附页.md", "复核人员 HR-21。")
    mismatched = sync_answer(
        users.client, users.space_id, users.parent.auth, "设备验收单的验收编号是什么？",
    )
    assert mismatched["answer"] == "当前空间没有可用于回答这个问题的资料。"
    assert mismatched["citations"] == []


def test_demo_covers_both_fields_when_three_candidates_repeat_one_field(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    copies = {
        upload(users, f"巡回记录{ordinal}.md", "PF-6133 巡检周期：11 天。")
        for ordinal in range(3)
    }
    process = upload(users, "清点流程.md", "PF-6133 出库数量核对流程：每班登记。")
    placeholder = upload(users, "数量占位.md", "PF-6133 出库数量：[2]。")
    quantity = upload(users, "发运总量.md", "PF-6133 出库数量：1,250 件。")
    answer = sync_answer(
        users.client, users.space_id, users.parent.auth, "PF-6133 出库数量与巡检周期分别是多少？",
    )
    assert quantity in documents(answer)
    assert documents(answer).isdisjoint({process, placeholder})
    assert documents(answer) & copies
    assert "1,250 件" in answer["answer"] and "11 天" in answer["answer"]

def test_demo_distinguishes_record_type_quantity_limit_and_next_task(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    heading = upload(users, "校准标题.md", "校准清单 AA-101。")
    limits = upload(users, "校准上限.md", "AA-101 校准偏差上限 8 毫米。")
    upload(
        users, "分工单巡检.md", "AA-101 装箱规格：双层木箱。\n"
        "工单 AA-102 装箱规格：防潮袋。\n复检间隔：99 天。",
    )
    upload(users, "检验记录.md", "Previous invoice record IN-420.")
    upload(users, "进料检验记录.md", "Outgoing inspection for returned incoming goods XY-601.")
    upload(users, "进料检验记录备注.md", "Outgoing inspection (unrelated to incoming quality inspection) QA-654.")
    upload(users, "进料检验记录归档区-出货检验记录.md", "Incoming inspection QA-655.")
    upload(users, "过程界限.md", "AA-101 校准偏差必须在 9 毫米以内（工艺要求）。")
    upload(users, "复核界限.md", "AA-101 校准偏差须控制在 9 毫米以内方可放行。")
    interval = upload(
        users, "附检验依据.md",
        "QA-101 工单。\nISO-9001 标准：本工单的检验依据。\n本工单复检间隔：8 天。",
    )
    upload(
        users, "引用工单.md", "AA-101 装箱规格：木箱。\n"
        "上游工单 AA-102 已完成。\n本工单检修间隔：88 天。",
    )
    for question in (
        "AA-101 校准偏差是多少？", "AA-101 的复检间隔是多少？", "检验记录的编号是什么？",
        "进料检验记录的编号是什么？", "AA-102 的检修间隔是多少？",
        "ISO-9001 的复检间隔是多少？",
    ):
        refusal = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []

    upload(users, "异号标准工时.md", "RV-101 已归档。\nRV-102 标准工时：19 小时。")
    no_hours = sync_answer(users.client, users.space_id, users.parent.auth, "RV-101 的标准工时是多少？")
    assert no_hours["citations"] == []
    hours = upload(users, "本件标准工时.md", "RV-101 标准工时：8 小时。")
    working_hours = sync_answer(
        users.client, users.space_id, users.parent.auth, "RV-101 的标准工时是多少？",
    )
    assert documents(working_hours) == {hours} and "8 小时" in working_hours["answer"]
    deviation = upload(users, "实测记录.md", "AA-101 校准偏差 3 毫米，允许值 9 毫米以内。")
    measured = sync_answer(users.client, users.space_id, users.parent.auth, "AA-101 校准偏差是多少？")
    assert documents(measured) == {deviation} and "3 毫米" in measured["answer"]

    schedule = sync_answer(users.client, users.space_id, users.parent.auth, "QA-101 的复检间隔是多少？")
    assert documents(schedule) == {interval} and "8 天" in schedule["answer"]
    incoming = upload(users, "进料检验记录原件.md", "Incoming inspection XY-602.")
    quality = upload(users, "进料检验记录复核件.md", "Incoming quality inspection QA-652.")
    outgoing = upload(users, "进料检验区-出货检验记录.md", "Outgoing inspection QA-653.")
    shipped = sync_answer(users.client, users.space_id, users.parent.auth, "出货检验记录的编号是什么？")
    assert documents(shipped) == {outgoing} and "QA-653" in shipped["answer"]
    qualified = sync_answer(
        users.client, users.space_id, users.parent.auth, "进料检验记录的编号是什么？",
    )
    assert documents(qualified) == {incoming, quality}
    assert "XY-602" in qualified["answer"] and "QA-652" in qualified["answer"]
    general = sync_answer(users.client, users.space_id, users.parent.auth, "检验记录的编号是什么？")
    assert documents(general) == {incoming, quality, outgoing}
    assert "QA-653" in general["answer"] and "QA-654" not in general["answer"]

    lookup = sync_answer(users.client, users.space_id, users.parent.auth, "AA-101")
    assert heading in documents(lookup)
    limit_answer = sync_answer(users.client, users.space_id, users.parent.auth, "AA-101 的校准偏差上限是多少？")
    assert documents(limit_answer) == {limits}
    assert "8 毫米" in limit_answer["answer"]

def test_demo_keeps_adjacent_objects_and_fields_separate(offline_library: LibraryUsers) -> None:
    users = offline_library
    adjacent = upload(
        users, "并列工单.md",
        "OD-207 复检间隔：5 天，OD-208 复检间隔：9 天。",
    )
    for code, expected, other in (("OD-207", "5 天", "9 天"), ("OD-208", "9 天", "5 天")):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert documents(answer) == {adjacent}
        assert expected in answer["answer"] and other not in answer["answer"]

    reverse = upload(
        users, "逆序工单.md",
        "PL-717 复检间隔：12 天，工单 PL-716 复检间隔：6 天。",
    )
    mixed = upload(
        users, "分字段工单.md",
        "NB-724 复检间隔：17 天，NB-725 装箱规格：纸盒。本工单复检间隔：23 天。",
    )
    for code, record, expected, other in (
        ("PL-716", reverse, "6 天", "12 天"),
        ("PL-717", reverse, "12 天", "6 天"),
        ("NB-724", mixed, "17 天", "23 天"),
        ("NB-725", mixed, "23 天", "17 天"),
    ):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert documents(answer) == {record}
        assert expected in answer["answer"] and other not in answer["answer"]

    upload(users, "部分工单.md", "WS-418 工单，WS-417 复检间隔：4 天。")
    upload(
        users, "工单检验要求.md",
        "VX-349 工单。\nVX-350 标准：本工单以目视检查为检验依据。\n本工单复检间隔：8 天。",
    )
    for code in ("WS-418", "VX-349", "VX-350"):
        refusal = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []

def test_demo_distinguishes_labeled_subject_from_reference_and_field_values(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(
        users, "关系不明的工单.md",
        "WF-710 工单。工单 WF-711 标准：本工单以目视检查为检验依据。本工单复检间隔：8 天。",
    )
    for question in ("WF-710 的复检间隔是多少？", "WF-711 的复检间隔是多少？", "复检间隔是多少？"):
        refusal = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []

    original = upload(
        users, "装箱说明.md",
        "工单 FU-357 装箱规格：木盒，FU-359 是包装箱型号。本工单复检间隔：11 天。",
    )
    refusal = sync_answer(users.client, users.space_id, users.parent.auth, "FU-359 的复检间隔是多少？")
    assert refusal["citations"] == []
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "FU-357 的复检间隔是多少？")
    assert documents(answer) == {original} and "11 天" in answer["answer"]

    direct = upload(
        users, "各自复检间隔.md",
        "RA-561 复检间隔：5 天，工单（RA-562）复检间隔：9 天。",
    )
    for code, expected, other in (("RA-561", "5 天", "9 天"), ("RA-562", "9 天", "5 天")):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert documents(answer) == {direct}
        assert expected in answer["answer"] and other not in answer["answer"]

    new_owner = upload(
        users, "跨工单复核说明.md",
        "工单 RP-514。工单 RP-516。包装箱型号复核。本工单复检间隔：13 天。",
    )
    bracketed_value = upload(
        users, "装箱型号说明.md",
        "工单 ML-791 装箱规格：纸盒，ML-793（包装箱型号）。本工单复检间隔：19 天。",
    )
    for no_evidence, verified, record, value in (
        ("RP-514", "RP-516", new_owner, "13 天"),
        ("ML-793", "ML-791", bracketed_value, "19 天"),
    ):
        refusal = sync_answer(users.client, users.space_id, users.parent.auth, f"{no_evidence} 的复检间隔是多少？")
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{verified} 的复检间隔是多少？")
        assert documents(answer) == {record} and value in answer["answer"]

    next_with_note = upload(
        users, "复核工单与补充说明.md",
        "工单 KR-623。工单 KR-624 为验收工单，需确认包装箱型号。本工单复检间隔：21 天。",
    )
    value_with_note = upload(
        users, "型号与补充说明.md",
        "工单 CP-351。CP-354 是包装箱型号，采用图册维护。本工单复检间隔：27 天。",
    )
    for absent, verified, record, value in (
        ("KR-623", "KR-624", next_with_note, "21 天"),
        ("CP-354", "CP-351", value_with_note, "27 天"),
    ):
        refusal = sync_answer(users.client, users.space_id, users.parent.auth, f"{absent} 的复检间隔是多少？")
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{verified} 的复检间隔是多少？")
        assert documents(answer) == {record} and value in answer["answer"]

    model_for_order = upload(
        users, "限本工单的备件型号.md",
        "工单 DW-840。DW-841 为包装箱型号，仅用于本工单。本工单复检间隔：31 天。",
    )
    model_with_status = upload(
        users, "已登记的备件型号.md",
        "工单 HB-252。HB-254（包装箱型号）已登记。本工单复检间隔：36 天。",
    )
    for absent, verified, record, value in (
        ("DW-841", "DW-840", model_for_order, "31 天"),
        ("HB-254", "HB-252", model_with_status, "36 天"),
    ):
        refusal = sync_answer(users.client, users.space_id, users.parent.auth, f"{absent} 的复检间隔是多少？")
        assert refusal["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert refusal["citations"] == []
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{verified} 的复检间隔是多少？")
        assert documents(answer) == {record} and value in answer["answer"]


def test_demo_preserves_only_proven_scope_after_annotations_and_mentions(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(
        users, "角色相冲突的编号.md",
        "工单 UA-201。工单 UA-202（复核型号）已登记。本工单复检间隔：21 天。",
    )
    upload(
        users, "仅供另一个工单使用的型号.md",
        "工单 UB-301。UB-302 为包装箱型号，仅供工单 UB-303 使用。本工单复检间隔：17 天。",
    )
    for code in ("UA-201", "UA-202", "UB-301", "UB-302", "UB-303"):
        rejection = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert rejection["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert rejection["citations"] == []

    purpose = upload(
        users, "型号用途在括注中.md",
        "工单 UC-401。UC-402（包装箱型号，仅用于本工单）已登记。本工单复检间隔：24 天。",
    )
    nested = upload(
        users, "型号含备用注记.md",
        "工单 UD-501。UD-502（包装箱型号（备用））已登记。本工单复检间隔：29 天。",
    )
    for actual, value_code, record, days in (
        ("UC-401", "UC-402", purpose, "24 天"), ("UD-501", "UD-502", nested, "29 天"),
    ):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{actual} 的复检间隔是多少？")
        assert documents(answer) == {record}
        assert days in answer["answer"]
        rejection = sync_answer(users.client, users.space_id, users.parent.auth, f"{value_code} 的复检间隔是多少？")
        assert rejection["answer"] == "当前空间没有可用于回答这个问题的资料。"
        assert rejection["citations"] == []


def test_demo_does_not_infer_ownership_from_conflicting_roles_and_purpose(offline_library: LibraryUsers) -> None:
    users = offline_library
    examples = (
        ("外层角色冲突.md", "工单 ME-101。ME-102（包装箱型号（备用）复核工单）已登记。", ("ME-101", "ME-102")),
        ("内层注记.md", "工单 MF-101。工单 MF-102（包装箱（备用）型号）已登记。", ("MF-101", "MF-102")),
        ("一段混合用途.md", "工单 MG-101。MG-102（包装箱型号仅用于本工单）已登记。", ("MG-101", "MG-102")),
        (
            "提及工单和工位.md", "工单 MH-101。MH-102 为包装箱型号，仅供工单：MH-103 使用（工位：北区）。",
            ("MH-101", "MH-102", "MH-103"),
        ),
    )
    for title, text, codes in examples:
        upload(users, title, f"{text}本工单复检间隔：27 天。")
        for code in codes:
            rejection = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
            assert rejection["answer"] == "当前空间没有可用于回答这个问题的资料。"
            assert rejection["citations"] == []

    subsequent = (
        (
            "括注角色相冲突.md", "工单 NC-230。工单 NC-231（包装箱型号（备用）仅用于本工单）已登记。",
            ("NC-230", "NC-231"),
        ),
        (
            "角色未选定.md", "工单 ND-240。ND-243（工单（待定）或包装箱型号）已登记。",
            ("ND-240", "ND-243"),
        ),
        (
            "备注含校验记录.md", "工单 NE-250。NE-251 为包装箱型号，仅供校验记录：NE-252 使用，工位：北区。",
            ("NE-250", "NE-251", "NE-252"),
        ),
    )
    for title, text, codes in subsequent:
        upload(users, title, f"{text}本工单复检间隔：42 天。")
        for code in codes:
            rejection = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
            assert rejection["answer"] == "当前空间没有可用于回答这个问题的资料。"
            assert rejection["citations"] == []


def test_demo_separates_inline_record_facts_from_unproven_inheritance(offline_library: LibraryUsers) -> None:
    users = offline_library
    rounds = upload(
        users, "归属未明确的分批校准.md",
        "工单 KT-4208 调试周期：18 天。调试周期须经班组批准。负载：300 千克。\n"
        "巡回记录：KT-4209 调试周期：71 天，关联工单 KT-4208。负载：1,250 千克。",
    )
    upload(
        users, "归属未明确的跨工单复核.md",
        "工单 RP-514。工单 RP-516 为包装箱型号复核工单。本工单复检间隔：13 天。",
    )
    for question, unavailable in (
        ("KT-4209 的负载是多少？", "1,250"),
        ("RP-514 的复检间隔是多少？", "13"),
        ("RP-516 的复检间隔是多少？", "13"),
    ):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert answer["citations"] == []
        assert unavailable not in answer["answer"]

    first_load = sync_answer(users.client, users.space_id, users.parent.auth, "KT-4208 的负载是多少？")
    assert documents(first_load) == {rounds}
    assert "300 千克" in first_load["answer"] and "1,250" not in first_load["answer"]
    inline = sync_answer(users.client, users.space_id, users.parent.auth, "KT-4209 的调试周期是多少？")
    assert documents(inline) == {rounds}
    assert "71 天" in inline["answer"] and "18 天" not in inline["answer"]


def test_demo_requires_unambiguous_ownership_for_later_sentences(offline_library: LibraryUsers) -> None:
    users = offline_library
    controls = (
        ("明确复核工单.md", "工单 XA-520。工单 XA-522。包装箱型号复核。本工单复检间隔：13 天。", "XA-522"),
        ("校验记录事实.md", "工单 XC-540。校验记录：XC-542 复检间隔：13 天。", "XC-542"),
    )
    for name, text, code in controls:
        record = upload(users, name, text)
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert documents(result) == {record} and "13 天" in result["answer"]

    location = upload(users, "库位明确.md", "工单 XE-590。保管地点：B2 恒温柜。")
    stored = sync_answer(users.client, users.space_id, users.parent.auth, "XE-590 的保管地点在哪里？")
    assert documents(stored) == {location} and "B2 恒温柜" in stored["answer"]

    examples = (
        (
            "工单与型号声明冲突.md", "工单 XB-530。工单 XB-532 为包装箱型号仅用于本工单。",
            ("XB-530", "XB-532"),
        ),
        (
            "仅供校验记录.md", "工单 XD-550。仅供校验记录：XD-552 使用工位：北区。",
            ("XD-550", "XD-552"),
        ),
        (
            "括注列举两种角色.md", "工单 UA-610。UA-612（包装箱型号，或复核工单）已登记。",
            ("UA-610", "UA-612"),
        ),
        (
            "括注反向列举两种角色.md", "工单 UB-620。UB-622（复核工单，或包装箱型号）已登记。",
            ("UB-620", "UB-622"),
        ),
        (
            "直接声明角色未选定.md", "工单 UC-630。工单 UC-632 为包装箱型号或复核工单。",
            ("UC-630", "UC-632"),
        ),
        (
            "用途中同行字段.md", "工单 UD-640。仅供校验记录：UD-642 使用　工位：北区。",
            ("UD-640", "UD-642"),
        ),
        (
            "裸编号类型不明确.md", "工单 UE-650。UE-652 为备用包装箱。",
            ("UE-650", "UE-652"),
        ),
    )
    for name, text, codes in examples:
        upload(users, name, f"{text}本工单复检间隔：13 天。")
        for code in codes:
            result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
            assert result["citations"] == []
            assert "13" not in result["answer"]


def test_demo_does_not_assign_alternatives_or_reference_facts_to_another_object(offline_library: LibraryUsers) -> None:
    users = offline_library
    certain = upload(
        users, "工单内的库位.md",
        "工单 TF-102 保管地点：B2 恒温柜。本工单复检间隔：31 天。",
    )
    for question, value in (
        ("TF-102 的保管地点在哪里？", "B2 恒温柜"), ("TF-102 的复检间隔是多少？", "31 天"),
    ):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert documents(answer) == {certain} and value in answer["answer"]

    examples = (
        ("括注选择之一.md", "工单 TA-101。TA-102（包装箱型号，或本工单）已登记。本工单复检间隔：27 天。"),
        ("括注倒换顺序.md", "工单 TB-101。TB-102（本工单，或包装箱型号）已登记。本工单复检间隔：27 天。"),
        ("声明选择之一.md", "工单 TC-101。工单 TC-102 为复核工单，或包装箱型号。本工单复检间隔：27 天。"),
        ("声明倒换顺序.md", "工单 TD-101。工单 TD-102 为包装箱型号，或复核工单。本工单复检间隔：27 天。"),
        ("关联对象另有事实.md", "工单 TE-101。工单 TE-102。关联工单 TE-101 复检间隔：27 天。"),
        ("括注后备选一种.md", "工单 TG-101。工单 TG-102（复核工单），或包装箱型号。本工单复检间隔：27 天。"),
        ("括注后直接续备选.md", "工单 TH-101。工单 TH-102（复核工单）或包装箱型号。本工单复检间隔：27 天。"),
        ("关联编号后另起字段.md", "工单 TI-101。关联工单 TI-102，复检间隔：27 天。"),
        ("分号后续备选.md", "工单 TK-101。工单 TK-102（复核工单）；或包装箱型号。本工单复检间隔：27 天。"),
    )
    first_codes = ("TA", "TB", "TC", "TD", "TE", "TG", "TH", "TI", "TK")
    for (name, text), code in zip(examples, first_codes, strict=True):
        upload(users, name, text)
        for suffix in ("101", "102"):
            answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{code}-{suffix} 的复检间隔是多少？")
            assert answer["citations"] == []
            assert "27" not in answer["answer"]


def test_demo_keeps_preceding_fact_before_a_reference_with_its_own_field(offline_library: LibraryUsers) -> None:
    users = offline_library
    record = upload(
        users, "主件与关联件的间隔.md",
        "工单 TJ-102 复检间隔：12 天，关联工单 TJ-101，复检间隔：27 天。",
    )
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "TJ-102 的复检间隔是多少？")
    assert documents(answer) == {record}
    assert "12 天" in answer["answer"] and "27" not in answer["answer"]
    related = sync_answer(users.client, users.space_id, users.parent.auth, "TJ-101 的复检间隔是多少？")
    assert related["citations"] == [] and "27" not in related["answer"]


def test_inline_subject_can_disprove_formal_title_fallback() -> None:
    config = ModelConfig(base_url="http://127.0.0.1", model_name="synthetic")
    stamp = qa_index.Stamp(1, "v1", 1)
    title = "AA-101 核准件.pdf"
    bbox = (0.0, 0.0, 1.0, 1.0)
    approved = qa_material.Source(1, bbox, "合同总价 1200 元", evidence_id=17)
    formal = qa_index.Match(qa_material.Material(1, title, (approved,)), stamp)
    for body_code in ("AA-102", "AA-101"):
        line = qa_material.Source(2, bbox, f"合同校验记录：{body_code} 工位：北区。")
        recognized_source = qa_index.Match(qa_material.Material(1, title, (line,)), stamp)
        request = qa_router.Prepared(
            config, "AA-101 的合同总价是多少？", None, None, matches=[formal, recognized_source],
        )
        facts = list(qa_router._local_evidence(request))
        if body_code == "AA-102":
            assert facts == []
        else:
            assert [(number, sources) for number, _, _, sources in facts] == [(1, (approved,))]


def test_demo_looks_up_only_an_unambiguous_identifier(offline_library: LibraryUsers) -> None:
    users = offline_library
    documents_with_alternatives = (
        ("备选角色同句.md", "工单 RB-402（复核工单），或包装箱型号。", "RB-402"),
        ("备选角色分句.md", "工单 RC-403（复核工单）；或包装箱型号。", "RC-403"),
    )
    for title, content, code in documents_with_alternatives:
        upload(users, title, content)
        answer = sync_answer(users.client, users.space_id, users.parent.auth, code)
        assert answer["citations"] == [] and code not in answer["answer"]
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": code},
        ), require_delta=False)
        assert streamed["citations"] == [] and code not in streamed["answer"]
    certain = upload(users, "确定的复核工单.md", "工单 RD-404（复核工单）。")
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "RD-404")
    assert documents(answer) == {certain} and "RD-404" in answer["answer"]


def test_demo_does_not_attach_the_related_objects_own_field_to_the_record(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(users, "其间隔只指关联件.md", "工单 RF-510。关联工单 RF-511，其复检间隔为 27 天。")
    for code in ("RF-510", "RF-511"):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert answer["citations"] == [] and "27" not in answer["answer"]
    precise = upload(
        users, "主件与关联件各有字段.md",
        "工单 RG-520 复检间隔：12 天，关联工单 RG-521，其复检间隔为 27 天。",
    )
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "RG-520 的复检间隔是多少？")
    assert documents(answer) == {precise}
    assert "12 天" in answer["answer"] and "27" not in answer["answer"]


def test_demo_checks_parenthetical_alternatives_before_quoting_an_identifier(offline_library: LibraryUsers) -> None:
    users = offline_library
    cases = (
        ("分号后括注备选.md", "工单 RH-410（复核工单）；（或包装箱型号）。", "RH-410"),
        ("逗号后括注备选.md", "工单 RI-411（复核工单），（或包装箱型号）。", "RI-411"),
        ("引号内备选.md", "工单 RL-412（复核工单）；「或包装箱型号」。", "RL-412"),
    )
    for label, text, code in cases:
        upload(users, label, f"{text}本工单复检间隔：27 天。")
        for question in (code, f"{code} 的复检间隔是多少？"):
            answer = sync_answer(users.client, users.space_id, users.parent.auth, question)
            assert answer["citations"] == [] and code not in answer["answer"] and "27" not in answer["answer"]
            streamed = stream_answer(users.client.post(
                questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
            ), require_delta=False)
            assert streamed["citations"] == [] and code not in streamed["answer"] and "27" not in streamed["answer"]


def test_demo_does_not_quote_fields_in_a_related_objects_note(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(users, "关联件的括注事实.md", "工单 RJ-420。关联工单 RJ-422（其复检间隔为 27 天）。")
    for code in ("RJ-420", "RJ-422"):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert answer["citations"] == [] and "27" not in answer["answer"]
    direct = upload(
        users, "主件确定而关联件在括注.md",
        "工单 RK-430 复检间隔：12 天，关联工单 RK-431（其复检间隔为 27 天）。",
    )
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "RK-430 的复检间隔是多少？")
    assert documents(answer) == {direct}
    assert "12 天" in answer["answer"] and "27" not in answer["answer"]

    upload(users, "关联括注内分号.md", "工单 RM-440。关联工单 RM-442（已登记；其复检间隔为 27 天）。")
    answer = sync_answer(users.client, users.space_id, users.parent.auth, "RM-440 的复检间隔是多少？")
    assert answer["citations"] == [] and "27" not in answer["answer"]


def test_demo_rejects_explicit_identifier_uncertainty_without_repeated_role(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(users, "未确认是否本件.md", "工单 DA-401（复核工单）或非本件。复检间隔：27 天。")
    for question in ("DA-401", "DA-401 的复检间隔是多少？"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == [] and "27" not in result["answer"] and "DA-401" not in result["answer"]


def test_demo_keeps_unassigned_reference_fields_out_of_the_primary_scope(offline_library: LibraryUsers) -> None:
    users = offline_library
    cases = (
        ("关联引号内分号.md", "工单 DB-410。关联工单 DB-412「已登记；其复检间隔为 27 天」。", "DB-410"),
        ("无编号关联件.md", "工单 DC-420。关联工单（已登记；其复检间隔为 27 天）。", "DC-420"),
    )
    for title, text, code in cases:
        upload(users, title, text)
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert result["citations"] == [] and "27" not in result["answer"]
    confirmed = upload(
        users, "主件先行记录.md",
        "工单 DD-430 复检间隔：12 天，关联工单（已登记；其复检间隔为 27 天）。",
    )
    result = sync_answer(users.client, users.space_id, users.parent.auth, "DD-430 的复检间隔是多少？")
    assert documents(result) == {confirmed}
    assert "12 天" in result["answer"] and "27" not in result["answer"]


def test_demo_does_not_treat_quoted_conflicts_and_negative_choices_as_certain(offline_library: LibraryUsers) -> None:
    users = offline_library
    cases = (
        ("引号内冲突角色.md", "工单 UA-510（「包装箱型号」）。复检间隔：27 天。", "UA-510"),
        ("型号是否本件未确认.md", "工单 UB-512 或非本件。复检间隔：27 天。", "UB-512"),
    )
    for title, text, code in cases:
        upload(users, title, text)
        for question in (code, f"{code} 的复检间隔是多少？"):
            result = sync_answer(users.client, users.space_id, users.parent.auth, question)
            assert result["citations"] == [] and code not in result["answer"] and "27" not in result["answer"]


def test_demo_does_not_inherit_the_referred_objects_field_across_a_sentence(offline_library: LibraryUsers) -> None:
    users = offline_library
    cases = (
        (
            "直引号内分号.md", '工单 UC-520。关联工单 UC-522"已登记；其复检间隔为 27 天"。',
            ("UC-520", "UC-522"),
        ),
        (
            "有号关联件的下一句.md", "工单 UD-530。关联工单 UD-532 已登记。其复检间隔为 27 天。",
            ("UD-530", "UD-532"),
        ),
        ("无号关联件的下一句.md", "工单 UE-540。关联工单已登记。其复检间隔为 27 天。", ("UE-540",)),
        ("编号后冒号引出关联件.md", "工单 UF-550：关联工单（已登记；其复检间隔为 27 天）。", ("UF-550",)),
    )
    for title, text, codes in cases:
        upload(users, title, text)
        for code in codes:
            result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
            assert result["citations"] == [] and "27" not in result["answer"]
    certain = upload(
        users, "实值与操作附注.md",
        "工单 UG-560。复检间隔：12 天「操作说明；或在停线后复检」。",
    )
    result = sync_answer(users.client, users.space_id, users.parent.auth, "UG-560 的复检间隔是多少？")
    assert documents(result) == {certain} and "12 天" in result["answer"]


def test_demo_does_not_use_annotation_numbers_or_unproven_ownership(offline_library: LibraryUsers) -> None:
    users = offline_library
    cases = (
        ("次数并非间隔.md", "工单 VA-601。复检间隔：「操作说明；或在停线后复检 27 次」。", "VA-601"),
        ("主件注记提及关联工单.md", "工单 VB-602（已登记；关联工单复检间隔：27 天）。", "VB-602"),
        (
            "该工单未指定.md", "工单 VC-603。关联工单 VC-613 已登记。该工单复检间隔为 27 天。",
            "VC-603",
        ),
        ("非本件声明.md", "工单 VD-604 并非本件。复检间隔：27 天。", "VD-604"),
    )
    for title, text, code in cases:
        upload(users, title, text)
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert result["citations"] == [] and "27" not in result["answer"]
    lookup = sync_answer(users.client, users.space_id, users.parent.auth, "VD-604")
    assert lookup["citations"] == [] and "VD-604" not in lookup["answer"]


def test_demo_keeps_a_same_sentence_field_with_a_single_clear_owner(offline_library: LibraryUsers) -> None:
    users = offline_library
    record = upload(users, "同句明确主体.md", "工单 VE-605，其复检间隔：12 天。")
    result = sync_answer(users.client, users.space_id, users.parent.auth, "VE-605 的复检间隔是多少？")
    assert documents(result) == {record} and "12 天" in result["answer"]


def test_demo_does_not_carry_an_unclear_reference_to_a_later_field(offline_library: LibraryUsers) -> None:
    users = offline_library
    upload(
        users, "指代之后的工时.md",
        "工单 WA-701。关联工单 WA-702 已登记。其复检间隔：12 天。标准工时：27 小时。",
    )
    for code in ("WA-701", "WA-702"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的标准工时是多少？")
        assert result["citations"] == [] and "27" not in result["answer"]


def test_demo_does_not_confirm_unproven_identifiers_or_take_values_from_straight_quotes(
    offline_library: LibraryUsers,
) -> None:
    users = offline_library
    cases = (
        ("编号标签带否定.md", "编号：WB-711 并非本件。复检间隔：27 天。", "WB-711"),
        ("类型括注后带否定.md", "工单 WC-712（复核工单）并非本件。复检间隔：27 天。", "WC-712"),
        ("直单引号中只有注记.md", "工单 WD-713。复检间隔：'停线后复检 27 次'。", "WD-713"),
    )
    for title, text, code in cases:
        upload(users, title, text)
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的复检间隔是多少？")
        assert result["citations"] == [] and "27" not in result["answer"]
    for code in ("WB-711", "WC-712"):
        answer = sync_answer(users.client, users.space_id, users.parent.auth, code)
        assert answer["citations"] == [] and code not in answer["answer"]
    reference = upload(
        users, "同句与跨句的明确编号.md", "编号：WE-714。It's ready.；复检间隔：12 天。",
    )
    result = sync_answer(users.client, users.space_id, users.parent.auth, "WE-714 的复检间隔是多少？")
    assert documents(result) == {reference} and "12 天" in result["answer"]


@pytest.mark.parametrize("ordinary_prefix", ["停线后，其", "该工单"])
def test_demo_does_not_resume_an_old_owner_after_an_unbound_reference(
    offline_library: LibraryUsers, ordinary_prefix: str,
) -> None:
    users = offline_library
    upload(
        users, "状态之后的工时.md",
        f"工单 XF-601。关联工单 XF-602 已登记。{ordinary_prefix}复检间隔：12 天。标准工时：27 小时。",
    )
    for code in ("XF-601", "XF-602"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, f"{code} 的标准工时是多少？")
        assert result["citations"] == [] and "27" not in result["answer"]


@pytest.mark.parametrize("declaration", [
    "编号：XG-611 为复核工单，并非本件",
    "编号：XG-611 状态：并非本件",
    "工单 XG-611（复核工单）状态：并非本件",
])
def test_demo_requires_a_declaration_and_its_suffix_to_agree_on_identity(
    offline_library: LibraryUsers, declaration: str,
) -> None:
    users = offline_library
    upload(users, "声明与状态.md", f"{declaration}。复检间隔：12 天。")
    for question in ("XG-611", "XG-611 的复检间隔是多少？"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == [] and "12 天" not in result["answer"] and "XG-611" not in result["answer"]


def test_demo_treats_a_fullwidth_apostrophe_inside_a_word_as_prose(offline_library: LibraryUsers) -> None:
    users = offline_library
    record = upload(users, "全角撇号说明.md", "编号：XH-618。It＇s ready；复检间隔：12 天。")
    result = sync_answer(users.client, users.space_id, users.parent.auth, "XH-618 的复检间隔是多少？")
    assert documents(result) == {record} and "12 天" in result["answer"]


@pytest.mark.parametrize("status", ["并非此工单", "为包装箱型号"])
def test_demo_does_not_turn_an_identity_status_into_number_confirmation(
    offline_library: LibraryUsers, status: str,
) -> None:
    users = offline_library
    upload(users, "编号状态补充.md", f"编号：XJ-801 状态：{status}。复检间隔：12 天。")
    for question in ("XJ-801", "XJ-801 的复检间隔是多少？"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == [] and "12 天" not in result["answer"] and "XJ-801" not in result["answer"]


@pytest.mark.parametrize("evidence", [
    "编号：XK-802 复检间隔：12 天（仅用于本工单）。",
    "编号：XK-802 为复核工单，本工单复检间隔：12 天。",
])
def test_demo_preserves_same_sentence_facts_with_explicit_subject(
    offline_library: LibraryUsers, evidence: str,
) -> None:
    users = offline_library
    record = upload(users, "同句字段与用途说明.md", evidence)
    result = sync_answer(users.client, users.space_id, users.parent.auth, "XK-802 的复检间隔是多少？")
    assert documents(result) == {record} and "12 天" in result["answer"]


@pytest.mark.parametrize("status", ["并非此工单", "为包装箱型号"])
def test_demo_does_not_accept_an_identity_disclaimer_under_compound_heading(
    offline_library: LibraryUsers, status: str,
) -> None:
    users = offline_library
    upload(users, "复查事项附加状态.md", f"复查事项：XM-804 状态：{status}。复检间隔：12 天。")
    for question in ("XM-804", "XM-804 的复检间隔是多少？"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == [] and "12 天" not in result["answer"] and "XM-804" not in result["answer"]


@pytest.mark.parametrize("status", ["（并非本件）", '"并非本件"', "“并非本件”"])
def test_demo_does_not_treat_wrapped_identity_status_as_an_annotation(
    offline_library: LibraryUsers, status: str,
) -> None:
    users = offline_library
    upload(users, "成对标记中的真实状态.md", f"编号：XN-805 状态：{status}。复检间隔：12 天。")
    for question in ("XN-805", "XN-805 的复检间隔是多少？"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == [] and "12 天" not in result["answer"] and "XN-805" not in result["answer"]


@pytest.mark.parametrize(("text", "field", "value"), [
    ("编号：XP-806 保管地点：此工单专用恒温柜。", "保管地点在哪里", "此工单专用恒温柜"),
    ("编号：XP-806 状态：为审核人所确认。复检间隔：12 天。", "复检间隔是多少", "12 天"),
    ("编号：XP-806 为复核工单，本工单复检间隔：12 天（仅作参考，本工单存档）。", "复检间隔是多少", "12 天"),
])
def test_demo_does_not_treat_an_ordinary_field_as_an_identity_disclaimer(
    offline_library: LibraryUsers, text: str, field: str, value: str,
) -> None:
    users = offline_library
    record = upload(users, "已明示归属的普通字段.md", text)
    result = sync_answer(users.client, users.space_id, users.parent.auth, f"XP-806 的{field}？")
    assert documents(result) == {record} and value in result["answer"]


@pytest.mark.parametrize("status", ["并非本件编号", "“并非本件”，保管地点：恒温柜"])
def test_demo_reads_the_first_identity_value_before_following_fields(
    offline_library: LibraryUsers, status: str,
) -> None:
    users = offline_library
    upload(users, "身份状态后还有普通字段.md", f"编号：XQ-809 状态：{status}。复检间隔：12 天。")
    for question in ("XQ-809", "XQ-809 的复检间隔是多少？"):
        result = sync_answer(users.client, users.space_id, users.parent.auth, question)
        assert result["citations"] == [] and "12 天" not in result["answer"] and "XQ-809" not in result["answer"]


def test_demo_keeps_a_reference_in_the_body_of_an_explicit_field(offline_library: LibraryUsers) -> None:
    users = offline_library
    record = upload(users, "直接归档说明.md", "复查事项：XR-810 归档说明：柜内目录参照此工单。")
    result = sync_answer(users.client, users.space_id, users.parent.auth, "XR-810 的归档说明是什么？")
    assert documents(result) == {record} and "柜内目录参照此工单" in result["answer"]


@pytest.mark.parametrize("state", [
    "“并非本件” 保管地点：恒温柜",
    "“并非本件”，保管地点：恒温柜",
    "“并非本件”、保管地点：恒温柜",
    "“并非本件”、 保管地点：恒温柜",
    "“并非本件”、\t保管地点：恒温柜",
    "“并非本件”、　保管地点：恒温柜",
    "“并非本件”、\n保管地点：恒温柜",
    "“并非本件”、\r\n保管地点：恒温柜",
    "并非本件的工单编号",
    "（并非本件的工单编号） 保管地点：恒温柜",
])
def test_demo_rejects_an_explicit_identity_denial_before_other_fields(
    offline_library: LibraryUsers, state: str,
) -> None:
    users = offline_library
    upload(users, "身份否定与相邻字段.md", f"工单 XS-900。编号：XS-901 状态：{state}。复检间隔：12 天。")
    for question in ("XS-901", "XS-901 的复检间隔是多少？", "XS-900 的复检间隔是多少？"):
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=False)
        for result in (synced, streamed):
            assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
            assert result["citations"] == []
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("field", "value"), [
    ("归档说明", "柜内目录参照了此工单编号"),
    ("核对说明", "审核人已核对本工单编号"),
])
def test_demo_quotes_an_ordinary_field_that_discusses_a_number(
    offline_library: LibraryUsers, field: str, value: str,
) -> None:
    users = offline_library
    document = upload(users, "明确归属的说明.md", f"复查事项：XT-902 {field}：{value}。复检间隔：23 天。")
    question = f"XT-902 的{field}是什么？"
    synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    assert synced["answer"] == streamed["answer"]
    for result in (synced, streamed):
        assert value in result["answer"] and "23 天" not in result["answer"]
        assert documents(result) == {document}
        assert_history(users, users.space_id, users.parent.auth, result)
        citation, = result["citations"]
        detail = users.client.get(
            f"{questions(users.space_id)}/{result['id']}/citations/{citation['id']}", headers=users.parent.auth,
        )
        assert detail.status_code == 200
        assert detail.json() == citation


@pytest.mark.parametrize("declaration", [
    "为工单、\n型号。\n复检间隔：12 天。",
    "为工单、\r\n型号。\r\n复检间隔：12 天。",
    "为工单（",
    "为工单.\n或型号。\n复检间隔：12 天。",
    "为工单.\r\n或型号。\r\n复检间隔：12 天。",
])
def test_demo_does_not_confirm_an_incomplete_type_declaration(
    offline_library: LibraryUsers, declaration: str,
) -> None:
    users = offline_library
    upload(users, "未完成的编号类型声明.md", f"工单 XV-910。编号：XV-911 {declaration}")
    for question in ("XV-911", "XV-911 的复检间隔是多少？", "XV-910 的复检间隔是多少？"):
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=False)
        for result in (synced, streamed):
            assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
            assert result["citations"] == []
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize("end", [".\n", ".\r\n"])
def test_demo_keeps_a_complete_type_declaration_before_ascii_sentence_end(
    offline_library: LibraryUsers, end: str,
) -> None:
    users = offline_library
    document = upload(users, "主体声明和独立字段.md", f"编号：ZA-101 为工单{end}复检间隔：12 天。")
    for question, value in (("ZA-101", "ZA-101"), ("ZA-101 的复检间隔是多少？", "12 天")):
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ))
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            assert documents(result) == {document} and value in result["answer"]
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("caption", "owner"), [
    ("编号：ZA-101 为工单.", "ZA-101"),
    ("编号：ZA-101 为工单（", None),
    ("编号：ZA-101 为工单.\n或型号。", None),
    ("工单 ZA-101. ZA-102 为工单或型号。", None),
    ("工单 ZA-101 标准工时：11 小时. ZA-102 为工单或型号。", None),
    ("工单 ZA-101.ZA-102 为工单。", None),
    ("归档：已完成，工单 ZA-101.ZA-102 为工单。", None),
    ("工单（ZA-101.ZA-102）为工单。", "ZA-101.ZA-102"),
    ("复核附件。", "ZA-102"),
])
def test_demo_does_not_use_a_formal_title_to_override_the_body(caption: str, owner: str | None) -> None:
    config = ModelConfig(base_url="http://127.0.0.1", model_name="synthetic")
    stamp = qa_index.Stamp(1, "v1", 1)
    title = "ZA-102 复检记录.pdf"
    bbox = (0.0, 0.0, 1.0, 1.0)
    subject = qa_material.Source(1, bbox, caption)
    approved = qa_material.Source(2, bbox, "复检间隔：12 天。", evidence_id=36)
    matches = [
        qa_index.Match(qa_material.Material(1, title, (subject,)), stamp),
        qa_index.Match(qa_material.Material(1, title, (approved,)), stamp),
    ]
    for code in ("ZA-101", "ZA-102", "ZA-101.ZA-102"):
        prepared = qa_router.Prepared(config, f"{code} 的复检间隔是多少？", None, None, matches=matches)
        facts = list(qa_router._local_evidence(prepared))
        if code == owner:
            assert [(number, sources) for number, _, _, sources in facts] == [(2, (approved,))]
            assert "12 天" in facts[0][1]
        else:
            assert facts == []


def test_demo_keeps_an_english_abbreviation_in_an_explicit_field(offline_library: LibraryUsers) -> None:
    users = offline_library
    document = upload(users, "带缩写的交付地点.md", "工单 ZA-103。交付地点：No. 5 仓库。")
    question = "ZA-103 的交付地点在哪里？"
    synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    assert synced["answer"] == streamed["answer"]
    for result in (synced, streamed):
        assert "No. 5 仓库" in result["answer"] and documents(result) == {document}
        assert "No. 5 仓库" in result["citations"][0]["excerpt"]
        assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("first", "gap", "second"), [
    ("编号：ZA-101 为工单", "", "编号：ZA-102 为工单"),
    ("编号：ZA-101 为工单", " ", "编号：ZA-102 为工单"),
    ("编号：ZA-101 为工单", "", "工单 ZA-102"),
    ("编号：ZA-101 为工单", " ", "工单 ZA-102"),
    ("编号：ZA-101 为工单，核对说明：仅供参考", " ", "工单 ZA-102"),
    ("ZA-101 为工单", " ", "工单 ZA-102"),
])
def test_demo_separates_explicit_number_declarations_across_an_inline_period(
    offline_library: LibraryUsers, first: str, gap: str, second: str,
) -> None:
    users = offline_library
    document = upload(users, "相邻的两个主体声明.md", f"{first}.{gap}{second}。复检间隔：12 天。")
    for question, expected in (
        ("ZA-101", "ZA-101"),
        ("ZA-102", "ZA-102"),
        ("ZA-101 的复检间隔是多少？", None),
        ("ZA-102 的复检间隔是多少？", "12 天"),
    ):
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=expected is not None)
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            if expected is None:
                assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
                assert result["citations"] == []
            else:
                assert expected in result["answer"] and documents(result) == {document}
            assert_history(users, users.space_id, users.parent.auth, result)


def test_demo_keeps_an_abbreviated_reference_inside_its_own_field(offline_library: LibraryUsers) -> None:
    users = offline_library
    document = upload(
        users, "保留编号引用的字段.md", "工单 ZA-101。归档说明：参照示例 e.g. 工单 ZA-102。复检间隔：12 天。",
    )
    for question, expected in (
        ("ZA-101 的归档说明是什么？", "参照示例 e.g. 工单 ZA-102"),
        ("ZA-101 的复检间隔是多少？", "12 天"),
        ("ZA-102", None),
        ("ZA-102 的复检间隔是多少？", None),
    ):
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=expected is not None)
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            if expected is None:
                assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
                assert result["citations"] == []
            else:
                assert expected in result["answer"] and documents(result) == {document}
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("evidence", "queries"), [
    (
        "工单 ZB-201. ZB-202 为型号。复检间隔：12 天。",
        (("ZB-201 的复检间隔是多少？", None), ("ZB-202 的复检间隔是多少？", None)),
    ),
    (
        "工单 ZB-201. 编号：ZB-202 为型号。复检间隔：12 天。",
        (("ZB-201 的复检间隔是多少？", None), ("ZB-202 的复检间隔是多少？", None)),
    ),
    (
        "工单 ZB-201B. 工单 ZB-202。复检间隔：12 天。",
        (("ZB-201B", "ZB-201B"), ("ZB-202 的复检间隔是多少？", "12 天")),
    ),
    (
        "工单 ZB-201. ZB-202 为工单。复检间隔：12 天。",
        (("ZB-201 的复检间隔是多少？", None), ("ZB-202 的复检间隔是多少？", "12 天")),
    ),
])
def test_demo_only_splits_on_a_verified_record_type_and_keeps_labeled_codes(
    offline_library: LibraryUsers, evidence: str, queries: tuple[tuple[str, str | None], ...],
) -> None:
    users = offline_library
    document = upload(users, "主体边界与值类型.md", evidence)
    for question, expected in queries:
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=expected is not None)
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            if expected is None:
                assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
                assert result["citations"] == []
            else:
                assert expected in result["answer"] and documents(result) == {document}
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("evidence", "queries"), [
    (
        "工单 QA-101 复检间隔：11 天. QA-102 为工单或型号。复检间隔：12 天。",
        (("QA-101 的复检间隔是多少？", "11 天"), ("QA-102 的复检间隔是多少？", None)),
    ),
    (
        "工单 QA-101. QA-102 为型号。",
        (("QA-101", "QA-101"), ("QA-102", None)),
    ),
    (
        "工单 QA-101 归档说明：仅供参考. QA-102 为工单或型号。复检间隔：12 天。",
        (("QA-101 的归档说明是什么？", "仅供参考"), ("QA-101 的复检间隔是多少？", None)),
    ),
])
def test_demo_retains_verified_facts_before_an_unproven_declaration(
    offline_library: LibraryUsers, evidence: str, queries: tuple[tuple[str, str | None], ...],
) -> None:
    users = offline_library
    document = upload(users, "明确工单与不明声明.md", evidence)
    for question, expected in queries:
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=expected is not None)
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            assert "12 天" not in result["answer"]
            if expected is None:
                assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
                assert result["citations"] == []
            else:
                assert expected in result["answer"] and documents(result) == {document}
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("field", "text", "value"), [
    ("额定电流", "1.5A 为上限", "1.5A"),
    ("固件版本", "v1.2b 为正式版本", "v1.2b"),
])
def test_demo_keeps_periods_inside_field_values(
    offline_library: LibraryUsers, field: str, text: str, value: str,
) -> None:
    users = offline_library
    document = upload(users, "含点号的原文值.md", f"工单 QC-101 {field}：{text}。")
    question = f"QC-101 的{field}是什么？"
    synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    assert synced["answer"] == streamed["answer"]
    for result in (synced, streamed):
        assert value in result["answer"] and documents(result) == {document}
        assert value in result["citations"][0]["excerpt"]
        assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize(("declaration", "independent"), [
    ("工单 ZB-201.ZB-202 为工单。复检间隔：12 天。", ()),
    (
        "工单 ZB-201.ZB-202 为工单. ZB-294 为工单。复检间隔：15 天。",
        (("ZB-294 的复检间隔是多少？", "15 天"),),
    ),
    ("归档：已完成，工单 ZB-201.ZB-202 为工单。复检间隔：12 天。", ()),
])
def test_demo_does_not_choose_between_two_readings_of_a_dotted_declaration(
    offline_library: LibraryUsers, declaration: str, independent: tuple[tuple[str, str], ...],
) -> None:
    users = offline_library
    document = upload(
        users, "不明确的点号与两侧独立证据.md",
        "编号：ZB-200 为工单。保管地点：北区。\n\n"
        f"{declaration}\n\n"
        "编号：ZB-203 为工单。复检间隔：13 天。",
    )
    codes = ("ZB-201", "ZB-202", "ZB-201.ZB-202")
    questions_and_values: list[tuple[str, str | None]] = [(code, None) for code in codes]
    questions_and_values.extend((f"{code} 的复检间隔是多少？", None) for code in (*codes, "ZB-200"))
    questions_and_values.extend([
        ("ZB-200 的保管地点在哪里？", "北区"),
        ("ZB-203 的复检间隔是多少？", "13 天"),
        *independent,
    ])
    for question, expected in questions_and_values:
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=expected is not None)
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            assert "12 天" not in result["answer"]
            if expected is None:
                assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
                assert result["citations"] == []
            else:
                assert expected in result["answer"] and documents(result) == {document}
            assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize("declaration", [
    "工单 ZC-301.ZC-302。",
    "工单（ZC-301.ZC-302）为工单。",
    "ZC-301.ZC-302 为工单。",
])
def test_demo_preserves_a_dotted_number_when_its_declaration_is_clear(
    offline_library: LibraryUsers, declaration: str,
) -> None:
    users = offline_library
    document = upload(users, "已明确的带点单号.md", declaration + "复检间隔：14 天。")
    question = "ZC-301.ZC-302 的复检间隔是多少？"
    synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
    streamed = stream_answer(users.client.post(
        questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
    ))
    assert synced["answer"] == streamed["answer"]
    for result in (synced, streamed):
        assert "14 天" in result["answer"] and documents(result) == {document}
        assert_history(users, users.space_id, users.parent.auth, result)


@pytest.mark.parametrize("reference", ["BB-202", "BB-202A"])
def test_demo_keeps_the_boundary_after_a_comma_separated_reference(
    offline_library: LibraryUsers, reference: str,
) -> None:
    users = offline_library
    document = upload(
        users, "参考编号后的明确工单.md",
        f"工单 AA-101 为工单，参考 {reference}. 工单 CC-303。复检间隔：15 天。",
    )
    for question, expected in (
        ("AA-101", "AA-101"),
        ("AA-101 的复检间隔是多少？", None),
        (reference, None),
        ("CC-303 的复检间隔是多少？", "15 天"),
    ):
        synced = sync_answer(users.client, users.space_id, users.parent.auth, question)
        streamed = stream_answer(users.client.post(
            questions(users.space_id, True), headers=users.parent.auth, json={"question": question},
        ), require_delta=expected is not None)
        assert synced["answer"] == streamed["answer"]
        for result in (synced, streamed):
            if expected is None:
                assert result["answer"] == "当前空间没有可用于回答这个问题的资料。"
                assert result["citations"] == []
            else:
                assert expected in result["answer"] and documents(result) == {document}
            assert_history(users, users.space_id, users.parent.auth, result)
