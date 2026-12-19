"""Spec-03 终审 F1/F2：同日应收同源与补录证据日期（AC-02 至 AC-05）。"""

from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from re import search
from typing import ClassVar

import anyio
import httpx
import pytest
import test_analytics_playbook_contract as playbook_contract
from knowledge_qa_support import MODEL_URL
from test_analytics_playbook_boundaries import publish_mapping_and_ruling
from test_analytics_playbook_contract import (
    COLLECTION,
    PRIVATE_AMOUNT,
    PRIVATE_FILE,
    PRIVATE_TEXT,
    RESTRICTED_NOTICE,
    PlaybookCase,
    formal_anchor,
    no_material,
    run_analysis,
)
from test_analytics_playbook_contract import model_traffic as model_traffic  # noqa: PLC0414
from test_analytics_playbook_contract import playbook_case as playbook_case  # noqa: PLC0414
from test_analytics_reports_contract import REPORTS, export_snapshot
from test_e2e_0_0_3 import bypass_loopback_proxy as bypass_loopback_proxy  # noqa: PLC0414
from test_mcp_enterprise_contract import (
    ANALYZE,
    METRICS,
    PUBLICATION,
    READINESS,
    RECEIVABLES,
    mcp_session,
    result_data,
    serve_http,
)

from app.modules.system import models as system_clock
from tests.test_analytics_overview_contract import OVERDUE, OVERVIEW, checked, read, read_list
from tests.test_ontology_mapping_contract import MAPPINGS, Cell, land_sheet
from tests.test_system_contract import API, MCP_TOKENS, JsonObject, mcp_token_payload, serialized

CHINA = timezone(timedelta(hours=8))
BUSINESS_DAY = date(2026, 12, 7)
AFTER_CHINA_MIDNIGHT = datetime(2026, 12, 6, 16, 30, tzinfo=UTC)
CHINA_NOON = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
EFFECTIVE, UNKNOWN, FUTURE = "HT-EFF-TODAY", "HT-EFF-UNKNOWN", "HT-EFF-FUTURE"
PENDING = "资料不足·待补依据"
REAL_SYNC_HTTP = httpx.HTTPTransport.handle_request
REAL_ASYNC_HTTP = httpx.AsyncHTTPTransport.handle_async_request


class BusinessClock(datetime):
    instant: ClassVar[datetime]

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        assert tz is not None, "经营用例须显式指定时区"
        return cls.instant.astimezone(tz)


@pytest.fixture(autouse=True)
def fixed_business_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    # 仅替换应用与样本取时的时钟，保留日期转换、正式持久化及 JWT 自身时钟。
    monkeypatch.setattr(BusinessClock, "instant", AFTER_CHINA_MIDNIGHT, raising=False)
    monkeypatch.setattr(system_clock, "datetime", BusinessClock)
    monkeypatch.setattr(playbook_contract, "datetime", BusinessClock)


def land_effectivity_cases(case: PlaybookCase) -> None:
    draft = read(case.client, case.admin, f"{MAPPINGS}/versions/{case.mapping}")["draft"]
    binding = next(item for item in draft["bindings"] if item["object"] == "contracts")
    table = binding["source"]["table_name"]
    binding["source"] = {"table_name": table}
    publish_mapping_and_ruling(case, draft)
    employee = case.employee
    department = read(case.client, employee.auth, f"{API}/auth/me")["dept_id"]
    fields = binding["fields"]
    rows = []
    for number, signed, amount in (
        (EFFECTIVE, "2026-12-06T16:00:00Z", 120),  # 北京时间业务日刚开始
        (UNKNOWN, None, 240),
        (FUTURE, "2026-12-07T16:00:00Z", 360),  # 北京时间下一业务日刚开始
    ):
        values: dict[str, Cell] = {
            "contract_no": number,
            "customer_no": "C-01",
            "contract_type": "framework",
            "signed_date": signed,
            "contract_amount": amount,
            "receivable_amount": amount,
            "payment_node": "验收后付款",
            "payment_trigger_date": "2026-12-02",
            "payment_due_date": "2026-12-05",
            "department_id": department,
            "owner_user_id": employee.id,
        }
        rows.append(tuple(values.get(field) for field in fields))
    assert "signed_date" in fields
    land_sheet(case.client, case.admin, table.removeprefix("raw_"), list(fields.values()), rows)


def route_model_traffic(case: PlaybookCase, monkeypatch: pytest.MonkeyPatch) -> None:
    # 复用确定性模型夹具，仅替换模型地址。官方 MCP SDK 的回环 TCP 连接正常发出。
    model_prefix = f"{MODEL_URL}/"

    def sync(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(model_prefix):
            request.read()
            return case.traffic.respond(request)
        return REAL_SYNC_HTTP(transport, request)

    async def async_(transport: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(model_prefix):
            await request.aread()
            return case.traffic.respond(request)
        return await REAL_ASYNC_HTTP(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_)


async def enterprise_results(origin: str, token: str) -> dict[str, JsonObject]:
    async with mcp_session("http-sse", origin, token) as session:
        return {
            tool: result_data(await session.call_tool(tool, arguments))
            for tool, arguments in (
                (RECEIVABLES, {}),
                (METRICS, {}),
                (ANALYZE, {"scene": COLLECTION, "business_date": BUSINESS_DAY.isoformat()}),
            )
        }


def overview_rows(overview: JsonObject) -> list[JsonObject]:
    return overview["receivables"] + overview.get("monitored_receivables", [])


def overdue_rows(rows: list[JsonObject]) -> dict[str, Decimal]:
    return {
        row["contract_no"]: Decimal(str(row["outstanding_amount"]))
        for row in rows
        if row["status"] == OVERDUE
    }


def check_receivable_details(rows: list[JsonObject], status_key: str, number_key: str) -> None:
    assert sorted(
        (row[number_key], row[status_key])
        for row in rows
        if row[number_key] in {EFFECTIVE, UNKNOWN, FUTURE}
    ) == [(EFFECTIVE, OVERDUE), (UNKNOWN, PENDING)]


def check_missing_contract_date(rows: list[JsonObject]) -> None:
    (unknown,) = [row for row in rows if row["contract_no"] == UNKNOWN]
    # 现有公开字段须明示签订或生效日期缺项，允许产品选择具体枚举名。
    missing = unknown["missing_items"]
    assert len(missing) == 1 and search(
        r"(?i)(?:signed|signing|signature|effectiv\w*|contract)[ _-]*(?:date|day|at)\b"
        r"|(?:签订|签署|生效).{0,4}日期",
        missing[0],
    ), missing


@pytest.mark.usefixtures("bypass_loopback_proxy")
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac02_ac05_same_day_receivables_use_one_effectivity_boundary(
    playbook_case: PlaybookCase, monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests
) -> None:
    case = playbook_case
    assert case.today == BUSINESS_DAY
    initial = read(case.client, case.chair.auth, OVERVIEW)
    assert overdue_rows(overview_rows(initial)) == {"HT-LATE": Decimal(450)}
    land_effectivity_cases(case)

    gate = read(case.client, case.admin, READINESS)
    assert gate["status"] == "yellow" and gate["warning_revision"]
    publication = case.client.put(
        PUBLICATION,
        headers=case.admin,
        json={
            "published": True,
            "confirm_warnings": True,
            "warning_revision": gate["warning_revision"],
        },
    )
    checked(publication, 204)
    route_model_traffic(case, monkeypatch)
    with serve_http() as origin:
        for actor, baseline in ((case.chair, 450), (case.employee, 0)):
            home = read(case.client, actor.auth, OVERVIEW)
            web = run_analysis(case, actor, COLLECTION)
            issued = case.client.post(
                MCP_TOKENS,
                headers=case.admin,
                json={
                    **mcp_token_payload(actor.id),
                    "expires_at": (AFTER_CHINA_MIDNIGHT + timedelta(hours=1)).isoformat(),
                },
            )
            checked(issued, 201)
            mcp = anyio.run(enterprise_results, origin, issued.json()["plain_token"])

            with subtests.test("同一业务日、映射和口径", account=actor.username):
                for surface in (web, *mcp.values()):
                    assert surface["business_date"] == BUSINESS_DAY.isoformat()
                    for key in ("mapping_version_id", "ruling_version_id"):
                        assert home[key] is not None and surface[key] == home[key]
                assert home["mapping_version_id"] != case.mapping

            for tool, result in mcp.items():
                with subtests.test("黄灯逐次保留签收缺口和限制", account=actor.username, tool=tool):
                    (warning,) = [
                        item
                        for item in result["warnings"]
                        if isinstance(item, dict) and item.get("code") == "missing_receipt_date"
                    ]
                    assert "签收" in warning["message"] and "签收" in warning["limitation"]
                    assert warning["limitation"] in result["limitations"]

            total = baseline + 120
            expected_red = {EFFECTIVE: Decimal(120)}
            if baseline:
                expected_red["HT-LATE"] = Decimal(baseline)
            for name, rows in (
                ("Web 概览", overview_rows(home)),
                (RECEIVABLES, mcp[RECEIVABLES]["rows"]),
            ):
                with subtests.test("逐单状态", account=actor.username, surface=name):
                    check_receivable_details(rows, "status", "contract_no")
                with subtests.test("逐单判红和金额", account=actor.username, surface=name):
                    assert overdue_rows(rows) == expected_red
                with subtests.test("明列合同日期缺项", account=actor.username, surface=name):
                    check_missing_contract_date(rows)

            with subtests.test("逾期汇总", account=actor.username, surface=METRICS):
                (metric,) = [
                    row for row in mcp[METRICS]["metrics"] if row["code"] == "overdue_receivables"
                ]
                assert Decimal(str(metric["value"])) == total

            for name, analysis in (("Web 归因", web), (ANALYZE, mcp[ANALYZE])):
                with subtests.test("逐单、排除和逾期汇总", account=actor.username, surface=name):
                    check_receivable_details(analysis["rows"], "category", "number")
                    assert FUTURE not in serialized(analysis)
                    assert Decimal(str(analysis["metrics"]["overdue_receivables"])) == total
                    assert {
                        row["number"]: Decimal(str(row["facts"]["未收金额"]))
                        for row in analysis["rows"]
                        if row["category"] == OVERDUE
                    } == expected_red
                    assert any(
                        isinstance(warning, str)
                        and UNKNOWN in warning
                        and "日期" in warning
                        and ("生效" in warning or "签订" in warning or "签署" in warning)
                        for warning in analysis["warnings"]
                    )

            if actor == case.employee:
                with subtests.test("仅本人范围及受限合同依据"):
                    for analysis in (web, mcp[ANALYZE]):
                        formal_anchor(analysis, case.documents["public"])
                    for result in (home, *mcp.values(), web):
                        no_material(
                            serialized(result),
                            "HT-LATE",
                            PRIVATE_FILE,
                            PRIVATE_TEXT,
                            PRIVATE_AMOUNT,
                        )
                    assert (
                        web["evidence_notice"]
                        == mcp[ANALYZE]["evidence_notice"]
                        == RESTRICTED_NOTICE
                    )


def check_raw_timestamp(value: str, instant: datetime) -> None:
    actual = datetime.fromisoformat(value)
    assert actual == instant and actual.utcoffset() == timedelta(0)


def test_ac02_ac03_ac04_supplement_preserves_timestamp_and_china_business_date(
    playbook_case: PlaybookCase, subtests: pytest.Subtests
) -> None:
    case = playbook_case
    client, actor = case.client, case.chair
    assert case.today == BUSINESS_DAY
    path = f"{OVERVIEW}/receivables/{case.contract_record}/supplement"
    saved_reports: list[tuple[str, JsonObject]] = []
    for version, (time_case, instant, amount) in enumerate(
        (
            ("北京时间凌晨，UTC 仍是前一日", AFTER_CHINA_MIDNIGHT, 1250),
            ("北京时间日间，两地同日", CHINA_NOON, 1275),
        ),
        start=1,
    ):
        BusinessClock.instant = instant
        explanation = f"财务已核对第 {version} 版结算台账及付款日期。"
        supplement = {
            "payment_node": "验收后付款",
            "due_date": "2026-12-06",
            "confirmed_amount": amount,
            "explanation": explanation,
        }
        if version == 1:
            with subtests.test("无补录权限的员工仍返回 403"):
                checked(client.put(path, headers=case.employee.auth, json=supplement), 403)
        checked(client.put(path, headers=actor.auth, json=supplement), 204)
        (home,) = [
            row
            for row in overview_rows(read(client, actor.auth, OVERVIEW))
            if row["contract_no"] == "HT-88"
        ]
        history = read_list(client, actor.auth, f"{path}/history")
        current = next(row for row in history if row["version"] == version)
        run = run_analysis(case, actor, COLLECTION)
        saved = client.post(
            REPORTS,
            headers=actor.auth,
            json={
                "analysis_id": run["analysis_id"],
                "title": f"回款结算依据核对第 {version} 版",
            },
        )
        checked(saved, 201)
        report_path = f"{REPORTS}/{saved.json()['id']}"
        snapshot = read(client, actor.auth, report_path)["snapshot"]
        saved_reports.append((report_path, snapshot))

        with subtests.test("跟踪有权补录、金额、零附件及原始时间戳", sample=time_case):
            assert (
                home["status"] == OVERDUE
                and Decimal(str(home["outstanding_amount"])) == amount - 50
            )
            assert current["attachments"] == [] and current["explanation"] == explanation
            assert home["source"]["label"] == "人工补录说明"
            for source in (home["source"], current):
                assert source["username"] == actor.username
                check_raw_timestamp(source["created_at"], instant)

        # 首页的公开补录来源由页面按北京时间渲染。归因和报告事实已包含可读日期。
        home_day = datetime.fromisoformat(home["source"]["created_at"]).astimezone(CHINA).date()
        assert home_day == BUSINESS_DAY
        for name, result in (("Web 归因", run), ("新报告快照", snapshot)):
            (fact,) = [row for row in result["rows"] if row["number"] == "HT-88"]
            (evidence,) = [
                row
                for row in result["evidence"]
                if row["kind"] == "settlement" and row["contract_no"] == "HT-88"
            ]
            with subtests.test("证据保留同一补录记录及原始瞬间", sample=time_case, surface=name):
                assert (evidence["username"], evidence["version"], evidence["explanation"]) == (
                    actor.username,
                    version,
                    explanation,
                )
                check_raw_timestamp(evidence["created_at"], instant)
            with subtests.test("证据文字和首页同为北京时间业务日", sample=time_case, surface=name):
                assert fact["facts"]["结算依据"] == f"人工补录说明（{actor.username}，{home_day}）"

    with subtests.test("第二版补录后，既有快照及导出仍是各自保存时的值"):
        assert saved_reports[0][1] != saved_reports[1][1]
        for path, before in saved_reports:
            assert read(client, actor.auth, path)["snapshot"] == before
            assert export_snapshot(case, path) == before
