"""AC-02 授权原页的折行引用和原文上下文保真。"""

import asyncio
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

from tests import test_spec07_deferred as deferred
from tests.test_mcp_enterprise_contract import mcp_session, result_data, serve_http
from tests.test_spec07_clause_scope import (
    audit_rows,
    capture,
    form,
    read_original,
    retain,
    web_queries,
)
from tests.test_spec07_contract_scope import evidence
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import RECEIVABLE_QUESTION, Site, metrics
from tests.test_spec07_mcp_protected import EXPLORE, issue, publish
from tests.test_system_contract import JsonObject

case = deferred.case

FINANCE = "财务总监"
ORIGINAL = "PACT-794"
CONTROL = "PACT-795"
HEADER = "TERMS 机密补充协议保密底价"
OLD = "收货凭证 RV-94 的到货交接复核旧记载有误，核对标记 E1307-FREEOLD。"
CORRECTION = "更正：收货凭证 RV-94 的到货交接复核，以复核新记载为准，核对标记 E1307-FREENEW。"
TAIL = "W。"
CORRECTION_HEAD = CORRECTION.removesuffix(TAIL)
TWO_KEYWORDS = "按关键词查 PACT-794 的凭证原文，关键词：到货交接复核"
QUESTIONS = {
    "C06": TWO_KEYWORDS,
    "C09": "查 PACT-794 的到货交接复核原文",
    "C12": TWO_KEYWORDS + "；另" + RECEIVABLE_QUESTION,
    "K01": "查 PACT-794 的凭证原文，关键词：到货交接复核",
    "W01": "查 PACT-795 的凭证原文，关键词：到货交接复核",
}
BUSINESS_CONTEXT = {
    ORIGINAL: [OLD, CORRECTION],
    CONTROL: [TAIL, OLD, TAIL, CORRECTION],
}


def authorized_sources(site: Site, auth: dict[str, str]) -> dict[str, JsonObject]:
    originals = seed_documents(site, [
        ["wrap", "east", code, f"{code}:p1",
         "\n".join((f"合同编号：{code}", *body)), CORRECTION, True]
        for code, body in BUSINESS_CONTEXT.items()
    ], plant="wrap")
    sources = {}
    for original in originals.values():
        code = original["code"]
        authority = read_original(site, auth, code, originals)
        page, = original["pages"]
        lines = page["lines"]
        by_text = [line["text"] for line in lines]
        assert by_text == [HEADER, f"合同编号：{code}", *BUSINESS_CONTEXT[code][:-1],
                           CORRECTION_HEAD, TAIL], "授权识别页须保留已冻结的物理折行和独立行"
        old = lines[by_text.index(OLD)]
        first, last = lines[-2:]
        assert all(left["bbox"][3] < right["bbox"][1] for left, right in pairwise(lines))
        merged = [
            min(first["bbox"][0], last["bbox"][0]), min(first["bbox"][1], last["bbox"][1]),
            max(first["bbox"][2], last["bbox"][2]), max(first["bbox"][3], last["bbox"][3]),
        ]
        sources[code] = {
            **authority, "space": original["space"], "page_no": page["page_no"],
            "original_lines": lines, "expected_bboxes": {OLD: old["bbox"], CORRECTION: merged},
        }
    return sources


def mcp_queries(site: Site) -> tuple[dict[str, JsonObject], dict[str, JsonObject], bool]:
    publish(site)
    token = issue(site, FINANCE)

    async def run(origin: str) -> tuple[dict[str, JsonObject], dict[str, JsonObject], bool]:
        results = {}
        protocol = {}
        async with mcp_session("http-sse", origin, token) as session:
            tool = next(item for item in (await session.list_tools()).tools if item.name == EXPLORE)
            readonly = bool(tool.annotations and tool.annotations.readOnlyHint is True)
            seen = {row["id"] for row in audit_rows(site, FINANCE)}
            for label, question in QUESTIONS.items():
                results[label] = result_data(await session.call_tool(EXPLORE, form(site, question)))
                rows = [row for row in audit_rows(site, FINANCE) if row["id"] not in seen]
                seen.update(row["id"] for row in rows)
                protocol[label] = {
                    "terminal": [
                        {key: row[key] for key in ("id", "action", "request_id")}
                        for row in rows if row["action"].startswith("mcp.call.")
                    ],
                    "has_web_write_audit": any(row["action"].startswith("exploration.") for row in rows),
                }
        return results, protocol, readonly

    with serve_http(sqlite_inline_worker=False) as origin:
        return asyncio.run(run(origin))


def citation_checks(
    reply: JsonObject, code: str, source: JsonObject,
) -> tuple[dict[str, bool], list[list[str]]]:
    docs = [row for row in evidence(reply) if row.get("source") == "document"]
    metadata = {HEADER, f"合同编号：{code}"}
    context = [
        [line for line in str(row.get("context", "")).splitlines() if line not in metadata]
        for row in docs
    ]
    checks = {
        "reference_only": reply.get("status") == "partial" and "只供查阅" in str(reply.get("limitations"))
        and not any(reply.get(field) for field in ("confirmation", "choices", "draft"))
        and not any(row.get("confirmable") for row in docs),
        "complete_quotes": [row.get("excerpt") for row in docs] == [OLD, CORRECTION],
        "authorized_original": source["preview_status"] == 200 and bool(docs) and all(
            row.get("document_id") == source["id"] and row.get("document_version") == source["version"]
            and row.get("filename") == f"{code}.md" and row.get("contract") == code
            and row.get("space_id") == source["space"] and row.get("page_no") == source["page_no"]
            and row.get("certificates") == ["RV-94"]
            for row in docs
        ),
        "original_row_and_merged_box": bool(docs) and all(
            row.get("bbox") == source["expected_bboxes"].get(str(row.get("excerpt"))) for row in docs
        ),
        "verbatim_context_and_unique_tail": context == [BUSINESS_CONTEXT[code], BUSINESS_CONTEXT[code]],
    }
    return checks, context


def test_spec07_source_wrap_keeps_only_physically_distinct_context_lines(
    case: Site, tmp_path: Path,
) -> None:
    auth = case.sign_in(FINANCE)
    sources = authorized_sources(case, auth)
    before = deferred.business_snapshot(case)
    web = web_queries(case, auth, QUESTIONS)
    web_readonly = deferred.business_snapshot(case) == before
    external, protocol, mcp_hint = mcp_queries(case)
    mcp_readonly = deferred.business_snapshot(case) == before

    observations = {}
    failures = {}
    for label, question in QUESTIONS.items():
        local, mcp = web[label], external[label]
        code = CONTROL if label == "W01" else ORIGINAL
        web_checks, web_context = citation_checks(local, code, sources[code])
        mcp_checks, mcp_context = citation_checks(mcp, code, sources[code])
        terminal = protocol[label]["terminal"]
        checks = {
            "same_evidence": evidence(local) == evidence(mcp),
            "same_saveable_scope": (local.get("saveable") or []) == (
                ["receivables"] if label == "C12" else []
            ),
            "mcp_read_only": mcp_hint and not protocol[label]["has_web_write_audit"]
            and not any(mcp.get(field) for field in ("follow_up", "saveable", "confirmation", "choices", "draft"))
            and len(terminal) == 1 and terminal[0]["action"] == f"mcp.call.{EXPLORE}.allowed"
            and bool(terminal[0]["request_id"]),
            **{f"web.{name}": ok for name, ok in web_checks.items()},
            **{f"mcp.{name}": ok for name, ok in mcp_checks.items()},
        }
        if label == "C12":
            checks["independently_checked_receivables"] = (
                metrics(local).get("overdue_receivables") == metrics(mcp).get("overdue_receivables")
                == Decimal("180000.01")
            )
        observations[label] = {
            "question": question, "contract": code, "web": capture(local), "mcp": capture(mcp),
            "web_business_context": web_context, "mcp_business_context": mcp_context,
            "expected_business_context": BUSINESS_CONTEXT[code], "protocol": protocol[label],
            "checks": checks,
        }
        failed = [name for name, ok in checks.items() if not ok]
        if failed:
            failures[label] = failed

    retain(tmp_path, {
        "cases": observations, "authorized_sources": sources, "failures": failures,
        "web_readonly": web_readonly, "mcp_readonly": mcp_readonly,
    })
    assert web_readonly and mcp_readonly, "查证不能修改资产、版本或历史"
    assert not failures, failures
