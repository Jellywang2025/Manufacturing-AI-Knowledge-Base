"""AC-02 条款意图和凭证材料的公开查证、保存与拒绝契约。"""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from httpx2 import Response

from app.modules.exploration.models import ExplorationAsset
from tests import test_spec07_deferred as deferred
from tests.test_mcp_enterprise_contract import result_data
from tests.test_spec07_clause_scope import (
    audit_rows,
    capture,
    contract_read_only,
    in_process_mcp,
    matches_original,
    mixed_path_isolated,
    read_original,
    retain,
    save_receipt,
)
from tests.test_spec07_contract_scope import (
    ASSETS,
    CONFIRM,
    DOCUMENTS,
    GUIDES,
    evidence,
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
    QUERY,
    RECEIVABLE,
    RECEIVABLE_QUESTION,
    Site,
    get,
    metrics,
)
from tests.test_spec07_mcp_protected import EXPLORE, issue, publish
from tests.test_system_contract import JsonObject, assert_status

case = deferred.case

FINANCE = "财务总监"
SALES = "销售总监"
CLAUSE = "PACT-791"
LABELED = "PACT-793"
UNLABELED = "PACT-794"
MATTER = "到货交接复核"
PENALTY = "违约金按日万分之五计收，核对标记 C791。"
DELIVERY = "双方签字后才允许发运，核对标记 D791。"
ORIGINALS = {
    CLAUSE: (PENALTY, DELIVERY),
    LABELED: (
        "凭证号 RV-9 的到货交接复核旧记载有误，核对标记 T793A。",
        "更正：凭证号 RV-9 的到货交接复核，以复核新记载为准，核对标记 T793B。",
    ),
    UNLABELED: (
        "收货凭证 RV-94 的到货交接复核旧记载有误，核对标记 U794A。",
        "更正：收货凭证 RV-94 的到货交接复核，以复核新记载为准，核对标记 U794B。",
    ),
}
NUMBERS = {LABELED: "RV-9", UNLABELED: "RV-94"}
PRIVATE_MARKERS = (*ORIGINALS, *NUMBERS.values(), MATTER, "C791", "D791",
                   "T793A", "T793B", "U794A", "U794B")
PLAIN = "查 PACT-791 的违约金条款"
KEYWORD_BOTH = "按关键词查 PACT-794 的凭证原文，关键词：到货交接复核"
TAGGED_NUMBER = "查 PACT-793 的凭证号 RV-9 原文"
TERMINAL = f"mcp.call.{EXPLORE}.allowed"

type Auth = dict[str, str]
type Intent = Literal["clause", "reference", "mixed", "cash", "hidden"]

EXPECTED_STATUS = {
    "clause": {"ok"}, "reference": {"partial"}, "mixed": {"partial"},
    "cash": {"partial"}, "hidden": {"restricted", "missing"},
}
EXPECTED_TOOLS = {
    "clause": [], "reference": [], "mixed": ["receivables"],
    "cash": ["receivables"], "hidden": [],
}


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    intent: Intent
    contract: str | None = None

    @property
    def role(self) -> str:
        return SALES if self.intent == "hidden" else FINANCE


QUESTIONS = (
    Question("C01", PLAIN, "clause", CLAUSE),
    Question("C02", PLAIN + "，不用查凭证编号 RV-9", "clause", CLAUSE),
    Question("C03", "凭证另行核对本次只" + PLAIN, "clause", CLAUSE),
    Question("C04", "凭证另行核对，本次只" + PLAIN, "clause", CLAUSE),
    Question("C05", "查 PACT-791 的违约金原文", "clause", CLAUSE),
    Question("C06", KEYWORD_BOTH, "reference", UNLABELED),
    Question("C07", "按关键词查 PACT-793 的凭证原文，关键词：到货交接复核", "reference", LABELED),
    Question("C08", TAGGED_NUMBER, "reference", LABELED),
    Question("C09", "查 PACT-794 的到货交接复核原文", "reference", UNLABELED),
    Question("C10", KEYWORD_BOTH, "hidden", UNLABELED),
    Question("C11", PLAIN, "hidden", CLAUSE),
    Question("C12", KEYWORD_BOTH + "；另" + RECEIVABLE_QUESTION, "mixed", UNLABELED),
    Question("C13", RECEIVABLE_QUESTION, "cash"),
    Question("C14", TAGGED_NUMBER + "；另" + RECEIVABLE_QUESTION, "mixed", LABELED),
    Question("K01", "查 PACT-794 的凭证原文，关键词：到货交接复核", "reference", UNLABELED),
    Question("K02", "查 PACT-793 的凭证原文，关键词：到货交接复核", "reference", LABELED),
)


def payload(site: Site, question: Question) -> JsonObject:
    return site.question(question.text, space_id=site.seed["knowledge_space_id"])


def source_documents(site: Site) -> dict[int, JsonObject]:
    docs = seed_documents(site, [
        ["intent", "east", code, f"{code}:p1", "\n".join((f"合同编号：{code}", *lines)),
         lines[-1], True]
        for code, lines in ORIGINALS.items()
    ], plant="intent")
    for original in docs.values():
        lines = {line["text"] for page in original["pages"] for line in page["lines"]}
        assert set(ORIGINALS[original["code"]]) <= lines, "合成旧记载及更正须完整入页"
    return docs


def query_mcp(site: Site) -> tuple[dict[str, JsonObject], dict[str, JsonObject]]:
    publish(site)
    tokens = {role: issue(site, role) for role in (FINANCE, SALES)}

    async def run() -> tuple[dict[str, JsonObject], dict[str, JsonObject]]:
        replies: dict[str, JsonObject] = {}
        windows: dict[str, JsonObject] = {}
        for role, token in tokens.items():
            async with in_process_mcp(site, token) as session:
                tool = next(item for item in (await session.list_tools()).tools if item.name == EXPLORE)
                seen = {row["id"] for row in audit_rows(site, role)}
                for question in (item for item in QUESTIONS if item.role == role):
                    replies[question.id] = result_data(await session.call_tool(EXPLORE, payload(site, question)))
                    rows = [row for row in audit_rows(site, role) if row["id"] not in seen]
                    seen.update(row["id"] for row in rows)
                    terminal = [row for row in rows if row["action"].startswith("mcp.call.")]
                    windows[question.id] = {
                        "read_only": bool(tool.annotations and tool.annotations.readOnlyHint is True),
                        "terminal": [{k: row[k] for k in ("id", "action", "request_id")} for row in terminal],
                        "no_web_write_audit": not any(row["action"].startswith("exploration.") for row in rows),
                    }
        return replies, windows

    return asyncio.run(run())


def reply_checks(
    question: Question, reply: JsonObject, doc: JsonObject, originals: dict[int, JsonObject],
) -> dict[str, bool]:
    rows = evidence(reply)
    refs = [row for row in rows if row.get("source") == "document"]
    checks = {
        "status": reply.get("status") in EXPECTED_STATUS[question.intent],
        "no_confirmation_or_draft": not any(reply.get(field) for field in ("choices", "confirmation", "draft"))
        and not any(row.get("confirmable") for row in rows),
    }
    if question.intent == "hidden":
        checks["neutral"] = not rows and not reply.get("follow_up") and bool(reply.get("limitations")) and all(
            marker not in str(reply) for marker in PRIVATE_MARKERS
        )
    elif question.contract is not None:
        code = question.contract
        lines = (PENALTY,) if code == CLAUSE else ORIGINALS[code]
        checks["contract_read_only"] = bool(refs) and all(row.get("read_only") is True for row in refs) \
            and contract_read_only(reply)
        checks["authorized_original"] = {str(row["excerpt"]) for row in refs} == set(lines) and len(refs) == len(lines)
        checks["original_anchor_and_number"] = bool(refs) and all(
            matches_original(row, doc, originals) and row.get("contract") == code
            and row.get("certificates") == ([NUMBERS[code]] if code in NUMBERS else [])
            for row in refs
        )
        if code == CLAUSE:
            checks["ordinary_answer"] = PENALTY in str(reply.get("answer"))
        else:
            checks["correction_context"] = bool(refs) and all(
                all(line in str(row.get("context")) for line in lines) for row in refs
            )
            checks["human_reference_only"] = "只供查阅" in str(reply.get("limitations"))
    if question.intent in {"cash", "mixed"}:
        checks["verified_receivables"] = metrics(reply).get(RECEIVABLE) == Decimal("180000.01") and any(
            row.get("source") == "contracts" and row.get("status") == "已确认逾期" and row.get("record_id")
            for row in rows
        ) and bool(reply.get("limitations"))
    return checks


def neutral_rejection(site: Site, reply: Response, before: tuple) -> JsonObject:
    body = reply.json()
    neutral = reply.status_code == 409 and set(body) == {"detail"} and bool(body["detail"]) and all(
        marker not in reply.text for marker in PRIVATE_MARKERS
    )
    return {
        "http": reply.status_code, "request_id": reply.headers.get("X-Request-ID"),
        "neutral": neutral, "unchanged": business_snapshot(site) == before,
        "audit": rejection_audit(site, reply, site.account(FINANCE)["user_id"], {"exploration.write.denied"})
        if reply.status_code == 409 else None,
    }


def saved_guide(
    site: Site, auth: dict[str, Auth], question: Question, reply: Response, title: str,
) -> JsonObject:
    record = reply.json()
    asset_id, guide_id = record["id"], record["guide_id"]
    url = f"{ASSETS}/{asset_id}"
    owned = get(site, auth[FINANCE], url)
    history = get(site, auth[FINANCE], f"{url}/history")["items"]
    shared = get(site, auth["老板"], f"{GUIDES}/{guide_id}")
    denied = site.client.get(url, headers=auth[SALES])
    tools = ["documents"] if question.intent == "clause" else EXPECTED_TOOLS[question.intent]
    with independent_database(site) as db:
        stored = db.get_one(ExplorationAsset, asset_id)
        path = stored.path
        route = path["route"]
        assert isinstance(route, dict)
        persisted = (
            (stored.version, stored.status, stored.guide_id)
            == (record["version"], record["status"], guide_id)
            and route["tools"] == tools and "confirmation" not in path
        )
    title_expected = "原文查证指导书" if question.intent == "clause" else "回款查证指导书"
    created = [row for row in audit_rows(site, FINANCE) if row["action"] == "exploration.asset.create"
               and row["resource_id"] == asset_id and row["request_id"] == reply.headers.get("X-Request-ID")]
    return {
        "http": reply.status_code, "receipt": record,
        "request_id": reply.headers.get("X-Request-ID"), "create_audits": [row["id"] for row in created],
        "readback": owned["title"] == title and owned["version"] == record["version"]
        and owned["guide_id"] == guide_id and owned["status"] == shared["status"] == record["status"] == "pending"
        and len(history) == 1 and history[0]["after"] == owned
        and get(site, auth[FINANCE], f"{url}/history/{history[0]['id']}") == history[0]
        and denied.status_code == 404 and shared["title"] == title_expected
        and all(marker not in str(shared) for marker in (*PRIVATE_MARKERS, title))
        and persisted and len(created) == 1
        and (question.intent != "mixed" or mixed_path_isolated(site, asset_id, question.text, PRIVATE_MARKERS)),
        "persisted_tools": route["tools"],
    }


def observe_write(
    site: Site, auth: dict[str, Auth], question: Question, body: JsonObject, doc: JsonObject,
    originals: dict[int, JsonObject],
) -> tuple[JsonObject, list[str]]:
    key = body.get("follow_up")
    if not isinstance(key, str) or not key:
        return {"save": "未执行，未签发真实标识"}, ["真实标识缺失，保存未执行"]

    title = f"个人专项查证 {question.id}"
    if question.intent in {"clause", "reference"} and not any(
        row.get("source") == "document" and matches_original(row, doc, originals) for row in evidence(body)
    ):
        return {"save": "未执行，未定位实际授权原文"}, ["没有真实授权引文，保存未执行"]
    if question.intent in {"cash", "mixed"}:
        reply = save(site, auth[FINANCE], body, title)
        if reply.status_code != 201:
            return {"save": {"http": reply.status_code}}, ["未以当次标识成功保存"]
        value = saved_guide(site, auth, question, reply, title)
        return value, ([] if value["readback"] else ["普通资产、版本、授权历史或共享投影不符"])

    observed: JsonObject = {}
    failures = []
    if question.intent == "reference":
        code = question.contract
        assert code is not None
        data, anchor = source_form(body, (code, ORIGINALS[code][-1]), NUMBERS[code], MATTER)
        if anchor and matches_original(anchor, doc, originals):
            before = business_snapshot(site)
            confirmation = site.client.post(CONFIRM, headers=auth[FINANCE], json=data)
            observed["confirm"] = neutral_rejection(site, confirmation, before)
        else:
            observed["confirm"] = "未执行，缺少真实更正锚点"
            failures.append("真实更正锚点缺失，确认未执行")

    before = business_snapshot(site)
    reply = save(site, auth[FINANCE], body, title)
    observed["save"] = neutral_rejection(site, reply, before)
    if reply.status_code == 201:
        observed["save"]["unexpected_commit"] = save_receipt(site, auth[FINANCE], reply, title)
    for action, sample in observed.items():
        if isinstance(sample, dict) and not (
            sample["neutral"] and sample["unchanged"] and sample["audit"] == (1, 1, True)
        ):
            failures.append(f"{action} 未中性拒绝、库被写入或审计不符")
    return observed, failures


def test_spec07_clause_intent_preserves_only_verified_save_paths(case: Site, tmp_path: Path) -> None:
    originals = source_documents(case)
    auth = {role: case.sign_in(role) for role in (FINANCE, SALES, "老板")}
    source = {code: read_original(case, auth[FINANCE], code, originals) for code in ORIGINALS}
    baseline = business_snapshot(case)

    web: dict[str, JsonObject] = {}
    plans: dict[str, JsonObject] = {}
    for question in QUESTIONS:
        plan = case.client.post(PLAN, headers=auth[question.role], json=payload(case, question))
        reply = case.client.post(QUERY, headers=auth[question.role], json=payload(case, question))
        assert_status(plan, 200)
        assert_status(reply, 200)
        plans[question.id] = {"http": plan.status_code, "tools": [row["tool"] for row in plan.json()["plan"]]}
        web[question.id] = reply.json()
    web_read_only = business_snapshot(case) == baseline
    mcp, windows = query_mcp(case)
    mcp_read_only = business_snapshot(case) == baseline

    observations = {}
    failures = {}
    for question in QUESTIONS:
        identifier = question.id
        local, external = web[identifier], mcp[identifier]
        doc = source.get(question.contract or "", {})
        window = windows[identifier]
        checks = {
            "same_status_and_evidence": local["status"] == external["status"] and evidence(local) == evidence(external),
            "web_saveable": (local.get("saveable") or []) == EXPECTED_TOOLS[question.intent],
            "mcp_read_only": window["read_only"] and window["no_web_write_audit"] and not any(
                external.get(field) for field in ("follow_up", "saveable", "confirmation", "choices", "draft")
            ),
            "one_mcp_terminal": len(window["terminal"]) == 1 and window["terminal"][0]["action"] == TERMINAL
            and bool(window["terminal"][0]["request_id"]),
        }
        for channel, body in (("web", local), ("mcp", external)):
            checks.update({
                f"{channel}.{name}": value for name, value in reply_checks(question, body, doc, originals).items()
            })
        if question.intent in {"cash", "mixed"}:
            checks["same_verified_cash"] = metrics(local) == metrics(external) == metrics(web["C13"])
        if question.intent == "hidden":
            url = f"{DOCUMENTS}/{doc['id']}"
            access = {path: case.client.get(url + path, headers=auth[SALES]).status_code for path in ("", "/preview")}
            checks["direct_original_denied"] = all(status in {403, 404} for status in access.values())
            write, issues = {"sales_original": access}, []
        else:
            write, issues = observe_write(case, auth, question, local, doc, originals)
        observations[identifier] = {
            "question": question.text, "plan": plans[identifier], "web": capture(local),
            "mcp": capture(external), "protocol": window, "write": write, "checks": checks,
        }
        failed = [name for name, passed in checks.items() if not passed] + issues
        if failed:
            failures[identifier] = failed

    retain(tmp_path, {"cases": observations, "web_read_only": web_read_only, "mcp_read_only": mcp_read_only,
                      "failures": failures})
    assert web_read_only and mcp_read_only, "查询不得修改资产、版本或业务历史"
    assert not failures, failures
