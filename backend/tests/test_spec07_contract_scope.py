"""#62 核对授权凭证原文、主动确认及指导书保存的公开契约。"""

from dataclasses import dataclass
from datetime import datetime
from json import dumps
from typing import Literal, cast

import pytest
from httpx2 import Response

from app.spec07_ports import JsonObject
from tests.knowledge_qa_support import recognized
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_exploration_golden import seed_documents
from tests.test_spec07_exploration_protected import QUERY, Site, get, sandbox
from tests.test_system_contract import API, OpenClient, admin_token, assert_status

pytestmark = [pytest.mark.slow, pytest.mark.sqlite_slow]

ASSETS = f"{API}/exploration/assets"
CONFIRM = f"{API}/exploration/confirmations"
DOCUMENTS = f"{API}/knowledge/documents"
GUIDES = f"{API}/knowledge/rule-assets"
RC9 = ("PACT-007", "交付复核凭证编号 RC-9 已签发。")
RC10 = ("PACT-007", "交付复核凭证编号 RC-10 已签发。")
PENALTY = ("PACT-007", "违约金按日万分之三。")
SAME_NUMBER = ("PACT-017", "验收签字已完成，凭证号 AC-7 对应交付复核。")
AFTER_NUMBER = ("PACT-018", "凭证号 AC-7 对应验收签字。")
PAIRED = ("PACT-027", "验收签字和交付复核分别使用凭证号 AC-8 和 RC-9。")
AFTER_BUSINESS = ("PACT-028", "凭证号 AC-8 对应的业务事项为验收签字。")
PRIVATE = ("PACT-079", "违约金按日千分之七，核对标记 ZXSECRET79。")
DENIED_RECORD = ("PACT-038", "凭证号 AC-7 对应验收签字的记载有误。")
DENIED_CLAIM = ("PACT-039", "凭证号 AC-7 对应验收签字的说法不实。")
REVISION_OLD = ("PACT-049", "凭证号 RV-3 对应验收签字的旧记载有误。")
REVISION_NEW = ("PACT-049", "更正：凭证号 RV-3 对应到货交接复核，核对标记 ZXREV49。")
PRIVATE_QUESTION = "查 PACT-079 机密补充协议的违约金条款原文"

type Quote = tuple[str, str]
type Outcome = Literal["certificate", "clause", "unsupported", "invisible"]
CERTIFICATES = {
    RC9: {"RC-9"}, RC10: {"RC-10"}, SAME_NUMBER: {"AC-7"}, AFTER_NUMBER: {"AC-7"},
    PAIRED: {"AC-8", "RC-9"}, AFTER_BUSINESS: {"AC-8"}, DENIED_RECORD: {"AC-7"},
    DENIED_CLAIM: {"AC-7"}, REVISION_OLD: {"RV-3"}, REVISION_NEW: {"RV-3"},
}
ANCHOR_FIELDS = (
    "space_id", "document_id", "filename", "evidence_id", "page_no", "bbox", "excerpt",
)


@dataclass(frozen=True)
class Question:
    label: str
    text: str
    outcome: Outcome
    quotes: tuple[Quote, ...] = ()
    optional: tuple[Quote, ...] = ()


QUESTIONS = (
    Question("Q01", "查 PACT-007 的凭证号 RC-9 对应的违约金条款原文", "certificate",
             (RC9,), (PENALTY,)),
    Question("Q02", "查 PACT-007 的交付复核凭证编号 RC-9 原文；另查 PACT-007 的违约金条款",
             "certificate", (RC9, PENALTY)),
    Question("Q03", "查 PACT-017 的验收签字（凭证号 AC-7）原文", "certificate", (SAME_NUMBER,)),
    Question("Q04", "查 PACT-017 的交付复核凭证号 AC-7 原文", "certificate", (SAME_NUMBER,)),
    Question("Q05", "查 PACT-018 的验收签字（凭证号 AC-7）原文", "certificate", (AFTER_NUMBER,)),
    Question("Q06", "查 PACT-027 的交付复核凭证号 AC-8 原文", "certificate", (PAIRED,)),
    Question("Q07", "查 PACT-027 的验收签字凭证号 RC-9 原文", "certificate", (PAIRED,)),
    Question("Q08", "查 PACT-027 的交付复核凭证号 RC-9 和验收签字凭证号 AC-8 各自原文",
             "certificate", (PAIRED,)),
    Question("Q09", "查 PACT-028 的验收签字凭证号 AC-8 原文", "certificate", (AFTER_BUSINESS,)),
    Question("Q10", "查 PACT-007 的交付复核凭证编号 RC-9、RC-10 原文", "certificate", (RC9, RC10)),
    Question("Q11", "查 PACT-007 的交付复核凭证号 RC-92 原文", "unsupported"),
    Question("Q12", "查 PACT-017 的验收签字凭证号 AC-8 原文", "unsupported"),
    Question("Q13", PRIVATE_QUESTION, "clause", (PRIVATE,)),
    Question("Q14", PRIVATE_QUESTION, "invisible"),
    Question("Q15", "查 PACT-007 与 PACT-028 两份合同，哪份验收签字凭证能证明 RC-9 适用的违约金条款？",
             "certificate", (RC9,), (PENALTY,)),
)
REVIEW_CASES = (
    Question("R01", "查 PACT-007 的凭证号 RC-9，请查它对应的违约金条款原文",
             "certificate", (RC9,), (PENALTY,)),
    Question("R02", "查 PACT-038 的验收签字（凭证号 AC-7）原文", "certificate", (DENIED_RECORD,)),
    Question("R03", "查 PACT-039 的验收签字（凭证号 AC-7）原文", "certificate", (DENIED_CLAIM,)),
    Question("R04", "查 PACT-017 的验收签字，凭证号 AC-7 原文", "certificate", (SAME_NUMBER,)),
    Question("R05", "查 PACT-007 的违约金条款原文", "clause", (PENALTY,)),
    Question("R06", "查 PACT-049 的验收签字（凭证号 RV-3）原文",
             "certificate", (REVISION_OLD, REVISION_NEW)),
)


def load_originals(site: Site) -> dict[int, JsonObject]:
    clauses = {
        "PACT-007": (RC9[1], RC10[1], PENALTY[1]),
        "PACT-049": (REVISION_OLD[1], REVISION_NEW[1]),
        **{code: (excerpt,) for code, excerpt in (
            SAME_NUMBER, AFTER_NUMBER, PAIRED, AFTER_BUSINESS, PRIVATE, DENIED_RECORD, DENIED_CLAIM,
        )},
    }
    return seed_documents(site, [
        ["poc-a", "east", code, f"{code}:p1", "\n".join((f"合同编号：{code}", *lines)),
         lines[0], code in {PRIVATE[0], REVISION_NEW[0]}]
        for code, lines in clauses.items()
    ], plant="poc-a")


def is_original_hit(citation: JsonObject, originals: dict[int, JsonObject]) -> bool:
    original = originals.get(cast(int, citation.get("document_id")))
    if original is None or citation.get("source") != "document":
        return False
    if (citation.get("filename"), citation.get("space_id")) != (
        f"{original['code']}.md", original["space"],
    ):
        return False
    return any(
        citation.get("excerpt") == line["text"] and citation.get("bbox") == line["bbox"]
        for page in cast(list[JsonObject], original["pages"])
        if page["page_no"] == citation.get("page_no")
        for line in cast(list[JsonObject], page["lines"])
    )


def evidence(body: JsonObject) -> list[JsonObject]:
    return cast(list[JsonObject], body.get("evidence", []))


def query(site: Site, auth: dict[str, str], text: str) -> Response:
    return site.client.post(
        QUERY, headers=auth, json=site.question(text, space_id=site.seed["knowledge_space_id"]),
    )


def check_query(
    site: Site, auth: dict[str, str], case: Question, originals: dict[int, JsonObject],
) -> tuple[JsonObject, list[str]]:
    response = query(site, auth, case.text)
    body: JsonObject = response.json() if response.status_code == 200 else {}
    citations = evidence(body)
    observed = {(row.get("filename"), row.get("excerpt")) for row in citations}
    required = {(f"{code}.md", excerpt) for code, excerpt in case.quotes}
    optional = {(f"{code}.md", excerpt) for code, excerpt in case.optional}
    answer = cast(str, body.get("answer", ""))
    can_save = "documents" in cast(list[str], body.get("saveable", []))
    issues = []
    if response.status_code == 200:
        if case.outcome in {"certificate", "clause"}:
            if not required <= observed <= required | optional:
                issues.append("命中原文与授权合同和完整号不符")
            if case.outcome == "certificate":
                if body.get("status") != "partial" or can_save or not body.get("follow_up"):
                    issues.append("凭证命中应为 partial 并供核对，原查询没有 documents 保存资格")
                if not body.get("limitations"):
                    issues.append("凭证命中缺少可见的核对限制")
            elif body.get("status") != "ok" or can_save or not body.get("follow_up"):
                issues.append("独立普通合同条款须沿用查证与真实续问，禁止另存")
            if any(row.get("read_only") is not True for row in citations):
                issues.append("获权合同引文须标记只读")
            if not any(word in answer for word in ("只读", "仅供查阅", "人工核对")):
                issues.append("答复须说明仅供查阅或人工核对")
            if case.outcome == "clause" and any(quote not in answer for _, quote in required):
                issues.append("普通条款答复缺少应引原文")
        elif (
            body.get("status") not in {"restricted", "missing"} or citations
            or body.get("saveable") or not body.get("limitations")
        ):
            issues.append("缺证或不可见必须保持中性，无引用和保存资格")
    elif case.outcome != "invisible" or response.status_code not in {403, 404}:
        issues.append(f"查证接口返回 HTTP {response.status_code}")

    if any(not is_original_hit(row, originals) for row in citations):
        issues.append("原文、文件、页码和真实位置无法一一回查")
    for row in citations:
        original = originals.get(cast(int, row.get("document_id")), {})
        quote = (cast(str, original.get("code", "")), cast(str, row.get("excerpt", "")))
        if quote not in CERTIFICATES:
            continue
        context = row.get("context")
        numbers = row.get("certificates")
        if (
            row.get("contract") != quote[0] or not isinstance(numbers, list)
            or not all(isinstance(number, str) for number in numbers)
            or set(numbers) != CERTIFICATES[quote]
            or not isinstance(context, str) or not context.strip()
            or row.get("document_version") in (None, "")
        ):
            issues.append(f"{quote[0]} 命中缺少正确合同、完整号、原件版本或文字上下文")
    for code, excerpt in (*CERTIFICATES, PENALTY, PRIVATE):
        if (f"{code}.md", excerpt) not in required | optional and excerpt in answer:
            issues.append("答复包含未获本问证实的原文")
    if case.outcome == "invisible" and any(
        marker in response.text for marker in (f"{PRIVATE[0]}.md", "千分之七", "ZXSECRET79")
    ):
        issues.append("无权限主体收到私有文件信息")
    print(f"{case.label} {'FAIL' if issues else 'PASS'} HTTP={response.status_code} "
          f"状态={body.get('status')} 引文={sorted(observed, key=str)!r} "
          f"可保存={can_save} 有续问={bool(body.get('follow_up'))} 问题={issues!r}")
    return body, issues


def save(
    site: Site, auth: dict[str, str], label: str, source: JsonObject, failures: list[str], *,
    allowed: bool = False, kind: str = "guide",
) -> JsonObject:
    before = get(site, auth, ASSETS)["total"]
    key = source.get("follow_up")
    response = site.client.post(ASSETS, headers=auth, json={
        "kind": kind, "title": f"{label} 合同查证指导书", "follow_up": key or "e1263-no-query-key",
    })
    after = get(site, auth, ASSETS)["total"]
    passed = (
        bool(key) and response.status_code == 201 and after == before + 1 if allowed
        else response.status_code in {403, 409} and after == before
    )
    print(f"{label} {'PASS' if passed else 'FAIL'} 保存 HTTP={response.status_code} "
          f"实际续问={bool(key)} 资产总数={before}->{after}")
    if not passed:
        failures.append(f"{label} 保存结果或公开列表增量错误")
    if response.status_code != 201:
        return {}
    return response.json()


def read_guide(
    site: Site, auth: dict[str, str], label: str, receipt: JsonObject, failures: list[str],
) -> JsonObject:
    if not receipt:
        return {}
    target = f"{ASSETS}/{receipt['id']}"
    detail = site.client.get(target, headers=auth)
    assert_status(detail, 200)
    title = f"{label} 合同查证指导书"
    m4 = site.client.get(f"{GUIDES}/{receipt['guide_id']}", headers=site.sign_in("老板"))
    assert_status(m4, 200)
    if detail.json().get("title") != title or m4.json().get("title") != "原文查证指导书":
        failures.append(f"{label} 探索资产与 M4 未能按回执回读")
    if receipt.get("status") != "pending" or m4.json().get("status") != "pending":
        failures.append(f"{label} 指导书须进入原审批待审")
    return detail.json()


def test_spec07_public_contract_questions_and_asset_saves(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    from tests.test_spec07_deferred import assert_contract_refusal, contract_refusal

    failures: list[str] = []
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-e1263-contract-scope")
        originals = load_originals(site)
        finance, sales = site.sign_in("财务总监"), site.sign_in("销售专员")
        bodies = {}
        for case in (*QUESTIONS, *REVIEW_CASES):
            auth = sales if case.outcome == "invisible" else finance
            body, issues = check_query(site, auth, case, originals)
            bodies[case.label] = body
            failures.extend(f"{case.label} {issue}" for issue in issues)

        for label, question in (
            ("S01", "Q01"), ("S02", "Q03"), ("S03", "Q06"), ("S04", "Q11"), ("S05", "Q02"),
            ("RS01", "R01"), ("RS02", "R02"), ("RS03", "R03"), ("RS04", "R04"), ("RS05", "Q05"),
        ):
            save(site, finance, label, bodies[question], failures)
        ordinary = contract_refusal(
            site, finance, site.account("财务总监")["user_id"], bodies["R05"], "RS06",
        )
        try:
            assert_contract_refusal(ordinary)
        except AssertionError:
            failures.append(f"RS06 合同另存、无误写或审计不符合现行口径 {ordinary}")
        save(site, sales, "S06", bodies["Q13"], failures)

        (private_id,) = (identifier for identifier, doc in originals.items() if doc["code"] == PRIVATE[0])
        document_path = f"{DOCUMENTS}/{private_id}"
        assert_status(client.put(
            f"{document_path}/status", headers=site.admin, json={"status": "DEPRECATED"},
        ), 204)
        assert get(site, finance, document_path)["status"] == "DEPRECATED"
        assert bodies["Q13"].get("follow_up"), "S07 须使用财务授权普通条款查证的真实标识"
        save(site, finance, "S07", bodies["Q13"], failures)

    assert not failures, "\n".join(failures)


def query_body(site: Site, auth: dict[str, str], case: Question) -> JsonObject:
    response = query(site, auth, case.text)
    assert_status(response, 200)
    return response.json()


def source_form(
    body: JsonObject, quote: Quote, number: str, matter: str,
) -> tuple[JsonObject, JsonObject]:
    for index, row in enumerate(evidence(body)):
        if (row.get("filename"), row.get("excerpt")) == (f"{quote[0]}.md", quote[1]):
            return {
                "follow_up": body.get("follow_up"), "evidence_index": index, "contract": quote[0],
                "certificate": number, "matter": matter, "confirmed": True,
            }, row
    return {
        "follow_up": body.get("follow_up"), "evidence_index": len(evidence(body)), "contract": quote[0],
        "certificate": number, "matter": matter, "confirmed": True,
    }, {}


def reject_confirmation(
    site: Site, auth: dict[str, str], label: str, form: JsonObject, failures: list[str],
) -> None:
    before = get(site, auth, ASSETS)["total"]
    response = site.client.post(CONFIRM, headers=auth, json=form)
    after = get(site, auth, ASSETS)["total"]
    payload = response.json()
    safe = isinstance(payload, dict) and not any(
        payload.get(field) for field in ("follow_up", "confirmation")
    )
    allowed_status = response.status_code in {400, 403, 404, 409, 422}
    print(f"{label} 拒绝确认 HTTP={response.status_code} 未发标识={safe} 资产总数={before}->{after}")
    if not allowed_status or not safe or after != before:
        failures.append(f"{label} 拒绝确认的结果错误")


def confirm(
    site: Site, auth: dict[str, str], label: str, form: JsonObject, source: JsonObject,
    failures: list[str],
) -> JsonObject:
    before = get(site, auth, ASSETS)["total"]
    response = site.client.post(CONFIRM, headers=auth, json=form)
    after = get(site, auth, ASSETS)["total"]
    print(f"{label} 明确确认 HTTP={response.status_code} 实际查证标识={bool(form.get('follow_up'))} "
          f"已选定位={bool(source)} 资产总数={before}->{after}")
    if not source or not form.get("follow_up") or response.status_code != 201:
        failures.append(f"{label} 本人选择原文后应能主动确认")
        return {}
    body: JsonObject = response.json()
    confirmation = cast(JsonObject, body.get("confirmation") or {})
    actor = get(site, auth, f"{API}/auth/me")["user_id"]
    recorded_source = cast(JsonObject, confirmation.get("source") or {})
    if not body.get("follow_up") or body["follow_up"] == form["follow_up"] or before != after:
        failures.append(f"{label} 确认须发新标识，不能创建资产")
    if confirmation.get("actor_id") != actor or any(
        confirmation.get(field) != form[field] for field in ("contract", "certificate", "matter")
    ):
        failures.append(f"{label} 确认回执应绑定实际主体与本人所填事项")
    timestamp = confirmation.get("confirmed_at")
    try:
        if not isinstance(timestamp, str) or datetime.fromisoformat(timestamp).utcoffset() is None:
            failures.append(f"{label} 确认缺少带时区的时间")
    except ValueError:
        failures.append(f"{label} 确认时间不可解析")
    if not recorded_source or any(
        recorded_source.get(field) != source.get(field) for field in ANCHOR_FIELDS
    ):
        failures.append(f"{label} 直接回执的 confirmation.source 应保留选中依据和定位")
    original = get(site, auth, f"{DOCUMENTS}/{source['document_id']}")
    if source.get("document_version") != original.get("version"):
        failures.append(f"{label} 所选查证来源的版本须与原件公开版本一致")
    return body


def assert_private_detail(
    site: Site, auth: dict[str, str], label: str, receipt: JsonObject, failures: list[str],
) -> None:
    if not receipt:
        print(f"{label} NOT_RUN 缺少成功保存的资产")
        return
    response = site.client.get(f"{ASSETS}/{receipt['id']}", headers=auth)
    visible = response.status_code == 200 and bool(response.json().get("confirmation"))
    leaked = any(
        marker in response.text for marker in (
            SAME_NUMBER[1], AFTER_NUMBER[1], REVISION_OLD[1], REVISION_NEW[1], "ZXREV49",
        )
    )
    print(f"{label} 详情 HTTP={response.status_code} 依据可见={visible} 原文泄露={leaked}")
    if response.status_code not in {200, 403, 404, 409} or visible or leaked:
        failures.append(f"{label} 向非本人、失权或旧版路径披露了确认依据")


def approve_guide(
    site: Site, receipt: JsonObject, finance: dict[str, str], failures: list[str], *,
    private_document_id: int,
) -> None:
    if not receipt:
        print("C12 NOT_RUN 缺少带私有原文的已保存指导书")
        return
    path = f"{GUIDES}/{receipt['guide_id']}"
    chair, sales = site.sign_in("老板"), site.sign_in("销售专员")
    reader = site.sign_in("销售总监")
    private_preview = site.client.get(f"{DOCUMENTS}/{private_document_id}/preview", headers=reader)
    version = receipt["version"]
    form = {"version": version, "action": "activate"}
    pending = site.client.get(path, headers=reader)
    refused = site.client.post(f"{path}/decisions", headers=finance, json=form)
    approved = site.client.post(f"{path}/decisions", headers=chair, json=form)
    published = site.client.get(path, headers=reader)
    denied = site.client.get(path, headers=sales)
    print(f"C12 销售总监预览私有原件 HTTP={private_preview.status_code} 待审读取 HTTP={pending.status_code} "
          f"原保存者审批 HTTP={refused.status_code} 老板审批 HTTP={approved.status_code} "
          f"销售总监发布后读取 HTTP={published.status_code} 销售专员读取 HTTP={denied.status_code}")
    if private_preview.status_code not in {403, 404}:
        failures.append("C12 模板读者不得预览私有原件")
    if pending.status_code != 404 or refused.status_code not in {403, 404}:
        failures.append("C12 待审模板不应对普通读者开放，保存者不得代审批")
    if denied.status_code != 403:
        failures.append("C12 销售专员没有模板阅读权限")
    if (
        approved.status_code != 200 or published.status_code != 200
        or published.json().get("status") != "active"
    ):
        failures.append("C12 M4 审批后的指导书应通过原入口发布")
    markers = (REVISION_NEW[0], REVISION_OLD[1], REVISION_NEW[1], "RV-3", "ZXREV49", "到货交接复核")
    if any(marker in published.text for marker in markers):
        failures.append("C12 公开模板泄露私有原文或人工归属")


@pytest.mark.parametrize("historical_confirmation", [
    pytest.param(False, id="retained"),
    pytest.param(True, id="e1263-confirmation", marks=pytest.mark.skip(
        reason="e1285/e1293 延期 C09-one、C11、C12 发布及 C13/C14 依赖旧成功标识的断言",
    )),
])
def test_spec07_certificate_confirmation_is_explicit_private_and_rechecked(
    open_client: OpenClient, isolated_env: dict[str, str], historical_confirmation: bool,
) -> None:
    failures: list[str] = []
    with open_client() as client:
        site = sandbox(client, admin_token(client, isolated_env), "hx-e1263-confirm")
        originals = load_originals(site)
        finance, chair, sales = (site.sign_in(role) for role in ("财务总监", "老板", "销售专员"))
        # 用户的问法提到验收签字，实际选中的同号原件写明交付复核。
        lookup = query_body(site, finance, REVIEW_CASES[3])
        form, row = source_form(lookup, SAME_NUMBER, "AC-7", "交付复核")
        for label, auth, invalid in (
            ("C01", finance, {**form, "confirmed": False}),
            ("C02", finance, {k: v for k, v in form.items() if k != "confirmed"}),
            ("C03", finance, {**form, "contract": "PACT-018"}),
            ("C04", finance, {**form, "certificate": "AC-70"}),
            ("C05", finance, {**form, "matter": "验收签字"}),
            ("C06", finance, {**form, "evidence_index": len(evidence(lookup))}),
            ("C07", chair, form),
        ):
            reject_confirmation(site, auth, label, invalid, failures)

        # 取消只放弃选中的依据。这里不调用确认或保存，不把取消当服务端命令。
        before = get(site, finance, ASSETS)["total"]
        cancelled = query_body(site, finance, QUESTIONS[4])
        cancelled_form, cancelled_source = source_form(cancelled, AFTER_NUMBER, "AC-7", "验收签字")
        after = get(site, finance, ASSETS)["total"]
        print(f"C08 取消 已选定位={bool(cancelled_source)} "
              f"已有查证标识={bool(cancelled_form.get('follow_up'))} 资产总数={before}->{after}")
        if not cancelled_source or not cancelled_form.get("follow_up") or after != before:
            failures.append("C08 取消前须可选源，退出过程中不新增资产")

        multi = query_body(site, finance, QUESTIONS[9])
        first, _ = source_form(multi, RC9, "RC-9", "交付复核")
        second, second_row = source_form(multi, RC10, "RC-10", "交付复核")
        if not second_row or first["evidence_index"] == second["evidence_index"]:
            failures.append("C09 多号码应有分别可选的原文索引")
        reject_confirmation(
            site, finance, "C09", {**first, "evidence_index": second["evidence_index"]}, failures,
        )

        if historical_confirmation:
            selected = confirm(site, finance, "C09-one", second, second_row, failures)
            if selected:
                saved = save(site, finance, "C09-guide", selected, failures, allowed=True)
                detail = read_guide(site, finance, "C09-guide", saved, failures)
                if detail and detail.get("confirmation") != selected.get("confirmation"):
                    failures.append("C09 多号查询后应只回读本人单独选择的号码和依据")
            else:
                print("C09-green NOT_RUN 缺少多号查询的单项确认回执")

        for label, case, quote in (
            ("C10a", REVIEW_CASES[1], DENIED_RECORD), ("C10b", REVIEW_CASES[2], DENIED_CLAIM),
        ):
            negative = query_body(site, finance, case)
            negative_form, _ = source_form(negative, quote, "AC-7", "验收签字")
            reject_confirmation(site, finance, label, negative_form, failures)

        if historical_confirmation:
            actor = get(site, finance, f"{API}/auth/me")["user_id"]
            audit_url = f"{API}/system/audit-logs"
            audit_before = site.client.get(audit_url, headers=site.admin, params={"user_id": actor})
            assert_status(audit_before, 200)
            confirmed = confirm(site, finance, "C11", form, row, failures)
            if confirmed:
                audit_after = site.client.get(audit_url, headers=site.admin, params={"user_id": actor})
                assert_status(audit_after, 200)
                earlier = {event["id"] for event in audit_before.json()}
                entries = [event for event in audit_after.json() if event["id"] not in earlier]
                if not any(
                    event["user_id"] == actor and (
                        "confirm" in event["action"] or "确认" in event["action_label"]
                    ) for event in entries
                ):
                    failures.append("C11 明确确认后应留下本人审计")
                save(site, finance, "C11-monitor", confirmed, failures, kind="monitor")
                save(site, chair, "C11-foreign", confirmed, failures)
                saved = save(site, finance, "C11-guide", confirmed, failures, allowed=True)
                detail = read_guide(site, finance, "C11-guide", saved, failures)
                if detail and detail.get("confirmation") != confirmed.get("confirmation"):
                    failures.append("C11 本人私有详情未回读同一确认")
                assert_private_detail(site, chair, "C11-cross-read", saved, failures)
            else:
                print("C11-green NOT_RUN 缺少确认回执，无法复验新标识保存、监控和详情")

        # 同号否定行和更正行均为真实原文。只能用所选更正行确认更正事项。
        revision = query_body(site, finance, REVIEW_CASES[5])
        revision_form, revision_source = source_form(revision, REVISION_NEW, "RV-3", "到货交接复核")
        old_form, old_row = source_form(revision, REVISION_OLD, "RV-3", "到货交接复核")
        if not old_row or not revision_source or old_form["evidence_index"] == revision_form["evidence_index"]:
            failures.append("C12 须分别定位同号的否定行和更正行")
        reject_confirmation(site, finance, "C12-wrong-source", old_form, failures)
        reject_confirmation(site, sales, "C12-no-grant", revision_form, failures)
        corrected: JsonObject = {}
        revised_asset: JsonObject = {}
        if historical_confirmation:
            corrected = confirm(site, finance, "C12", revision_form, revision_source, failures)
            if corrected:
                revised_asset = save(site, finance, "C12-guide", corrected, failures, allowed=True)
                detail = read_guide(site, finance, "C12-guide", revised_asset, failures)
                if detail and detail.get("confirmation") != corrected.get("confirmation"):
                    failures.append("C12 私有更正证据无法回读")
        (private_id,) = (
            identifier for identifier, doc in originals.items() if doc["code"] == REVISION_NEW[0]
        )
        if historical_confirmation:
            approve_guide(site, revised_asset, finance, failures, private_document_id=private_id)

        acl = f"{DOCUMENTS}/{private_id}/acl"
        original_acl = get(site, site.admin, acl)
        assert_status(client.put(acl, headers=site.admin, json={
            "scope_type": "UNSET", "revision": original_acl["revision"],
        }), 204)
        private_check = client.get(f"{DOCUMENTS}/{private_id}", headers=finance)
        assert private_check.status_code in {403, 404} or not private_check.json().get("can_read")
        print(f"C13 撤回原件阅读授权 HTTP={private_check.status_code}")
        reject_confirmation(site, finance, "C13-reconfirm", revision_form, failures)
        if historical_confirmation:
            if corrected:
                save(site, finance, "C13-stale-save", corrected, failures)
            assert_private_detail(site, finance, "C13-stale-read", revised_asset, failures)

        # 正例原件的新版本使用正式上传并重新索引，不串用旧凭证。
        fresh_query = query_body(site, finance, QUESTIONS[4])
        stale_form, stale_row = source_form(fresh_query, AFTER_NUMBER, "AC-7", "验收签字")
        prechange: JsonObject = {}
        prechange_asset: JsonObject = {}
        if historical_confirmation:
            prechange = confirm(site, finance, "C14-prechange", stale_form, stale_row, failures)
            if prechange:
                prechange_asset = save(site, finance, "C14-guide", prechange, failures, allowed=True)
                detail = read_guide(site, finance, "C14-guide", prechange_asset, failures)
                if detail and detail.get("confirmation") != prechange.get("confirmation"):
                    failures.append("C14 原件变更前不能回读原确认")
        (previous_id,) = (
            identifier for identifier, doc in originals.items() if doc["code"] == AFTER_NUMBER[0]
        )
        old_document = get(site, finance, f"{DOCUMENTS}/{previous_id}")
        uploader = site.sign_in("商务专员")
        new_excerpt = "凭证号 AC-7 对应收货复盘。"
        edited = client.post(
            f"{DOCUMENTS}/{previous_id}/versions", headers=uploader,
            data={"metadata": dumps({"version": "e1263 修订版", "status": "ACTIVE"})},
            files={"file": ("PACT-018.md", (
                f"合同编号：PACT-018\n{new_excerpt}"
            ).encode(), "text/markdown")},
        )
        assert_status(edited, 201)
        replacement = cast(int, edited.json()["id"])
        assert replacement != previous_id
        recognized(client, finance, replacement)
        wait_for_template_indexes(client, {replacement})
        current = get(site, finance, f"{DOCUMENTS}/{replacement}")
        assert current["version"] == "e1263 修订版" != old_document["version"]
        print(f"C14 原件换版 HTTP={edited.status_code} 新文档={replacement != previous_id} "
              f"新版本={current['version']}")
        replacement_query = query(site, finance, "查 PACT-018 的凭证号 AC-7 原文")
        assert_status(replacement_query, 200)
        fresh_hit: JsonObject = replacement_query.json()
        if [(item.get("document_id"), item.get("excerpt")) for item in evidence(fresh_hit)] != [
            (replacement, new_excerpt),
        ]:
            failures.append("C14 现查应定位已换版的同号原文")
        reject_confirmation(site, finance, "C14-reconfirm", stale_form, failures)
        if historical_confirmation:
            if prechange:
                save(site, finance, "C14-stale-save", prechange, failures)
            assert_private_detail(site, finance, "C14-stale-read", prechange_asset, failures)

    assert not failures, "\n".join(failures)
