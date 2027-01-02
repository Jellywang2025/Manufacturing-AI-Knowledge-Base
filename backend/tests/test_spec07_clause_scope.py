"""AC-02 合同原文只读，独立经营步骤按原权限另存。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from json import dumps
from pathlib import Path

import anyio
import httpx
import pytest
from httpx2 import Response
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from starlette.types import ASGIApp, Message, Scope

from app.modules.exploration.models import AssetEvent, ExplorationAsset
from tests import test_spec07_deferred as deferred
from tests.test_mcp_enterprise_contract import SSE, result_data
from tests.test_spec07_contract_scope import (
    ASSETS,
    CONFIRM,
    DOCUMENTS,
    GUIDES,
    evidence,
    is_original_hit,
    query,
    source_form,
)
from tests.test_spec07_deferred import (
    business_snapshot,
    independent_database,
    rejection_audit,
    save,
)
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import (
    PLAN,
    RECEIVABLE,
    RECEIVABLE_QUESTION,
    Site,
    get,
    metrics,
)
from tests.test_spec07_mcp_protected import EXPLORE, issue, publish
from tests.test_system_contract import API, JsonObject, assert_status

case = deferred.case

CLAUSE_CONTRACT = "PACT-791"
PENALTY = "违约金按日万分之三计收，核对标记 ZXCL791。"
DELIVERY = "交付条件为买方书面确认到货窗口，核对标记 ZXDL791。"
PENALTY_QUESTION = f"查 {CLAUSE_CONTRACT} 机密补充协议的违约金条款原文"
DELIVERY_QUESTION = f"查 {CLAUSE_CONTRACT} 机密补充协议的交付条件条款原文"
SOURCE_CONTRACT = "PACT-792"
CERTIFICATE = "ZXRV-792"
MATTER = "到货交接复核"
OLD = f"凭证号 {CERTIFICATE} 对应入库审批的旧记载有误。"
CORRECTION = f"更正：凭证号 {CERTIFICATE} 对应{MATTER}，核对标记 ZXCOR792。"
SOURCE_QUESTION = f"查 {SOURCE_CONTRACT} 的凭证号 {CERTIFICATE} 原文"
SOURCE_MARKERS = (SOURCE_CONTRACT, CERTIFICATE, "ZXCOR792", MATTER, OLD, CORRECTION)
CLAUSE_CASES = (
    ("penalty_plain", PENALTY_QUESTION, PENALTY, "原文查证指导书"),
    ("delivery_plain", DELIVERY_QUESTION, DELIVERY, "原文查证指导书"),
)
VARIATIONS = (
    ("penalty_suffix", f"{PENALTY_QUESTION}，不涉及凭证", PENALTY, "原文查证指导书"),
    ("penalty_prefix", f"凭证另行核对，本次只{PENALTY_QUESTION}", PENALTY, "原文查证指导书"),
    ("delivery_suffix", f"{DELIVERY_QUESTION}，不用查凭证", DELIVERY, "原文查证指导书"),
)
DENIED = {"exploration.write.denied"}


@pytest.fixture
def originals(case: Site) -> dict[int, JsonObject]:
    return seed_documents(case, [
        ["clause", "east", CLAUSE_CONTRACT, f"{CLAUSE_CONTRACT}:p1",
         f"合同编号：{CLAUSE_CONTRACT}\n{PENALTY}\n{DELIVERY}", PENALTY, True],
        ["clause", "east", SOURCE_CONTRACT, f"{SOURCE_CONTRACT}:p1",
         f"合同编号：{SOURCE_CONTRACT}\n{OLD}\n{CORRECTION}", CORRECTION, True],
    ], plant="clause")


def audit_rows(case: Site, role: str) -> list[JsonObject]:
    response = case.client.get(f"{API}/system/audit-logs", headers=case.admin, params={
        "user_id": case.account(role)["user_id"], "limit": 200,
    })
    assert_status(response, 200)
    return response.json()


def safe_audit(rows: list[JsonObject]) -> list[JsonObject]:
    return [{key: row[key] for key in ("id", "action", "user_id", "resource_id", "diff")}
            for row in rows]


def capture(body: JsonObject) -> JsonObject:
    return {
        **{key: body[key] for key in ("status", "plan", "answer", "metrics", "evidence", "limitations", "saveable")
           if key in body},
        "has_write_fields": bool(any(body.get(key) for key in ("saveable", "confirmation", "choices", "draft"))),
        "has_follow_up": bool(body.get("follow_up")),
    }


def retain(path: Path, data: JsonObject) -> None:
    (path / "evidence.json").write_text(dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def form(case: Site, question: str) -> JsonObject:
    return case.question(question, space_id=case.seed["knowledge_space_id"])


def web_queries(case: Site, auth: dict[str, str], questions: dict[str, str]) -> dict[str, JsonObject]:
    responses = {}
    for name, question in questions.items():
        planned = case.client.post(PLAN, headers=auth, json=form(case, question))
        assert_status(planned, 200)
        response = query(case, auth, question)
        assert_status(response, 200)
        responses[name] = response.json()
    return responses


class _SseBody(httpx.AsyncByteStream):
    def __init__(self, chunks: asyncio.Queue[bytes | None], closed: asyncio.Event, sender: asyncio.Task[None]):
        self.chunks = chunks
        self.closed = closed
        self.sender = sender

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while (chunk := await self.chunks.get()) is not None:
            yield chunk

    async def aclose(self) -> None:
        self.closed.set()
        await self.sender


class _EnterpriseSseTransport(httpx.ASGITransport):
    """保留实际 HTTP 路由，让长连接可以在 ASGI 进程内逐块读出。"""

    def __init__(self, app: ASGIApp):
        super().__init__(app=app, client=("127.0.0.1", 1234))
        self.application = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET" or request.url.path != SSE:
            return await super().handle_async_request(request)
        scope: Scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": request.method, "scheme": request.url.scheme, "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?", 1)[0], "query_string": request.url.query,
            "headers": [(key.lower(), value) for key, value in request.headers.raw],
            "root_path": "", "client": ("127.0.0.1", 1234),
            "server": (request.url.host, request.url.port),
        }
        chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        started, closed = asyncio.Event(), asyncio.Event()
        request_pending = True
        response_start: Message | None = None

        async def receive() -> Message:
            nonlocal request_pending
            if request_pending:
                request_pending = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await closed.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            nonlocal response_start
            if message["type"] == "http.response.start":
                response_start = message
                started.set()
            elif message["type"] == "http.response.body" and message.get("body"):
                chunks.put_nowait(message["body"])

        async def stream() -> None:
            try:
                await self.application(scope, receive, send)
            finally:
                chunks.put_nowait(None)
                started.set()

        sender = asyncio.create_task(stream())
        try:
            await started.wait()
        except BaseException:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            raise
        if response_start is None:
            await sender
            raise RuntimeError("企业 SSE 未返回 HTTP 响应头")
        return httpx.Response(
            response_start["status"], headers=response_start.get("headers"),
            stream=_SseBody(chunks, closed, sender),
        )


@asynccontextmanager
async def in_process_mcp(case: Site, token: str) -> AsyncIterator[ClientSession]:
    def transport_client(
        headers: dict[str, str] | None = None, timeout: httpx.Timeout | None = None, auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=_EnterpriseSseTransport(case.app), headers=headers, timeout=timeout, auth=auth,
        )

    with anyio.fail_after(30):
        async with sse_client(
            "http://127.0.0.1" + SSE, headers={"Authorization": f"Bearer {token}"},
            httpx_client_factory=transport_client,
        ) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session


def contract_read_only(reply: JsonObject) -> bool:
    answer = str(reply.get("answer", ""))
    return any(text in answer for text in ("只读", "仅供查阅", "只供查阅")) and any(
        text in answer for text in ("人工核对", "人工复核", "请核对", "请对照", "请人工")
    )


def mixed_path_isolated(case: Site, asset: int, question: str, markers: tuple[str, ...]) -> bool:
    with independent_database(case) as db:
        data = db.get_one(ExplorationAsset, asset).path
    serialized = dumps(data, ensure_ascii=False)
    document_keys = ('"documents"', '"document_id"', '"document_version"', '"evidence_id"')
    return all(value not in serialized for value in (question, *markers, *document_keys))


def mcp_queries(
    case: Site, questions: dict[str, dict[str, str]],
) -> tuple[dict[str, JsonObject], JsonObject]:
    publish(case)
    tokens = {role: issue(case, role) for role in questions}
    before = {role: {row["id"] for row in audit_rows(case, role)} for role in questions}
    business_before = business_snapshot(case)
    responses: dict[str, JsonObject] = {}
    annotations = {}

    async def probe() -> None:
        for role, entries in questions.items():
            async with in_process_mcp(case, tokens[role]) as session:
                tool = next(item for item in (await session.list_tools()).tools if item.name == EXPLORE)
                annotations[role] = bool(tool.annotations and tool.annotations.readOnlyHint is True)
                for name, question in entries.items():
                    responses[name] = result_data(await session.call_tool(EXPLORE, form(case, question)))

    asyncio.run(probe())

    audits = {role: [row for row in audit_rows(case, role) if row["id"] not in before[role]]
              for role in questions}
    terminal = f"mcp.call.{EXPLORE}.allowed"
    trace = {
        "read_only_hint": annotations,
        "business_unchanged": business_snapshot(case) == business_before,
        "terminal_audit": {role: safe_audit([row for row in rows if row["action"] == terminal])
                           for role, rows in audits.items()},
        "terminal_per_call": all(
            sum(row["action"] == terminal for row in audits[role]) == len(entries)
            and all(not row["action"].startswith("exploration.") for row in audits[role])
            for role, entries in questions.items()
        ),
        "write_fields_absent": all(
            not any(body.get(key) for key in ("follow_up", "saveable", "confirmation", "choices", "draft"))
            for body in responses.values()
        ),
    }
    return responses, trace


def mcp_read_only(trace: JsonObject) -> bool:
    return all(trace[key] for key in ("business_unchanged", "terminal_per_call", "write_fields_absent")) and all(
        trace["read_only_hint"].values()
    )


def read_original(
    case: Site, auth: dict[str, str], code: str, originals: dict[int, JsonObject],
) -> JsonObject:
    document_id = next(identifier for identifier, item in originals.items() if item["code"] == code)
    url = f"{DOCUMENTS}/{document_id}"
    detail = get(case, auth, url)
    preview = case.client.get(f"{url}/preview", headers=auth)
    return {"id": document_id, "version": detail["version"], "preview_status": preview.status_code}


def save_receipt(case: Site, auth: dict[str, str], response: Response, title: str) -> JsonObject:
    receipt = response.json()
    audit_actor = case.account("财务总监")["user_id"]
    if response.status_code != 201:
        refusal = rejection_audit(case, response, audit_actor, DENIED) if response.status_code == 409 else None
        return {"http": response.status_code, "body": receipt, "write_denial": refusal}

    asset_id, guide_id = receipt["id"], receipt["guide_id"]
    url = f"{ASSETS}/{asset_id}"
    owner = get(case, auth, url)
    listed = get(case, auth, ASSETS)["items"]
    history = get(case, auth, f"{url}/history")["items"]
    event = get(case, auth, f"{url}/history/{history[0]['id']}") if history else {}
    chair = case.sign_in("老板")
    shared = get(case, chair, f"{GUIDES}/{guide_id}")
    denied = case.client.get(url, headers=case.sign_in("销售总监"))
    created = [row for row in audit_rows(case, "财务总监")
               if row["action"] == "exploration.asset.create" and row["resource_id"] == asset_id]
    with independent_database(case) as db:
        stored_asset = db.get_one(ExplorationAsset, asset_id)
        path = stored_asset.path
        stored_event = db.get(AssetEvent, event["id"]) if event else None
        route = path["route"]
        assert isinstance(route, dict)
        persisted = {
            "tools": route["tools"],
            "has_confirmation": "confirmation" in path,
            "same_asset": (stored_asset.version, stored_asset.status, stored_asset.guide_id)
            == (receipt["version"], receipt["status"], guide_id),
            "same_history": stored_event is not None and stored_event.asset_id == asset_id
            and stored_event.after == event["after"],
        }
    return {
        "http": response.status_code, "receipt": receipt, "owner": owner, "history": history,
        "shared": {key: shared[key] for key in ("id", "title", "status", "content")}, "persisted": persisted,
        "created_audit": safe_audit(created),
        "readback": owner["id"] == asset_id and owner["guide_id"] == guide_id
        and owner["status"] == shared["status"] == receipt["status"] == "pending"
        and owner["version"] == receipt["version"] and owner["title"] == title
        and any(row["id"] == asset_id for row in listed) and len(history) == 1 and event == history[0]
        and event["actor_id"] == audit_actor and event["before"] is None and event["after"] == owner
        and denied.status_code == 404 and shared["title"] != title and title not in str(shared)
        and len(created) == 1 and persisted["same_asset"] and persisted["same_history"]
        and not persisted["has_confirmation"],
    }


def matches_original(row: JsonObject, original: JsonObject, originals: dict[int, JsonObject]) -> bool:
    return original["preview_status"] == 200 and row["document_id"] == original["id"] and (
        row.get("document_version") == original["version"] and is_original_hit(row, originals)
    )


@pytest.mark.parametrize("scenarios", [CLAUSE_CASES, VARIATIONS], ids=["plain-control", "wording-variants"])
def test_ordinary_clause_uses_same_authorized_quote_and_saves_independently(
    case: Site, originals: dict[int, JsonObject], tmp_path: Path, scenarios: tuple[tuple[str, str, str, str], ...],
) -> None:
    role = "财务总监"
    auth = case.sign_in(role)
    questions = {name: question for name, question, _, _ in scenarios}
    original = read_original(case, auth, CLAUSE_CONTRACT, originals)
    web = web_queries(case, auth, questions)
    mcp, trace = mcp_queries(case, {role: questions})
    observations = {}
    checks = {}
    for name, question, quote, _ in scenarios:
        result, external = web[name], mcp[name]
        rows = evidence(result)
        valid_source = [row["excerpt"] for row in rows] == [quote] and all(
            row.get("contract") == CLAUSE_CONTRACT and row.get("certificates") == []
            and matches_original(row, original, originals) for row in rows
        )
        before = business_snapshot(case)
        written: JsonObject = {"http": None, "not_run": "缺当轮真实标识或可定位引文"}
        rejected = False
        if valid_source and result.get("follow_up"):
            title = f"私人查证记录 {name}"
            response = save(case, auth, result, title)
            written = {
                "http": response.status_code, "request_id": response.headers.get("X-Request-ID"),
                "unchanged": business_snapshot(case) == before,
            }
            if response.status_code == 201:
                written["unexpected_commit"] = save_receipt(case, auth, response, title)
            elif response.status_code == 409:
                written["audit"] = rejection_audit(case, response, case.account(role)["user_id"], DENIED)
                rejected = neutral_refusal(response) and quote not in response.text and CLAUSE_CONTRACT not in response.text
        observations[name] = {"question": question, "web": capture(result), "mcp": capture(external), "save": written}
        checks[name] = {
            "status": (result["status"], external["status"]) == ("ok", "ok"),
            "authorized_quote": valid_source and rows == evidence(external),
            "answer_quotes": quote in result["answer"] and quote in external["answer"],
            "contract_read_only": bool(rows) and all(row.get("read_only") is True for row in rows)
            and contract_read_only(result) and contract_read_only(external),
            "web_saveable": result.get("saveable") == [],
            "save_rejected": rejected and written["unchanged"] is True and written.get("audit") == (1, 1, True),
        }
    retain(tmp_path, {"observations": observations, "original": original, "mcp_protocol": trace, "checks": checks})
    assert mcp_read_only(trace)
    assert all(all(value.values()) for value in checks.values()), checks


def neutral_refusal(response: Response) -> bool:
    body = response.json()
    return response.status_code == 409 and set(body) == {"detail"} and bool(body["detail"]) and all(
        marker not in response.text for marker in SOURCE_MARKERS
    )


def test_certificate_is_reference_only_but_mixed_receivables_can_be_saved(
    case: Site, originals: dict[int, JsonObject], tmp_path: Path,
) -> None:
    role = "财务总监"
    auth = case.sign_in(role)
    original = read_original(case, auth, SOURCE_CONTRACT, originals)
    questions = {"reference": SOURCE_QUESTION, "mixed": f"{SOURCE_QUESTION}；另{RECEIVABLE_QUESTION}",
                 "receivables": RECEIVABLE_QUESTION}
    before = business_snapshot(case)
    web = web_queries(case, auth, questions)
    mcp, trace = mcp_queries(case, {role: questions})
    reference = web["reference"]
    request, source = source_form(reference, (SOURCE_CONTRACT, CORRECTION), CERTIFICATE, MATTER)
    assert source and reference.get("follow_up")
    refusals = [case.client.post(CONFIRM, headers=auth, json=request),
                save(case, auth, reference, "仅供查阅的凭证探针")]
    denied_audits = [rejection_audit(case, response, case.account(role)["user_id"], DENIED)
                     for response in refusals]
    no_write = business_snapshot(case) == before

    mixed = web["mixed"]
    title = "个人回款查证"
    written = save_receipt(case, auth, save(case, auth, mixed, title), title)
    checks = {}
    for name in ("reference", "mixed"):
        value, external = web[name], mcp[name]
        rows = [row for row in evidence(value) if row.get("source") == "document"]
        checks[name] = (
            value["status"] == external["status"] == "partial"
            and {str(row["excerpt"]) for row in rows} == {OLD, CORRECTION}
            and evidence(value) == evidence(external)
            and all(matches_original(row, original, originals) and row.get("contract") == SOURCE_CONTRACT
                    and row.get("certificates") == [CERTIFICATE] and not row.get("confirmable")
                    and row.get("read_only") is True
                    and all(text in str(row.get("context", "")) for text in (OLD, CORRECTION)) for row in rows)
            and all(body["limitations"] and "只供查阅" in str(body["limitations"])
                    and contract_read_only(body)
                    and not (body.get("choices") or body.get("confirmation")) for body in (value, external))
        )
    checks["reference_no_write"] = (
        not reference.get("saveable") and all(neutral_refusal(response) for response in refusals) and no_write
        and denied_audits == [(1, 1, True), (1, 1, True)]
    )
    checks["independent_receivables"] = (
        metrics(web["receivables"])[RECEIVABLE] == Decimal("180000.01")
        and metrics(mixed) == metrics(mcp["mixed"]) == metrics(web["receivables"])
        and mixed["saveable"] == ["receivables"] and written.get("http") == 201 and written["readback"]
        and written["shared"]["title"] == "回款查证指导书" and written["persisted"]["tools"] == ["receivables"]
        and all(marker not in str(written) for marker in SOURCE_MARKERS)
        and mixed_path_isolated(case, written["receipt"]["id"], questions["mixed"], SOURCE_MARKERS)
    )
    retain(tmp_path, {
        "original": original, "questions": questions, "web": {key: capture(value) for key, value in web.items()},
        "mcp": {key: capture(value) for key, value in mcp.items()}, "mcp_protocol": trace,
        "refusals": [{"http": response.status_code, "body": response.json(), "audit": audit}
                     for response, audit in zip(refusals, denied_audits, strict=True)],
        "business_unchanged_before_independent_save": no_write, "mixed_save": written, "checks": checks,
    })
    assert mcp_read_only(trace)
    assert all(checks.values()), checks


def test_private_or_missing_clause_keeps_both_channels_neutral(
    case: Site, originals: dict[int, JsonObject], tmp_path: Path,
) -> None:
    finance, sales = "财务总监", "销售总监"
    questions = {
        sales: {"private_plain": PENALTY_QUESTION, "private_variant": VARIATIONS[0][1],
                "private_certificate": SOURCE_QUESTION},
        finance: {"missing_clause": "查 PACT-795 的违约金条款原文",
                  "missing_certificate": f"查 {SOURCE_CONTRACT} 的凭证号 ZXRV-7921 原文"},
    }
    before = business_snapshot(case)
    web = {}
    for role, items in questions.items():
        web.update(web_queries(case, case.sign_in(role), items))
    mcp, trace = mcp_queries(case, questions)
    auth = case.sign_in(sales)
    previews = {original["code"]: case.client.get(f"{DOCUMENTS}/{identifier}/preview", headers=auth).status_code
                for identifier, original in originals.items()}
    markers = (CLAUSE_CONTRACT, "ZXCL791", "ZXDL791", PENALTY, DELIVERY, *SOURCE_MARKERS, "PACT-795", "ZXRV-7921")
    checks = {
        name: web[name]["status"] == mcp[name]["status"] and all(
            value["status"] in {"restricted", "missing"} and value["limitations"]
            and not any(value.get(key) for key in ("evidence", "metrics", "saveable", "confirmation", "draft", "choices"))
            and all(marker not in str(value) for marker in markers)
            for value in (web[name], mcp[name])
        ) for name in web
    }
    no_write = business_snapshot(case) == before
    retain(tmp_path, {
        "questions": questions, "web": {key: capture(value) for key, value in web.items()},
        "mcp": {key: capture(value) for key, value in mcp.items()}, "mcp_protocol": trace,
        "preview_http": previews, "checks": checks, "business_unchanged": no_write,
    })
    assert mcp_read_only(trace)
    assert all(checks.values()), checks
    assert previews and all(code in {403, 404} for code in previews.values())
    assert no_write
