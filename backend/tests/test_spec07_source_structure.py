"""AC-02：公开查证按授权原件段落区分凭证材料和普通付款义务。"""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pytest
from httpx2 import Response
from sqlalchemy import select

from app.modules.system.models import AuditLog
from tests import test_spec07_deferred as deferred
from tests.test_spec07_clause_scope import (
    audit_rows,
    capture,
    contract_read_only,
    matches_original,
    mcp_queries,
    mcp_read_only,
    mixed_path_isolated,
    read_original,
    retain,
    save_receipt,
)
from tests.test_spec07_contract_scope import (
    CONFIRM,
    DOCUMENTS,
    evidence,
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
    metrics,
)
from tests.test_system_contract import JsonObject

case = deferred.case

FINANCE = "财务总监"
SALES = "销售总监"
STRUCTURED = "PACT-851"
PAYMENT = "PACT-852"
PLAIN = "PACT-853"
INLINE = "PACT-854"
A_TITLE = "## 第一节 交接凭证编号 SP-25"
B_TITLE = "## 第二节 归档凭证编号 SP-26"
PAYMENT_TITLE = "## 第三节 付款条件"
A_OLD = "到货交接复核原记作废。"
A_NEW = "更正：到货交接复核以交接新记为准。"
B_OLD = "库存清点复核前记无效。"
B_NEW = "更正：库存清点复核以清点新记为准。"
SAME_DOC_PAY = "付款条件：收到验收凭证后五日内付款。"
PAY = "付款条件：收到验收凭证后七日内付款。"
NORMAL_PAY = "付款条件：签字确认后三日内付款。"
INLINE_OLD = "凭证号 RV-85 的到货交接复核旧记录无效。"
INLINE_NEW = "更正：凭证号 RV-85 的到货交接复核以新记为准。"
PREFIX = "TERMS 机密补充协议保密底价"

STRUCTURE_DOCUMENTS = {
    STRUCTURED: (A_TITLE, A_OLD, A_NEW, B_TITLE, B_OLD, B_NEW, PAYMENT_TITLE, SAME_DOC_PAY),
    PAYMENT: (PAY,),
    PLAIN: (NORMAL_PAY,),
    INLINE: (INLINE_OLD, INLINE_NEW),
}
PRIVATE_WORDS = (*STRUCTURE_DOCUMENTS, "SP-25", "SP-26", "RV-85", "交接新记", "清点新记",
                 "到货交接复核", "库存清点复核", SAME_DOC_PAY, PAY, NORMAL_PAY, INLINE_OLD, INLINE_NEW)

type Auth = dict[str, str]
type Intent = Literal["reference", "clause", "neutral", "mixed", "cash"]

TOOLS: dict[Intent, list[str]] = {
    "reference": [], "clause": [], "neutral": [], "mixed": ["receivables"], "cash": ["receivables"],
}


@dataclass(frozen=True)
class Section:
    number: str
    context: tuple[str, ...]
    unrelated: tuple[str, ...] = ()


HANDOVER = Section("SP-25", (A_TITLE, A_OLD, A_NEW), (B_TITLE, B_OLD, B_NEW, SAME_DOC_PAY, "SP-26"))
FILING = Section("SP-26", (B_TITLE, B_OLD, B_NEW), (A_TITLE, A_OLD, A_NEW, SAME_DOC_PAY, "SP-25"))
INLINE_SECTION = Section("RV-85", (INLINE_OLD, INLINE_NEW))


@dataclass(frozen=True)
class StructureQuestion:
    id: str
    text: str
    intent: Intent
    contract: str | None = None
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    section: Section | None = None
    role: str = FINANCE
    confirmation: bool = False


MATTER_QUESTION = "查 PACT-851 的到货交接复核原文"
STRUCTURE_QUESTIONS = (
    StructureQuestion("S01", MATTER_QUESTION, "reference", STRUCTURED, (A_OLD, A_NEW),
                      section=HANDOVER, confirmation=True),
    StructureQuestion("S02", "查 PACT-851 的凭证原文，关键词：交接新记", "reference",
                      STRUCTURED, (A_NEW,), (A_OLD,), HANDOVER),
    StructureQuestion("S03", "查 PACT-851 的到货交接复核原文，关键词：原记作废", "reference",
                      STRUCTURED, (A_OLD,), (A_NEW,), HANDOVER),
    StructureQuestion("S04", "查 PACT-851 的库存清点复核原文", "reference",
                      STRUCTURED, (B_OLD, B_NEW), section=FILING),
    StructureQuestion("S05", "查 PACT-851 的付款条件条款", "clause", STRUCTURED, (SAME_DOC_PAY,)),
    StructureQuestion("S06", "查 PACT-852 的付款条件条款", "clause", PAYMENT, (PAY,)),
    StructureQuestion("S07", "查 PACT-853 的付款条件条款", "clause", PLAIN, (NORMAL_PAY,)),
    StructureQuestion("S08", "查 PACT-854 的凭证号 RV-85 原文", "reference", INLINE,
                      (INLINE_OLD, INLINE_NEW), section=INLINE_SECTION, confirmation=True),
    StructureQuestion("S09", "查 PACT-851 的凭证号 RV-85 原文", "neutral", STRUCTURED),
    StructureQuestion("S10", MATTER_QUESTION, "neutral", STRUCTURED, role=SALES),
    StructureQuestion("S11", MATTER_QUESTION + "；另" + RECEIVABLE_QUESTION, "mixed", STRUCTURED,
                      (A_OLD, A_NEW), section=HANDOVER),
    StructureQuestion("S12", RECEIVABLE_QUESTION, "cash"),
)


PUNCTUATED_TITLE = "## 交接凭证编号 SP-27（旧记载，已更正）"
LABELED_TITLE = "## 交接凭证编号 SP-28"
LABELED_OLD = "复核约定：到货交接复核原记作废。"
PAYMENT_WITH_HEADING = "付款条件：以验收凭证作为付款依据。"
STRUCTURE_COMPAT_DOCUMENTS = {
    "PACT-855": (PUNCTUATED_TITLE, A_OLD, A_NEW),
    "PACT-856": (LABELED_TITLE, LABELED_OLD, A_NEW),
    "PACT-857": ("## 付款条件：验收凭证作为付款材料", PAYMENT_WITH_HEADING),
}
STRUCTURE_COMPAT_QUESTIONS = (
    StructureQuestion("S13", "查 PACT-855 的到货交接复核原文", "reference", "PACT-855", (A_OLD, A_NEW),
                      section=Section("SP-27", STRUCTURE_COMPAT_DOCUMENTS["PACT-855"])),
    StructureQuestion("S14", "查 PACT-856 的到货交接复核原文", "reference", "PACT-856", (LABELED_OLD, A_NEW),
                      section=Section("SP-28", STRUCTURE_COMPAT_DOCUMENTS["PACT-856"])),
    StructureQuestion("S15", "查 PACT-857 的付款条件条款", "clause", "PACT-857", (PAYMENT_WITH_HEADING,)),
)


def structure_catalog() -> JsonObject:
    """浏览器席可直接复用合成原件、原问和预期，资料中不含认证数据。"""
    return {
        "documents": [{"contract": code, "filename": f"{code}.md",
                       "markdown": "\n".join((PREFIX, f"合同编号：{code}", *lines)),
                       "version": "冻结合成快照", "scope_type": "USER", "reader_role": FINANCE,
                       "uploader_role": "商务专员"}
                      for code, lines in STRUCTURE_DOCUMENTS.items()],
        "questions": [{"id": q.id, "text": q.text, "role": q.role, "intent": q.intent,
                       "contract": q.contract, "required_quotes": list(q.required),
                       "optional_quotes": list(q.optional), "expected_saveable": TOOLS[q.intent],
                       "required_context": list(q.section.context) if q.section else [],
                       "forbidden_context": list(q.section.unrelated) if q.section else [],
                       "certificate_numbers": [q.section.number] if q.section else [],
                       "expected_status": list(expected_status(q.intent)),
                       "read_only": bool(q.required),
                       "expected_save_http": None if q.intent == "neutral"
                       else (409 if q.intent in {"reference", "clause"} else 201),
                       "test_deferred_confirmation": q.confirmation}
                      for q in STRUCTURE_QUESTIONS],
        "cash_control": {"metric": RECEIVABLE, "value": "180000.01"},
        "drawer_priority": ["S01", "S02", "S05", "S10", "S11"],
    }


def expected_status(intent: Intent) -> tuple[str, ...]:
    if intent == "neutral":
        return ("restricted", "missing")
    return ("ok",) if intent == "clause" else ("partial",)


def seed_structure_documents(site: Site) -> dict[int, JsonObject]:
    return _seed_documents(site, STRUCTURE_DOCUMENTS)


def _seed_documents(site: Site, documents_by_code: dict[str, tuple[str, ...]]) -> dict[int, JsonObject]:
    documents = seed_documents(site, [
        ["structure", "east", code, f"{code}:p1", "\n".join((f"合同编号：{code}", *lines)), lines[-1], True]
        for code, lines in documents_by_code.items()
    ], plant="structure")
    for original in documents.values():
        required = documents_by_code[original["code"]]
        pages = original["pages"]
        assert len(pages) == 1 and tuple(
            line["text"] for line in pages[0]["lines"] if line["text"] in required
        ) == required, "段标题、付款和更正须按来源顺序完整保留在同一合成识别页"
    return documents

def response_checks(
    question: StructureQuestion, body: JsonObject, source: JsonObject, originals: dict[int, JsonObject],
) -> dict[str, bool]:
    rows = evidence(body)
    references = [row for row in rows if row.get("source") == "document"]
    checks = {
        "status": body.get("status") in expected_status(question.intent),
        "no_confirmation_or_draft": not any(body.get(key) for key in ("choices", "confirmation", "draft"))
        and not any(row.get("confirmable") for row in rows),
    }
    if question.intent == "neutral":
        checks["neutral_no_original"] = not rows and not body.get("follow_up") and bool(body.get("limitations")) \
            and all(word not in str(capture(body)) for word in PRIVATE_WORDS)
        return checks

    if question.required:
        actual = {str(row.get("excerpt")) for row in references}
        checks["authorized_quotes"] = set(question.required) <= actual <= {*question.required, *question.optional} \
            and len(references) == len(actual)
        checks["physical_anchor"] = bool(references) and all(
            matches_original(row, source, originals) and row.get("contract") == question.contract for row in references
        )
        checks["contract_read_only"] = bool(references) and all(
            row.get("read_only") is True for row in references
        ) and contract_read_only(body)
        section = question.section
        if section:
            checks["document_numbers"] = bool(references) and all(
                row.get("certificates") == [section.number] for row in references
            )
            checks["section_context"] = bool(references) and all(
                section_matches(str(row.get("context", "")), section) for row in references
            )
            checks["reference_only"] = "只供查阅" in str(body.get("limitations")) \
                and "归属" in str(body.get("limitations"))
        else:
            checks["ordinary_clause"] = bool(references) and all(
                row.get("certificates") == [] and str(row.get("excerpt")) in str(row.get("context"))
                and all(word not in str(row.get("context")) for word in ("SP-25", "SP-26", A_NEW, B_NEW))
                for row in references
            ) and all(quote in str(body.get("answer")) for quote in question.required)
    else:
        checks["no_document_in_cash_control"] = not references

    if question.intent in {"mixed", "cash"}:
        checks["independent_cash_witness"] = metrics(body).get(RECEIVABLE) == Decimal("180000.01") and any(
            row.get("source") == "contracts" and row.get("status") == "已确认逾期" and row.get("record_id")
            for row in rows
        )
    return checks


def section_matches(context: str, section: Section) -> bool:
    # 标题与更正应能按原次序读回，隔壁材料不应借同页进入本段上下文。
    remaining = context
    for line in section.context:
        _, present, remaining = remaining.partition(line.lstrip("# "))
        if not present:
            return False
    return all(line.lstrip("# ") not in context for line in section.unrelated)


def source_gate(
    question: StructureQuestion, body: JsonObject, source: JsonObject, originals: dict[int, JsonObject],
) -> bool:
    if question.intent == "cash":
        return metrics(body).get(RECEIVABLE) == Decimal("180000.01") and any(
            row.get("source") == "contracts" and row.get("record_id") for row in evidence(body)
        )
    return any(
        row.get("excerpt") in question.required and matches_original(row, source, originals)
        for row in evidence(body) if row.get("source") == "document"
    )


def neutral_write(site: Site, reply: Response, before: tuple) -> JsonObject:
    body = reply.json()
    return {
        "http": reply.status_code, "request_id": reply.headers.get("X-Request-ID"),
        "neutral": reply.status_code == 409 and set(body) == {"detail"} and bool(body["detail"])
        and all(word not in reply.text for word in PRIVATE_WORDS),
        "business_unchanged": business_snapshot(site) == before,
        "audit": rejection_audit(site, reply, site.account(FINANCE)["user_id"], {"exploration.write.denied"})
        if reply.status_code == 409 else None,
    }


def good_denial(observation: JsonObject) -> bool:
    return (observation["http"] == 409 and observation["neutral"] is True
            and observation["business_unchanged"] is True and observation["audit"] == (1, 1, True))


def created_audit(site: Site, reply: Response) -> JsonObject:
    request_id = reply.headers.get("X-Request-ID")
    actor = site.account(FINANCE)["user_id"]
    asset_id = reply.json()["id"]
    public = [row["id"] for row in audit_rows(site, FINANCE) if row["request_id"] == request_id
              and row["action"] == "exploration.asset.create" and row["resource_id"] == asset_id]
    with independent_database(site) as db:
        local = db.scalars(select(AuditLog).where(
            AuditLog.request_id == request_id, AuditLog.action == "exploration.asset.create",
            AuditLog.user_id == actor, AuditLog.workspace_id == site.id, AuditLog.resource_id == asset_id,
        )).all()
    return {"request_id": request_id, "public": public, "persistent": [row.id for row in local],
            "match": bool(request_id) and len(public) == len(local) == 1 and public == [row.id for row in local]}


def observe_write(
    site: Site, auth: Auth, question: StructureQuestion, body: JsonObject,
    source: JsonObject, originals: dict[int, JsonObject],
) -> tuple[JsonObject, dict[str, bool]]:
    key = body.get("follow_up")
    if not isinstance(key, str) or not key or not source_gate(question, body, source, originals):
        return {
            "save": {"state": "not-run", "reason": "缺当次真实标识或可定位的被要求依据"},
            **({"confirm": {"state": "not-run"}} if question.confirmation else {}),
        }, {"real_save_attempt": False}

    observations: JsonObject = {}
    checks: dict[str, bool] = {}
    if question.confirmation:
        assert question.section and question.contract
        section = question.section
        form, anchor = source_form(body, (question.contract, section.context[-1]), section.number, "到货交接复核")
        if anchor and matches_original(anchor, source, originals):
            before = business_snapshot(site)
            reply = site.client.post(CONFIRM, headers=auth, json=form)
            report = neutral_write(site, reply, before)
            observations["confirm"] = report
            checks["deferred_confirmation_denied"] = good_denial(report)
        else:
            observations["confirm"] = {"state": "not-run", "reason": "无真实更正定位"}
            checks["deferred_confirmation_denied"] = False

    before = business_snapshot(site)
    title = f"本轮合成查证 {question.id}"
    reply = save(site, auth, body, title)
    if reply.status_code == 201:
        receipt = save_receipt(site, auth, reply, title)
        audit = created_audit(site, reply)
        changed = business_snapshot(site) != before
        expected_title = "回款查证指导书"
        checks["save_and_read_back"] = (
            question.intent in {"cash", "mixed"} and bool(receipt["readback"])
            and receipt["persisted"]["tools"] == TOOLS[question.intent]
            and receipt["shared"]["title"] == expected_title and bool(audit["match"])
            and all(word not in str(receipt["shared"]) for word in PRIVATE_WORDS)
            and changed
            and (question.intent != "mixed" or mixed_path_isolated(
                site, receipt["receipt"]["id"], question.text, PRIVATE_WORDS,
            ))
        )
        observations["save"] = {
            "http": 201, "receipt": receipt["receipt"], "persisted": receipt["persisted"],
            "readback": receipt["readback"], "shared_title": receipt["shared"]["title"],
            "owner_history": receipt["history"], "audit": audit, "business_changed": changed,
        }
    else:
        result = neutral_write(site, reply, before)
        observations["save"] = result
        checks["save_and_read_back"] = question.intent in {"reference", "clause"} and good_denial(result)
    return observations, checks

def terminal_identity(site: Site, protocol: JsonObject) -> JsonObject:
    return _terminal_identity(site, protocol, STRUCTURE_QUESTIONS)


def _terminal_identity(
    site: Site, protocol: JsonObject, scenarios: tuple[StructureQuestion, ...],
) -> JsonObject:
    """使用公开终态审计行 ID 对照独立数据库，关联到每次顺序调用。"""
    by_role = protocol["terminal_audit"]
    requests: JsonObject = {}
    missing: list[str] = []
    with independent_database(site) as db:
        for role in by_role:
            questions = [q for q in scenarios if q.role == role]
            ids = sorted(row["id"] for row in by_role[role])
            if len(ids) != len(questions):
                missing.append(role)
                continue
            for question, identity in zip(questions, ids, strict=True):
                row = db.get(AuditLog, identity)
                if row is None or not row.request_id or row.user_id != site.account(role)["user_id"] \
                        or row.workspace_id != site.id or row.action != "mcp.call.explore_business.allowed":
                    missing.append(question.id)
                else:
                    requests[question.id] = {"id": row.id, "action": row.action, "request_id": row.request_id}
    return {"matches": not missing and len(requests) == len(scenarios),
            "requests": requests, "missing": missing}


@pytest.mark.slow
def test_spec07_source_structure_preserves_reference_and_ordinary_save(case: Site, tmp_path: Path) -> None:
    _exercise_structure(case, tmp_path, seed_structure_documents(case), STRUCTURE_QUESTIONS)


@pytest.mark.slow
def test_spec07_source_structure_variants_keep_contract_material_read_only(case: Site, tmp_path: Path) -> None:
    _exercise_structure(case, tmp_path, _seed_documents(case, STRUCTURE_COMPAT_DOCUMENTS),
                        STRUCTURE_COMPAT_QUESTIONS)


def _exercise_structure(
    case: Site, tmp_path: Path, originals: dict[int, JsonObject], scenarios: tuple[StructureQuestion, ...],
) -> None:
    auth = {role: case.sign_in(role) for role in dict.fromkeys(question.role for question in scenarios)}
    sources = {item["code"]: read_original(case, auth[FINANCE], item["code"], originals)
               for item in originals.values()}
    baseline = business_snapshot(case)
    web: dict[str, JsonObject] = {}
    observations: dict[str, JsonObject] = {}
    questions: dict[str, dict[str, str]] = {role: {} for role in auth}
    for question in scenarios:
        role, identifier = question.role, question.id
        questions[role][identifier] = question.text
        planned = case.client.post(PLAN, headers=auth[role], json=case.question(
            question.text, space_id=case.seed["knowledge_space_id"],
        ))
        reply = query(case, auth[role], question.text)
        web[identifier] = reply.json()
        observations[identifier] = {
            "question": question.text, "role": role, "plan_http": planned.status_code, "web_http": reply.status_code,
            "web_request_id": reply.headers.get("X-Request-ID"), "web": capture(web[identifier]),
        }
    reads_unchanged = business_snapshot(case) == baseline
    trace: JsonObject = {
        "cases": observations, "original_preview": list(sources.values()), "recognized_originals": list(originals.values()),
        "web_query_unchanged": reads_unchanged,
    }
    retain(tmp_path, trace)
    external, protocol = mcp_queries(case, questions)
    identity = _terminal_identity(case, protocol, scenarios)
    trace.update(mcp_protocol=protocol, mcp_identity=identity, mcp_query_unchanged=business_snapshot(case) == baseline)

    for identifier, body in external.items():
        observations[identifier]["mcp"] = capture(body)
    retain(tmp_path, trace)
    failed: dict[str, list[str]] = {}
    for question in scenarios:
        identifier = question.id
        source = sources.get(question.contract or "", {})
        local, external_reply = web[identifier], external[identifier]
        checks = {
            "web_status": observations[identifier]["web_http"] == observations[identifier]["plan_http"] == 200
            and bool(observations[identifier]["web_request_id"]),
            "same_status_and_evidence": local.get("status") == external_reply.get("status")
            and evidence(local) == evidence(external_reply),
            "web_saveable": (local.get("saveable") or []) == TOOLS[question.intent],
        }
        for channel, body in (("web", local), ("mcp", external_reply)):
            checks.update({f"{channel}.{key}": value for key, value in response_checks(
                question, body, source, originals,
            ).items()})
        if question.intent in {"mixed", "cash"}:
            checks["same_cash_control"] = metrics(local) == metrics(external_reply) == metrics(web["S12"])
        if question.intent == "neutral":
            written: JsonObject = {"save": {"state": "not-applicable"}}
            if question.role == SALES:
                url = f"{DOCUMENTS}/{source['id']}"
                outcomes = {
                    path: case.client.get(url + path, headers=auth[SALES]).status_code
                    for path in ("", "/preview")
                }
                written["denied_original"] = outcomes
                checks["direct_original_denied"] = all(status in {403, 404} for status in outcomes.values())
        else:
            written, write_checks = observe_write(case, auth[FINANCE], question, local, source, originals)
            checks.update(write_checks)
        observations[identifier].update(checks=checks, write=written)
        if missed := [name for name, value in checks.items() if not value]:
            failed[identifier] = missed
        retain(tmp_path, trace)

    trace["failed"] = failed
    retain(tmp_path, trace)
    print(f"结构问法 {len(observations)} 组，违约 {len(failed)} 组。")
    assert all(row["preview_status"] == 200 for row in sources.values()), "财务须可预览全部合成原件"
    assert reads_unchanged and trace["mcp_query_unchanged"] and mcp_read_only(protocol) and identity["matches"]
    assert not failed, failed
