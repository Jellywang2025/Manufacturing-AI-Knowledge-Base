"""用同编号不同事实验证本地问答只引用能作答的已授权证据。"""

from collections.abc import Iterator

import pytest

from tests.knowledge_qa_support import recognized, upload_original
from tests.test_04b_qa_security_contract import questions, stream_answer, sync_answer
from tests.test_knowledge_library_contract import LibraryUsers, library_users, provision_library, user_access
from tests.test_system_contract import JsonObject, ObjectId, OpenClient


@pytest.fixture
def offline_library(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[LibraryUsers]:
    monkeypatch.setenv("LLM_MOCK_MODE", "true")
    with open_client() as client:
        token, workspace = provision_library(client, isolated_env)
        yield library_users((client, token, workspace), frozenset({"parent", "child"}))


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
    interval = upload(users, "巡检.md", "MT-7184 复检间隔：每隔 46 天。[1]")
    upload(users, "邻号巡检.md", "MT-7185 校准偏差：9.99 毫米。复检间隔：每隔 99 天。")
    query = "MT-7184 的校准偏差是多少？复检间隔多少天？"

    for streaming in (False, True):
        if streaming:
            result = stream_answer(users.client.post(
                questions(users.space_id, True), headers=users.parent.auth, json={"question": query},
            ))
        else:
            result = sync_answer(users.client, users.space_id, users.parent.auth, query)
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


def test_demo_refuses_an_inaccessible_fact_despite_a_shared_code(offline_library: LibraryUsers) -> None:
    users = offline_library
    visible = upload(users, "装卸.md", "SD-3852 卸车月台：北区七号。")
    hidden = upload(users, "保管.md", "SD-3852 样本保管地点：独立恒温柜。", restricted=True)
    upload(users, "另一批记录.md", "SD-3853 样本保管地点：中心档案室。")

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
    assert documents(lookup) == {visible} and "SD-3852" in lookup["answer"]
    assert documents(short) == {visible} and "北区七号" in short["answer"]
