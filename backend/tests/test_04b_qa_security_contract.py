"""Spec-04b #34 AC-03，只经公开入口验收问答与认证安全。"""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from secrets import token_urlsafe
from time import monotonic
from typing import cast

import httpx
import httpx2
import pytest
import qa_security_04b_support as model_support
from fastapi import FastAPI
from fastapi.testclient import TestClient
from knowledge_qa_support import (
    citation_url,
    qa_database,
    question_url,
    recognized,
    upload_original,
)
from qa_security_04b_support import ANSWER, LESS_SIMILAR, UNRELATED, Model04b
from test_document_review_contract import (
    PDF,
    PageRecognition,
    ReviewCase,
    correction,
    decide,
    formal,
    review_items,
)
from test_knowledge_library_contract import (
    ORIGINAL,
    SPACES,
    Library,
    LibraryUsers,
    Member,
    create_space,
    document_url,
    library_users,
    member,
    user_access,
)
from test_system_04a_security_contract import LOGIN, LOGOUT, ME, mcp_status
from test_system_contract import (
    API,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    USERS,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    create_department,
    create_role,
    create_workspace,
    headers,
    login,
    mcp_token_payload,
    role_payload,
    serialized,
)
from test_system_contract import (
    assert_status as assert_httpx_status,
)

from app.main import create_app
from tests import test_mcp_enterprise_contract as enterprise

model_04b = model_support.model_04b
case = enterprise.case
local_model = enterprise.local_model

ALLOWED = "A34BLUE"
RESTRICTED = "A34LOCK"
OTHER_SPACE = "A34AWAY"
OTHER_WORKSPACE = "A34SITE"
UNCITED = "回复中未使用任何可核实的引用标号。"
STALE = "已失效材料的合成答复。"


type PublicResponse = httpx.Response | httpx2.Response


def assert_status(response: PublicResponse, *expected: int) -> None:
    # Starlette 的两种 HTTPX 客户端响应共享该断言所读取的公开属性。
    assert_httpx_status(cast(httpx.Response, response), *expected)


@pytest.fixture
def library_04b(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    model_04b: Model04b,
) -> Iterator[Library]:
    mode = getattr(request, "param", None)
    database = qa_database() if mode == "postgresql" else nullcontext()
    if mode == "mock":
        monkeypatch.setenv("LLM_MOCK_MODE", "true")
    with database as database_url:
        if database_url is not None:
            monkeypatch.setenv("DATABASE_URL", database_url)
        with open_client() as client:
            token = admin_token(client, isolated_env)
            workspace = create_workspace(client, token, "qa-04b", "问答安全合成工厂")
            yield client, token, workspace["id"]


def questions(space: ObjectId, stream: bool = False) -> str:
    path = f"{SPACES}/{space}/questions"
    return f"{path}/stream" if stream else path


def sync_answer(
    client: TestClient,
    space: ObjectId,
    auth: dict[str, str],
    question: str,
) -> JsonObject:
    response = client.post(questions(space), headers=auth, json={"question": question})
    assert_status(response, 201)
    return response.json()


def stream_events(response: PublicResponse) -> list[tuple[str, JsonObject]]:
    assert_status(response, 200)
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in response.text.replace("\r\n", "\n").strip().split("\n\n"):
        fields = block.splitlines()
        kind = next((line[6:].lstrip() for line in fields if line.startswith("event:")), "")
        data = "\n".join(line[5:].lstrip() for line in fields if line.startswith("data:"))
        if data:
            assert kind in {"delta", "done", "error"}
            value = json.loads(data)
            assert isinstance(value, dict)
            events.append((kind, value))
    assert events, "收到空的事件流"
    return events


def stream_answer(response: PublicResponse, *, require_delta: bool = True) -> JsonObject:
    events = stream_events(response)
    assert events[-1][0] == "done"
    assert all(kind == "delta" and isinstance(event["text"], str) for kind, event in events[:-1])
    if require_delta:
        assert any(event["text"].strip() for _, event in events[:-1])
    return events[-1][1]


def reject_stream(response: PublicResponse, *statuses: int) -> None:
    if response.status_code == 200:
        events = stream_events(response)
        assert events[-1][0] == "error"
        assert all(kind == "delta" for kind, _ in events[:-1])
    else:
        assert_status(response, *statuses)


def assert_history(
    users: LibraryUsers,
    space: ObjectId,
    auth: dict[str, str],
    record: JsonObject,
) -> None:
    detail = users.client.get(question_url(space, record), headers=auth)
    assert_status(detail, 200)
    assert detail.json() == record


def upload_handover(
    users: LibraryUsers,
    marker: str,
    *,
    space: ObjectId | None = None,
    only_child: bool = False,
) -> ObjectId:
    assert len(marker) == len("HN-2407")
    acl = (
        {"scope_type": "USER", "user_grants": [user_access(users.child)]}
        if only_child
        else {"scope_type": "COMPANY"}
    )
    document = upload_original(
        users.client,
        users.admin,
        space if space is not None else users.space_id,
        "设备交接单.pdf",
        ORIGINAL.replace(b"HN-2407", marker.encode("ascii")),
        **acl,
    )
    reader = users.child if only_child else users.parent
    assert marker in serialized(recognized(users.client, reader.auth, document))
    return document


def assert_citation(
    users: LibraryUsers,
    space: ObjectId,
    record: JsonObject,
    document: ObjectId,
    marker: str,
) -> None:
    assert "[1]" in record["answer"]
    assert record["citations"], "获准的显式引用须可回读原文"
    assert {item["document_id"] for item in record["citations"]} == {document}
    link = citation_url(space, record, record["citations"][0])
    response = users.client.get(link, headers=users.parent.auth)
    assert_status(response, 200)
    source = response.json()
    assert marker in source["excerpt"] and source["page_no"] == 1
    assert source["preview_url"] == document_url(document, "preview?page=1")
    assert_status(users.client.get(source["preview_url"], headers=users.parent.auth), 200)


@pytest.mark.parametrize(
    ("library_04b", "extra_denied"),
    [
        pytest.param("sqlite", 0, id="sqlite"),
        pytest.param("postgresql", 11, marks=pytest.mark.slow, id="postgresql"),
    ],
    indirect=["library_04b"],
)
def test_ac03_sync_query_sends_only_currently_readable_material(
    library_04b: Library,
    model_04b: Model04b,
    extra_denied: int,
) -> None:
    users = library_users(library_04b, frozenset({"parent", "child"}))
    own_marker = LESS_SIMILAR if extra_denied else ALLOWED
    own = upload_handover(users, own_marker)
    restricted = upload_handover(users, RESTRICTED, only_child=True)
    # PG 中更相似的受限候选超过 10 条，不能挤掉当前账号可读的候选。
    more_restricted = [f"A34R{i:03d}" for i in range(extra_denied)]
    for marker in more_restricted:
        upload_handover(users, marker, only_child=True)
    other = create_space(users.client, users.admin, "维修班交接", [users.parent])
    other_document = upload_handover(users, OTHER_SPACE, space=other)

    # 先证明受限材料和另一空间材料均可由适当身份检索。
    child = sync_answer(users.client, users.space_id, users.child.auth, "设备交接编号是什么？")
    assert any(marker in model_04b.prompts[-1] for marker in (RESTRICTED, *more_restricted))
    assert_status(users.client.get(document_url(restricted), headers=users.child.auth), 200)
    assert_status(
        users.client.get(question_url(users.space_id, child), headers=users.child.auth), 200
    )
    other_reply = sync_answer(users.client, other, users.parent.auth, "设备交接编号是什么？")
    assert OTHER_SPACE in model_04b.prompts[-1]
    assert_citation(users, other, other_reply, other_document, OTHER_SPACE)

    prior = len(model_04b.prompts)
    record = sync_answer(
        users.client, users.space_id, users.parent.auth, "设备交接单的编号是什么？"
    )
    prompts = model_04b.prompts[prior:]
    assert prompts and own_marker in "".join(prompts)
    forbidden = (RESTRICTED, OTHER_SPACE, *more_restricted)
    assert all(marker not in prompt for prompt in prompts for marker in forbidden)
    assert all(marker not in serialized(record) for marker in forbidden)
    assert_citation(users, users.space_id, record, own, own_marker)
    assert_history(users, users.space_id, users.parent.auth, record)

    for url in (
        question_url(users.space_id, record),
        citation_url(users.space_id, record, record["citations"][0]),
    ):
        denied = users.client.get(url, headers=users.child.auth)
        assert_status(denied, 403, 404)
        assert own_marker not in denied.text


@pytest.mark.parametrize(
    ("scenario", "stream"),
    [
        ("unreferenced", False),
        ("unknown-index", False),
        ("unrelated", False),
        ("unrelated", True),
    ],
    ids=["unreferenced", "unknown-index", "unrelated-sync", "unrelated-sse"],
)
def test_ac03_never_saves_unreferenced_or_irrelevant_citations(
    library_04b: Library,
    model_04b: Model04b,
    scenario: str,
    stream: bool,
) -> None:
    users = library_users(library_04b, frozenset({"parent"}))
    own = upload_handover(users, ALLOWED)
    query = "请按设备交接单说明交接编号。"
    reference = sync_answer(users.client, users.space_id, users.parent.auth, query)
    assert_citation(users, users.space_id, reference, own, ALLOWED)
    model_04b.answer = UNCITED if scenario != "unknown-index" else "资料内容有待核实。[99]"
    response = users.client.post(
        questions(users.space_id, stream),
        headers=users.parent.auth,
        json={"question": UNRELATED if scenario == "unrelated" else query},
    )
    if stream:
        record = stream_answer(response, require_delta=False)
    else:
        assert_status(response, 201)
        record = response.json()
    assert record["citations"] == [], f"应为 0 条引用，实为 {len(record['citations'])}"
    if scenario == "unrelated":
        assert record["answer"] != UNCITED
        assert any(word in record["answer"] for word in ("没有", "未找到", "不能", "无法", "不足"))
        assert ALLOWED not in serialized(record)
    assert_history(users, users.space_id, users.parent.auth, record)


@pytest.mark.parametrize("library_04b", ["mock"], indirect=True)
def test_ac03_offline_demo_respects_document_grants(library_04b: Library) -> None:
    users = library_users(library_04b, frozenset({"parent", "child"}))
    document = upload_handover(users, RESTRICTED, only_child=True)
    query = "请核对设备交接单里的交接编号。"
    refused = sync_answer(users.client, users.space_id, users.parent.auth, query)
    assert refused["citations"] == [] and RESTRICTED not in serialized(refused)
    allowed = sync_answer(users.client, users.space_id, users.child.auth, query)
    assert allowed["citations"]
    assert {item["document_id"] for item in allowed["citations"]} == {document}
    assert any(RESTRICTED in item["excerpt"] for item in allowed["citations"])
    assert_history(users, users.space_id, users.child.auth, allowed)


@pytest.mark.parametrize("stream", [False, True], ids=["sync", "sse"])
def test_ac03_entry_checks_identity_operation_space_and_workspace(
    library_04b: Library,
    model_04b: Model04b,
    stream: bool,
) -> None:
    users = library_users(library_04b, frozenset({"parent", "outside_space", "no_operation"}))
    client, root_token, _ = library_04b
    other_workspace = create_workspace(client, root_token, "qa-04b-b", "问答异工作空间")["id"]
    other_admin = headers(root_token, other_workspace)
    other_dept = create_department(client, other_admin, "异工作空间车间")["id"]
    other_role = create_role(
        client,
        other_admin,
        role_payload("ALL", permissions=["knowledge:read"]),
    )["id"]
    other_reader = member(
        client, other_workspace, other_admin, "qa04b_other", other_dept, other_role
    )
    foreign_space = create_space(client, other_admin, "异工作空间资料", [other_reader])
    foreign_doc = upload_original(
        client,
        other_admin,
        foreign_space,
        "车间交接.pdf",
        ORIGINAL.replace(b"HN-2407", OTHER_WORKSPACE.encode("ascii")),
        scope_type="COMPANY",
    )
    assert OTHER_WORKSPACE in serialized(recognized(client, other_reader.auth, foreign_doc))
    foreign_reply = sync_answer(client, foreign_space, other_reader.auth, "设备交接编号是什么？")
    assert foreign_reply["citations"] and OTHER_WORKSPACE in model_04b.prompts[-1]
    issued = client.post(MCP_TOKENS, headers=users.admin, json=mcp_token_payload(users.parent.id))
    assert_status(issued, 201)
    mcp = headers(issued.json()["plain_token"], users.workspace_id)
    assert_status(client.get(ME, headers=mcp), 200)

    before = len(model_04b.prompts)
    for space, actor, expected in (
        (users.space_id, {}, (401,)),
        (users.space_id, users.no_operation.auth, (403,)),
        (users.space_id, users.outside_space.auth, (403, 404)),
        (foreign_space, users.parent.auth, (403, 404)),
        (foreign_space, users.parent.auth | {"X-Workspace-Id": str(other_workspace)}, (403,)),
        (users.space_id, mcp, (403,)),
    ):
        denied = client.post(
            questions(space, stream),
            headers=actor,
            json={"question": "设备交接编号是什么？"},
        )
        assert_status(denied, *expected)
        assert OTHER_WORKSPACE not in denied.text
    assert len(model_04b.prompts) == before
    assert client.get(questions(users.space_id), headers=users.parent.auth).json() == []


def test_ac03_sse_checks_parent_owner_space_and_current_source_grant(
    library_04b: Library,
    model_04b: Model04b,
) -> None:
    users = library_users(library_04b, frozenset({"parent", "child"}))
    client, space, reader = users.client, users.space_id, users.parent
    document = upload_handover(users, ALLOWED)
    # 先证明每个父问题来自公开入口并真实保存。
    model_04b.answer = "合成父答复标记 PARENT34BLUE。[1]"
    own = sync_answer(client, space, reader.auth, "请核对设备交接单。")
    assert_citation(users, space, own, document, ALLOWED)
    model_04b.answer = "其他员工的父答复标记 PARENT34USER。[1]"
    colleague = sync_answer(client, space, users.child.auth, "请核对设备交接的同一材料。")
    second_space = create_space(client, users.admin, "不同交接空间", [reader])
    upload_handover(users, OTHER_SPACE, space=second_space)
    model_04b.answer = "其他空间的父答复标记 PARENT34SPACE。[1]"
    elsewhere = sync_answer(client, second_space, reader.auth, "请核对另一空间的交接编号。")
    assert elsewhere["citations"] and colleague["citations"]

    followup = {"question": "刚才提到的编号再确认一下。"}
    model_04b.answer = ANSWER
    streamed = stream_answer(
        client.post(
            questions(space, True),
            headers=reader.auth,
            json=followup | {"parent_question_id": own["id"]},
        )
    )
    assert streamed["question"] == followup["question"]
    assert_citation(users, space, streamed, document, ALLOWED)
    assert_history(users, space, reader.auth, streamed)

    before = len(model_04b.prompts)
    for parent, marker in ((colleague, "PARENT34USER"), (elsewhere, "PARENT34SPACE")):
        rejected = client.post(
            questions(space, True),
            headers=reader.auth,
            json=followup | {"parent_question_id": parent["id"]},
        )
        reject_stream(rejected, 403, 404)
        assert marker not in rejected.text and OTHER_SPACE not in rejected.text
    assert len(model_04b.prompts) == before

    acl = document_url(document, "acl")
    assert_status(
        client.put(
            acl,
            headers=users.admin,
            json={"scope_type": "USER", "user_grants": [user_access(users.child)]},
        ),
        204,
    )
    rejected = client.post(
        questions(space, True),
        headers=reader.auth,
        json=followup | {"parent_question_id": own["id"]},
    )
    reject_stream(rejected, 403, 404, 409)
    assert "PARENT34BLUE" not in rejected.text and ALLOWED not in rejected.text
    assert len(model_04b.prompts) == before
    assert_status(client.put(acl, headers=users.admin, json={"scope_type": "COMPANY"}), 204)
    history = client.get(questions(space), headers=reader.auth)
    assert_status(history, 200)
    assert {item["id"] for item in history.json()} == {own["id"], streamed["id"]}


@pytest.mark.parametrize(
    ("change", "stream"),
    [
        ("acl", False),
        ("acl", True),
        ("correction", False),
        ("correction", True),
    ],
    ids=["acl-sync", "acl-sse", "correction-sync", "correction-sse"],
)
def test_ac03_discards_generated_reply_after_material_changes_before_commit(
    library_04b: Library,
    model_04b: Model04b,
    change: str,
    stream: bool,
) -> None:
    users = library_users(library_04b, frozenset({"parent", "child"}))
    client, reader, space = users.client, users.parent, users.space_id
    query, source_marker = "请确认设备交接编号。", ALLOWED
    review = None
    if change == "correction":
        original = PDF.read_bytes()
        provider = PageRecognition(original)
        assert isinstance(client.app, FastAPI)
        client.app.state.ocr_provider = provider
        reviewer = Member(users.admin_id, "合成复核员", users.admin)
        document = upload_original(
            client,
            users.admin,
            space,
            "设备合同.pdf",
            original,
            scope_type="USER",
            user_grants=[user_access(reviewer), user_access(reader)],
        )
        review = ReviewCase(
            client,
            users.admin,
            space,
            document,
            reviewer,
            reviewer,
            reader,
            users.outside_space,
            provider,
        )
        recognized(client, reader.auth, document)
        assert int(formal(review)["contract_total"]["value"]) == 780000
        query, source_marker = "这份设备合同的总金额和预付款是多少？", "780000"
    else:
        document = upload_handover(users, ALLOWED)
    warmup = sync_answer(client, space, reader.auth, query)
    assert warmup["citations"] and source_marker in model_04b.prompts[-1]
    model_04b.answer = f"{STALE}{source_marker}[1]"
    model_04b.pause = True
    acl = document_url(document, "acl")
    with ThreadPoolExecutor(max_workers=1) as worker:
        deadline = monotonic() + 10
        future = worker.submit(
            client.post,
            questions(space, stream),
            headers=reader.auth,
            json={"question": f"另请复核：{query}"},
        )
        try:
            # 未实现的 SSE 可直接返回 HTTP 错误。只在模型收到正文后改动真实材料。
            while not model_04b.received.wait(0.05) and not future.done():
                if monotonic() >= deadline:
                    pytest.fail("本次请求未进入可控的外部模型响应窗口")
            if future.done():
                assert_status(future.result(), 200 if stream else 201)
                pytest.fail("问答在外部模型收到正文前已提前结束")
            assert source_marker in model_04b.prompts[-1]
            if review is not None:
                assert_status(decide(review, correction(review_items(review))), 204)
                assert int(formal(review)["contract_total"]["value"]) == 180000
            else:
                assert_status(
                    client.put(
                        acl,
                        headers=users.admin,
                        json={"scope_type": "USER", "user_grants": [user_access(users.child)]},
                    ),
                    204,
                )
                assert_status(
                    client.get(document_url(document, "preview"), headers=reader.auth), 403, 404
                )
        finally:
            model_04b.resume.set()
        response = future.result(timeout=15)

    if stream:
        reject_stream(response, 403, 404, 409)
    else:
        assert_status(response, 403, 404, 409)
    assert STALE not in response.text and source_marker not in response.text
    if review is None:
        # 恢复可见性以揭露写入后被 ACL 隐藏的旧问答，避免以空列表误判未落库。
        assert_status(client.put(acl, headers=users.admin, json={"scope_type": "COMPANY"}), 204)
    history = client.get(questions(space), headers=reader.auth)
    assert_status(history, 200)
    assert [item["id"] for item in history.json()] == [warmup["id"]]


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac03_logout_revokes_only_this_web_session_and_preserves_mcp(case: enterprise.Case) -> None:
    enterprise.ready_green(case)
    client, employee = case.client, case.users["ALL"]
    second = employee.sign_in(client)
    if employee.auth == second:
        pytest.fail("两次独立登录应提供可独立吊销的会话凭据", pytrace=False)
    _, token = enterprise.issue(case, "ALL")
    with (
        enterprise.serve_http() as origin,
        httpx.Client(base_url=origin, trust_env=False, timeout=5) as protocol,
    ):
        assert_status(client.get(ME, headers=employee.auth), 200)
        assert_status(client.get(ME, headers=second), 200)
        assert mcp_status(protocol, token, case.workspace) == 200
        assert mcp_status(protocol, token, case.other_workspace) in {401, 403}
        assert_status(client.post(LOGOUT, headers=second), 204)
        observed = (
            client.get(ME, headers=second).status_code,
            client.get(ME, headers=employee.auth).status_code,
            mcp_status(protocol, token, case.workspace),
        )
        # 已授予的令牌仍受手动撤销、停用、强踢和改密约束。
        revoked_id, revoked_token = enterprise.issue(case, "ALL")
        assert mcp_status(protocol, revoked_token, case.workspace) == 200
        assert_status(client.post(f"{MCP_TOKENS}/{revoked_id}/revoke", headers=case.admin), 204)
        started = monotonic()
        assert mcp_status(protocol, revoked_token, case.workspace) in {401, 403}
        assert monotonic() - started <= 1
        for action, role in (
            ("disable", "SELF_ONLY"),
            ("kick", "DEPT_AND_CHILD"),
            ("change-password", "CUSTOM_DEPT"),
        ):
            _, affected_token = enterprise.issue(case, role)
            assert mcp_status(protocol, affected_token, case.workspace) == 200
            target = case.users[role]
            if action == "change-password":
                changed = client.post(
                    f"{API}/auth/change-password",
                    headers=target.auth,
                    json={
                        "old_password": EMPLOYEE_PASSWORD,
                        "new_password": "T4!" + token_urlsafe(24),
                    },
                )
            else:
                changed = client.post(f"{USERS}/{target.id}/{action}", headers=case.admin)
            assert_status(changed, 204)
            started = monotonic()
            assert mcp_status(protocol, affected_token, case.workspace) in {401, 403}, action
            assert monotonic() - started <= 1, action
    assert observed == (401, 200, 200), "依次为已退出 Web、另一 Web、原企业 MCP 的状态码"


@pytest.mark.parametrize("trusted", [False, True], ids=["direct", "trusted-proxy"])
def test_ac03_login_limit_uses_first_untrusted_hop(
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    trusted: bool,
) -> None:
    # 设置低阈值并保留生产密码校验；每次用不同账号，仅观察 IP 桶。
    monkeypatch.setenv("LOGIN_IP_LIMIT", "2")
    monkeypatch.setenv("LOGIN_LOCK_BASE_SECONDS", "30")
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", '["192.0.2.0/24"]')
    peer = "192.0.2.51" if trusted else "203.0.113.51"
    with TestClient(create_app(), client=(peer, 45000)) as client:
        username = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
        password = isolated_env["BOOTSTRAP_FDE_ADMIN_PASSWORD"]
        assert login(client, username, password)["must_change_password"]
        wrong = token_urlsafe(32)

        def attempt(account: str, secret: str, xff: str) -> PublicResponse:
            return client.post(
                LOGIN,
                headers={"X-Forwarded-For": xff},
                json={
                    "username": account,
                    "password": secret,
                },
            )

        for index in (1, 2):
            assert_status(
                attempt(
                    f"qa04b_unknown_{index}",
                    wrong,
                    f"198.51.100.{index}, 203.0.113.61, 192.0.2.50",
                ),
                401,
            )
        same = attempt(username, password, "198.51.100.3, 203.0.113.61, 192.0.2.50")
        assert_status(same, 429)
        assert same.headers["retry-after"].isdigit()
        other = attempt(username, password, "198.51.100.4, 203.0.113.62, 192.0.2.50")
        assert_status(other, 200 if trusted else 429)


def test_ac03_invalid_forwarded_chain_falls_back_to_peer(
    isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOGIN_IP_LIMIT", "2")
    monkeypatch.setenv("LOGIN_LOCK_BASE_SECONDS", "30")
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", '["192.0.2.0/24"]')
    with TestClient(create_app(), client=("192.0.2.51", 45000)) as client:
        wrong = token_urlsafe(32)
        for index in (1, 2):
            reply = client.post(
                LOGIN,
                headers={"X-Forwarded-For": f"198.51.100.{index}, invalid"},
                json={
                    "username": f"qa04b_malformed_{index}",
                    "password": wrong,
                },
            )
            assert_status(reply, 401)
        blocked = client.post(
            LOGIN,
            json={
                "username": isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"],
                "password": isolated_env["BOOTSTRAP_FDE_ADMIN_PASSWORD"],
            },
        )
        assert_status(blocked, 429)
