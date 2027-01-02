"""AC-02 e1334：按已复核的原件用途分流查证、保存和既有资产。"""

import json
import re
from dataclasses import dataclass

from tests.knowledge_qa_support import recognized
from tests.sqlite_case_template import wait_for_template_indexes
from tests.test_spec07_exploration_protected import QUERY, Site, sandbox
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    JsonObject,
    OpenClient,
    PublicResponse,
    admin_token,
    assert_status,
)

DOCUMENTS = f"{API}/knowledge/documents"
ASSETS = f"{API}/exploration/assets"
RULES = f"{API}/knowledge/rule-assets"
GUIDES = f"{RULES}/guides?object_type=commitment"
DENIED = "exploration.write.denied"
ROLE_CHAIR = "老板"
VERSION = "用途查证合成版一"
SOP_NAME = "泵站换班操作.md"
CONTRACT_NAME = "HX-HT002.md"
SOP_KEYWORD = "回水巡标交接"
CONTRACT_KEYWORD = "托架完工验看"
SOP_LINE = "回水巡标交接由当班操作员记录回水压力，再由接班人复核记录。"
CONTRACT_LINE = "托架完工验看完成后，买方和供方应在交货清单上签字。"
SOP = f"泵站换班作业规程\n\n适用班组：设备运行班。\n\n{SOP_LINE}\n"
CONTRACT = (
    "装配托架供货合同正文\n\n合同编号：HX-HT002\n"
    "甲方：华兴样例客户乙\n乙方：华兴精密机械有限公司\n\n"
    f"{CONTRACT_LINE}\n"
)
READ_ONLY = re.compile(r"只读|仅.{0,8}(?:查阅|参考|阅读)|供.{0,8}(?:查阅|参考|阅读)")
HUMAN_REVIEW = re.compile(r"人工|本人|自行|请.{0,12}(?:核对|核实|复核|查阅)|对照.{0,8}原(?:文|件)")


def redact(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: "<REDACTED>" if key in {"follow_up", "access_token", "session_id"} and item
            else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


@dataclass(frozen=True)
class Original:
    id: int
    space: int
    filename: str
    version: str
    keyword: str
    quote: str
    pages: list[JsonObject]

    @property
    def url(self) -> str:
        return f"{DOCUMENTS}/{self.id}"

    def is_citation(self, item: JsonObject) -> bool:
        if (
            (item.get("source"), item.get("document_id"), item.get("space_id"))
            != ("document", self.id, self.space)
            or (item.get("filename"), item.get("document_version")) != (self.filename, self.version)
            or self.quote not in item.get("excerpt", "")
        ):
            return False
        bbox = item.get("bbox")
        return isinstance(bbox, list) and len(bbox) == 4 and any(
            line["text"] == self.quote and line["bbox"] == bbox
            for page in self.pages if page["page_no"] == item.get("page_no")
            for line in page["lines"]
        )


class Scenario:
    def __init__(self, site: Site, chair: dict[str, str]) -> None:
        self.site = site
        self.chair = chair
        self.client = site.client
        self.failures: list[str] = []

    def check(self, case: str, passed: bool, message: str) -> None:
        if not passed:
            self.failures.append(f"{case} {message}")

    @staticmethod
    def not_run(cases: str, reason: str) -> None:
        print(f"NOT_RUN {cases} {reason}", flush=True)

    @staticmethod
    def trace(case: str, response: PublicResponse) -> None:
        body = response.json() if response.content else None
        value = {"case": case, "http": response.status_code,
                 "request_id": response.headers.get("x-request-id"), "body": redact(body)}
        print("HTTP " + json.dumps(value, ensure_ascii=False), flush=True)

    def get(self, case: str, url: str, *, auth: dict[str, str] | None = None) -> PublicResponse:
        response = self.client.get(url, headers=auth if auth is not None else self.chair)
        self.trace(case, response)
        return response

    def purpose(
        self, case: str, original: Original, auth: dict[str, str], purpose: str,
        expected: tuple[int, ...], *, version: str | None = None, reviewed: bool = True,
    ) -> bool:
        response = self.client.put(f"{original.url}/purpose", headers=auth, json={
            "purpose": purpose, "version": original.version if version is None else version,
            "reviewed": reviewed,
        })
        self.trace(case, response)
        self.check(case, response.status_code in expected, f"登记 HTTP {response.status_code}，预期 {expected}")
        return response.status_code == 204

    def query(
        self, case: str, original: Original, *, read_only: bool, auth: dict[str, str] | None = None,
    ) -> JsonObject:
        response = self.client.post(
            QUERY, headers=auth if auth is not None else self.chair,
            json=self.site.question(f"请查原文，关键词：{original.keyword}", space_id=original.space),
        )
        self.trace(case, response)
        self.check(case, response.status_code == 200, f"查证 HTTP {response.status_code}，预期 200")
        if response.status_code != 200:
            return {}
        body: JsonObject = response.json()
        if case == "Q03":
            self.check(case, body["status"] == "restricted" and not body["evidence"]
                       and not body.get("saveable") and not body.get("follow_up"),
                       "无权查证应中性受限，无引文或写入资格")
            self.check(case, not any(marker in response.text for marker in
                       (original.filename, original.quote, "HX-HT002")),
                       "无权回复披露了合同原文、文件名或合同字段")
            return body
        self.check_citation(case, body, original, read_only)
        self.check(case, bool(body.get("follow_up")), "有授权引文时应签发真实续问标识")
        self.check(case, ("documents" in body.get("saveable", [])) is not read_only,
                   "文档保存资格须匹配当前已核用途")
        return body

    def check_citation(
        self, case: str, body: JsonObject, original: Original, read_only: bool,
    ) -> None:
        evidence: list[JsonObject] = body["evidence"]
        self.check(case, body["status"] in {"ok", "partial"} and bool(evidence)
                   and all(original.is_citation(item) for item in evidence),
                   "须返回本次上传、当前授权、实际版本及可定位原句")
        self.check(case, bool(evidence) and all(item.get("read_only") is read_only for item in evidence),
                   f"原文证据 read_only 应为 {read_only}")
        if read_only:
            answer: str = body["answer"]
            message = " ".join([answer, *body["limitations"]])
            self.check(case, bool(READ_ONLY.search(answer) and HUMAN_REVIEW.search(message)),
                       "答复须表达仅供查阅，并提示人工核对原件")

    def totals(self) -> tuple[int, int]:
        assets = self.client.get(ASSETS, headers=self.chair)
        guides = self.client.get(RULES, headers=self.chair, params={"kind": "guide"})
        assert_status(assets, 200)
        assert_status(guides, 200)
        return assets.json()["total"], guides.json()["total"]

    def save(
        self, case: str, query: JsonObject, kind: str, title: str, *, allowed: bool,
    ) -> JsonObject:
        key = query.get("follow_up")
        if not isinstance(key, str) or not key:
            self.not_run(case, "本轮未取得真实续问标识")
            self.check(case, False, "无真实标识，无法执行实际保存")
            return {}
        before = self.totals()
        response = self.client.post(ASSETS, headers=self.chair, json={
            "kind": kind, "title": title, "follow_up": key,
        })
        self.trace(case, response)
        after = self.totals()
        print(f"COUNTS {case} assets={before[0]}->{after[0]} guides={before[1]}->{after[1]}", flush=True)
        if allowed:
            expected = (before[0] + 1, before[1] + int(kind == "guide"))
            self.check(case, response.status_code == 201 and after == expected,
                       "获核验的一般资料应真实新增对应资产")
            if response.status_code == 201:
                receipt: JsonObject = response.json()
                detail = self.get(f"{case}.asset", f"{ASSETS}/{receipt['id']}")
                self.check(case, detail.status_code == 200 and detail.json()["title"] == title,
                           "探索资产应按返回 ID 回读原保存标题")
                if kind == "guide":
                    guide = self.get(f"{case}.guide", f"{RULES}/{receipt['guide_id']}")
                    self.check(case, guide.status_code == 200 and guide.json()["status"] == "pending",
                               "M4 指导书应可回读且仍需正常审批")
                return receipt
        else:
            self.check(case, response.status_code == 409 and after == before,
                       "真实提交须中性 409，探索资产及 M4 数量不变")
            audit = self.client.get(AUDIT_LOGS, headers=self.chair, params={"limit": 100})
            assert_status(audit, 200)
            request_id = response.headers.get("x-request-id")
            matched = [row for row in audit.json() if request_id and row["request_id"] == request_id]
            print(f"AUDIT {case} " + json.dumps(redact(matched), ensure_ascii=False), flush=True)
            self.check(case, len(matched) == 1 and matched[0]["action"] == DENIED
                       and matched[0]["resource_id"] is None and not matched[0].get("diff"),
                       "本次已核权拒存须恰一条中性审计")
            self.check(case, not any(marker in response.text for marker in
                       (SOP_LINE, CONTRACT_LINE, SOP_NAME, CONTRACT_NAME, key)),
                       "拒绝回执不应泄露原件、原文或续问标识")
        return {}

    def approve(self, case: str, receipt: JsonObject, *, allowed: bool) -> None:
        target = f"{RULES}/{receipt['guide_id']}"
        before = self.get(f"{case}.events_before", f"{target}/events")
        response = self.client.post(f"{target}/decisions", headers=self.chair, json={
            "version": receipt["version"], "action": "activate",
        })
        self.trace(case, response)
        after = self.get(f"{case}.events_after", f"{target}/events")
        if allowed:
            self.check(case, response.status_code == 200 and before.status_code == after.status_code == 200
                       and after.json()["total"] == before.json()["total"] + 1,
                       "一般资料待审指导书应可正常审批")
        else:
            self.check(case, response.status_code in {403, 404, 409}
                       and before.status_code == after.status_code == 200
                       and after.json()["total"] == before.json()["total"],
                       "原件改记合同后不可发起新审批，既有事件须保留")

    def consume(self, case: str, receipt: JsonObject, *, allowed: bool) -> None:
        response = self.get(case, GUIDES)
        present = response.status_code == 200 and any(
            row["asset_id"] == receipt["guide_id"] for row in response.json()
        )
        self.check(case, response.status_code == 200 and present is allowed,
                   "生效指导书仅在原件具备一般用途时可被消费")

    def run_monitor(
        self, case: str, receipt: JsonObject, original: Original, *, allowed: bool,
    ) -> None:
        url = f"{ASSETS}/{receipt['id']}"
        before = self.get(f"{case}.observations_before", f"{url}/observations")
        response = self.client.post(f"{url}/run", headers=self.chair)
        self.trace(case, response)
        after = self.get(f"{case}.observations_after", f"{url}/observations")
        observed = before.status_code == after.status_code == 200
        if allowed:
            self.check(case, response.status_code == 200 and observed
                       and after.json()["total"] == before.json()["total"] + 1,
                       "一般资料监控应真实执行并留运行观察")
            if response.status_code == 200:
                self.check_citation(case, response.json(), original, False)
        else:
            self.check(case, response.status_code in {403, 404, 409} and observed
                       and after.json()["total"] == before.json()["total"],
                       "改记合同后禁止旧监控重跑，且不新增运行观察")

    def history(self, receipts: tuple[JsonObject, ...], sales: dict[str, str]) -> None:
        for item in receipts:
            url = f"{ASSETS}/{item['id']}/history"
            response = self.get(f"R07.asset.{item['id']}", url)
            self.check("R07", response.status_code == 200 and response.json()["total"] >= 1,
                       "资产历史对获权本人应仍可查")
            if response.status_code == 200 and response.json()["items"]:
                event_id = response.json()["items"][0]["id"]
                detail = self.get(f"R07.event.{item['id']}", f"{url}/{event_id}")
                self.check("R07", detail.status_code == 200, "资产历史详情应仍可查")
            if item.get("guide_id"):
                target = f"{RULES}/{item['guide_id']}"
                for suffix in ("versions", "events"):
                    history = self.get(f"R07.m4.{item['guide_id']}.{suffix}", f"{target}/{suffix}")
                    self.check("R07", history.status_code == 200 and history.json()["total"] >= 1,
                               "M4 授权版本及事件历史应保留")
        if receipts:
            response = self.get("R08", f"{ASSETS}/{receipts[0]['id']}/history", auth=sales)
            self.check("R08", response.status_code in {403, 404}, "无权用户不能读取他人资产历史")
        else:
            self.not_run("R07–R08", "正向资产未创建")


def upload(
    probe: Scenario, manager: dict[str, str], filename: str, text: str, keyword: str, quote: str,
    *, named: bool = False,
) -> Original:
    site = probe.site
    space: int = site.seed["knowledge_space_id"]
    metadata: JsonObject = {"version": VERSION, "status": "ACTIVE", "scope_type": "COMPANY"}
    if named:
        metadata["scope_type"] = "USER"
        metadata["user_grants"] = [
            {"user_id": site.account(role)["user_id"], "access": "READ"}
            for role in ("商务专员", ROLE_CHAIR)
        ]
    response = site.client.post(f"{API}/knowledge/spaces/{space}/documents", headers=manager,
                                data={"metadata": json.dumps(metadata)},
                                files={"file": (filename, text.encode(), "text/markdown")})
    probe.trace(f"upload.{filename}", response)
    assert_status(response, 201)
    document_id: int = response.json()["id"]
    state = recognized(site.client, manager, document_id)
    print(f"RECOGNIZED {document_id} " + json.dumps(redact(state), ensure_ascii=False), flush=True)
    url = f"{DOCUMENTS}/{document_id}"
    public = probe.get(f"version.{filename}", url, auth=manager)
    assert_status(public, 200)
    version = public.json()["version"]
    assert isinstance(version, str) and version == VERSION
    return Original(document_id, space, filename, version, keyword, quote, state["pages"])


def verify_registered_purpose(
    probe: Scenario, sop: Original, manager: dict[str, str], sales: dict[str, str],
) -> None:
    answer = probe.query("Q04", sop, read_only=False)
    pending = probe.save("S03", answer, "guide", "回水复核待审批", allowed=True)
    active = probe.save("S04", answer, "guide", "回水复核可复用", allowed=True)
    monitor = probe.save("S05", answer, "monitor", "回水交接监控", allowed=True)
    if pending and active:
        probe.check("S03–S04", pending["guide_id"] != active["guide_id"],
                    "两次独立保存须可用各自指导书 ID 读回")
    if active:
        probe.approve("R01", active, allowed=True)
        probe.consume("R02", active, allowed=True)
    else:
        probe.not_run("R01–R02", "正向指导书未创建")
    if monitor:
        probe.run_monitor("R03", monitor, sop, allowed=True)
    else:
        probe.not_run("R03", "正向监控未创建")

    if not probe.purpose("P07", sop, manager, "contract", (204,)):
        probe.not_run("P08 Q05 S06–S08 R04–R08", "P07 改记未获 204")
        return
    probe.purpose("P08", sop, manager, "general", (409,))
    updated = probe.query("Q05", sop, read_only=True)
    probe.save("S06", answer, "guide", "回水复核待审批", allowed=False)
    probe.save("S07", answer, "guide", "回水复核旧标识另存", allowed=False)
    probe.save("S08", updated, "guide", "回水复核改记后另存", allowed=False)
    if pending:
        probe.approve("R04", pending, allowed=False)
    else:
        probe.not_run("R04", "待审指导书未创建")
    if active:
        probe.consume("R05", active, allowed=False)
    else:
        probe.not_run("R05", "可复用指导书未创建")
    if monitor:
        probe.run_monitor("R06", monitor, sop, allowed=False)
    else:
        probe.not_run("R06", "正向监控未创建")
    probe.history(tuple(item for item in (pending, active, monitor) if item), sales)


def test_document_purpose_controls_saving_and_existing_assets(
    open_client: OpenClient, isolated_env: dict[str, str],
) -> None:
    with open_client() as client:
        client.base_url = "https://testserver"
        site = sandbox(client, admin_token(client, isolated_env), "hx-document-purpose")
        probe = Scenario(site, site.sign_in(ROLE_CHAIR))
        manager = site.sign_in("商务专员")
        sales = site.sign_in("销售专员")
        billing = site.sign_in("财务专员")
        sop = upload(probe, manager, SOP_NAME, SOP, SOP_KEYWORD, SOP_LINE)
        contract = upload(probe, manager, CONTRACT_NAME, CONTRACT, CONTRACT_KEYWORD, CONTRACT_LINE, named=True)
        wait_for_template_indexes(client, {sop.id, contract.id})

        assert_status(probe.get("role.sales_reads_sop", sop.url, auth=sales), 200)
        assert_status(probe.get("role.billing_cannot_read_contract", contract.url, auth=billing), 403, 404)
        linked = probe.get("contract.real_ledger", f"{contract.url}/contract-link")
        assert_status(linked, 200)
        assert linked.json()["status"] == "LINKED" and linked.json()["contract_no"] == "HX-HT002"

        probe.purpose("P01", sop, manager, "general", (409, 422), reviewed=False)
        probe.purpose("P02", sop, manager, "general", (409,), version="用途查证合成旧版")
        probe.purpose("P03", sop, sales, "general", (403, 404))
        probe.purpose("P04", contract, billing, "general", (403, 404))
        probe.purpose("P05", contract, manager, "general", (409,))
        pending = probe.query("Q01", sop, read_only=True)
        ordinary_contract = probe.query("Q02", contract, read_only=True)
        probe.query("Q03", contract, read_only=True, auth=sales)
        probe.save("S01", pending, "guide", "未核规程不另存", allowed=False)
        probe.save("S02", ordinary_contract, "monitor", "合同查证不监控", allowed=False)
        if probe.purpose("P06", sop, manager, "general", (204,)):
            verify_registered_purpose(probe, sop, manager, sales)
        else:
            probe.not_run("P07–P08 Q04–Q05 S03–S08 R01–R08", "P06 用途登记未获 204")
    assert not probe.failures, "\n" + "\n".join(probe.failures)
