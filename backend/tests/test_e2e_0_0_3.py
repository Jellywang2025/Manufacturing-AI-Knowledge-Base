"""#24 · AC-01—AC-07，同厂的公开 HTTP、MCP 和可选真实 Chrome 联测。"""

import asyncio
import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from shutil import which
from subprocess import run
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from knowledge_qa_support import ask, question_url
from test_analytics_playbook_contract import (
    COLLECTION,
    FULFILLMENT,
    PRIVATE_AMOUNT,
    PRIVATE_FILE,
    PRIVATE_TEXT,
    RESTRICTED_NOTICE,
    RUNS,
    active_version,
    contract_original,
    no_material,
    upload_evidence,
)
from test_analytics_reports_contract import REPORTS, SHARE_ACTION
from test_contract_link_transfer_contract import contract_records
from test_fde_checklist_contract import ARCHIVE, CHECKLISTS, ITEMS
from test_knowledge_library_contract import Member, create_space, document_url, user_access
from test_mcp_enterprise_contract import (
    ANALYZE,
    GOVERNANCE_TOOL,
    METRICS,
    ORDERS,
    PUBLICATION,
    READ_TOOLS,
    READINESS,
    RECEIVABLES,
    SEARCH,
    SSE,
    WRITE_TOOL,
    LocalModelTraffic,
    anchor_locations,
    assert_tool_denied,
    mcp_session,
    numbered_qa_materials,
    result_data,
    serve_http,
)
from test_mcp_enterprise_contract import local_model as local_model  # noqa: PLC0414
from test_mcp_fde_contract import (
    DRAFT_TOOLS,
    DRAFTS,
    FDE_MESSAGES,
    FDE_SSE,
    GAP_BATCH,
    ITEM_EDIT,
    ITEM_LIST,
    NOTE,
    QUALITY,
    TOKENS,
    Credential,
    call_message,
    direct,
    expiry,
    fde_session,
)

from tests.test_analytics_overview_contract import (
    BUSINESS_TZ,
    CONFLICT,
    DELAYED,
    DIFFERENT,
    INSUFFICIENT,
    MANUAL,
    ORDER_FIRST,
    OVERDUE,
    OVERVIEW,
    PAID,
    PAYMENT_FIRST,
    PREFERENCE,
    SETTINGS,
    SHORT,
    SUPPLEMENT_AUDIT,
    TERM,
    TRIGGER,
    UNSIGNED,
    UPCOMING,
    Account,
    account,
    checked,
    land_case,
    orders,
    read,
    read_list,
    receivables,
    supplement_path,
)
from tests.test_data_gap_contract import GAPS, RECEIPT, gap_payload
from tests.test_ingestion_quality_contract import run_quality_check
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, validate
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    MCP_TOKENS,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    create_department,
    create_role,
    create_workspace,
    headers,
    mcp_token_payload,
    role_payload,
    serialized,
)

REPORT_TITLE = "海川设备回款复盘（合成案例）"
INTERNAL_MARKER = "FDE-INTERNAL-S5-QINGHE"
BROWSER_WIDTHS = (1440, 960, 760)
BROWSER_STATES = {
    "red": {"publication"},
    "yellow": {
        "publication",
        "order-detail",
        "receipt-history",
        "analysis-evidence",
        "report-share-warning",
        "report-recipient",
        "governance-token-form",
        "governance-review",
        "governance-decided",
    },
    "green": {"publication"},
}
SHIPMENT_COLUMNS = [
    "shipment_no",
    "sales_order_no",
    "shipped_quantity",
    "shipped_date",
    "customer_signed_at",
    "signed_quantity",
]


def confirm_delivery(
    client: TestClient,
    owner: Account,
    departments: tuple[ObjectId, ObjectId],
    mapping: ObjectId,
    batch: ObjectId,
    day: str,
) -> ObjectId:
    sales, finance = departments
    result = client.post(
        RULINGS,
        headers=owner.auth,
        json={
            "name": "交付数量裁决",
            "metric_code": "delivered_quantity",
            "owner_user_id": owner.id,
            "mapping_version_id": mapping,
            "batch_id": batch,
            "positions": [
                {"department_id": sales, "method": SHIP},
                {"department_id": finance, "method": SIGN},
            ],
        },
    )
    checked(result, 201)
    return active_version(
        client, owner.auth, f"{RULINGS}/{result.json()['id']}", SHIP, date.fromisoformat(day)
    )


def checked_orders(data: JsonObject, promised: str) -> None:
    by_order = orders(data)
    for number, labels, shipment, unshipped, difference in (
        ("0007", {DELAYED, DIFFERENT}, "SH-101", 30, 5),
        ("0012", {SHORT, DIFFERENT}, "SH-102", 5, 5),
        ("0019", {UNSIGNED}, "SH-103", 0, None),
    ):
        row = by_order[number]
        assert set(row["labels"]) == labels
        assert Decimal(str(row["unshipped_quantity"])) == unshipped
        (outbound,) = row["shipments"]
        assert outbound["shipment_no"] == shipment
        actual = outbound["difference_quantity"]
        assert (None if actual is None else Decimal(str(actual))) == difference
    assert by_order["0007"]["promised_date"] == promised
    assert "未生效参考函件" in serialized(by_order["0007"]["reference_letters"])
    work = next(row for row in data["work_orders"] if row["work_order_no"] == "WO-01")
    assert Decimal(str(work["unallocated_quantity"])) == 10
    assert work["unallocated_label"] == "分配待定"


def node_environment() -> dict[str, str]:
    system = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "APPDATA",
        "LOCALAPPDATA",
        "USERPROFILE",
        "HOME",
        "LANG",
        "LC_ALL",
        "SYSTEMDRIVE",
    }
    return {key: value for key, value in os.environ.items() if key.upper() in system}


def validate_browser_evidence(
    evidence: JsonObject,
    run_id: str,
    build: dict[str, str],
    phase: str,
    width: int,
    report_id: ObjectId | None = None,
) -> None:
    assert phase in BROWSER_STATES and width in BROWSER_WIDTHS, "未知 Chrome 阶段或视口"
    assert evidence.get("runId") == run_id, "Chrome 证据属于其他运行"
    assert evidence.get("build") == build, "Chrome 加载的构建与本轮构建不符"
    assert (evidence.get("phase"), evidence.get("width")) == (phase, width), "Chrome 阶段或视口不符"
    assert re.fullmatch(r"\d+\.\d+\.\d+\.\d+", evidence["chrome"]), "缺少 Chrome 版本"
    assert evidence["failures"] == [], f"{phase}/{width} 有未完成的浏览器操作"
    readings = evidence["readings"]
    assert len(readings) == len(BROWSER_STATES[phase]), f"{phase}/{width} 缺少量测"
    assert {row["step"] for row in readings} == BROWSER_STATES[phase], "Chrome 量测场景不完整"
    expected_checkpoints = {f"publication:{phase}"}
    if phase == "yellow":
        assert report_id is not None, "黄灯联测须绑定本视口独立报告"
        decision = "confirmed" if width == 760 else "rejected"
        expected_checkpoints.update(
            (
                "overview:order-then-receivable-and-reload",
                "analysis:official-page-and-anchor",
                "share:before-denied",
                "share:without-confirmation-denied",
                "share:after-cancel-denied",
                f"share:confirmed-and-projected:{report_id}",
                "governance:employee-denied",
                f"governance:{decision}",
            )
        )
    assert sorted(evidence["checkpoints"]) == sorted(expected_checkpoints), "浏览器业务检查点不齐"
    for row in readings:
        geometry = row["geometry"]
        assert geometry["viewport"] == geometry["documentWidth"] == width, "实际页面宽度不符"
        assert geometry["overflow"] == geometry["devCopy"] == [], "页面溢出或出现开发文案"
        assert geometry["weights"] == ["400", "500", "600"], "页面字重不符"
        assert geometry["roleWeights"] == {
            "title": "600",
            "body": "400",
            "activeNavigation": "500",
        }, "标题、正文或当前导航的计算字重不符"


@dataclass
class ChromeRun:
    pnpm: str
    frontend: Path
    output: Path
    run_id: str
    build: dict[str, str]
    environment: dict[str, str]
    phases: list[str] = field(default_factory=list)

    def check(
        self,
        origin: str,
        chair: Account,
        employee: Account,
        admin_name: str,
        phase: str,
        *,
        drafts: list[JsonObject] | None = None,
        reports: list[JsonObject] | None = None,
    ) -> None:
        assert phase in BROWSER_STATES and phase not in self.phases
        environment = {
            **self.environment,
            "MAKB_E2E_CHILD_MODE": "chrome",
            "MAKB_E2E_ORIGIN": origin,
            "MAKB_E2E_CHAIR": chair.username,
            "MAKB_E2E_EMPLOYEE": employee.username,
            "MAKB_E2E_EMPLOYEE_PASSWORD": EMPLOYEE_PASSWORD,
            "MAKB_E2E_ADMIN": admin_name,
            "MAKB_E2E_ADMIN_PASSWORD": CHANGED_PASSWORD,
            "MAKB_E2E_WORKSPACE": str(chair.workspace),
            "MAKB_E2E_REFERENCE_REPORT": REPORT_TITLE,
            "MAKB_E2E_REPORTS": json.dumps(reports or []),
            "MAKB_E2E_DRAFT_URLS": json.dumps([row["review_url"] for row in drafts or []]),
            "MAKB_E2E_PHASE": phase,
            "MAKB_E2E_RUN_ID": self.run_id,
            "MAKB_E2E_ARTIFACTS": str(self.output),
            "MAKB_E2E_BUILD": json.dumps(self.build),
        }
        result = run(
            [
                self.pnpm,
                "test",
                "--config",
                str(self.output / "vitest.config.mjs"),
                "--maxWorkers=1",
                "analytics-e2e-chrome.test.tsx",
            ],
            cwd=self.frontend,
            env=environment,
            check=False,
            timeout=330,
        )
        print(f"Chrome {phase}: exit={result.returncode}")
        assert result.returncode == 0, (
            f"正式 Chrome {phase} 退出 {result.returncode}，见 {self.output}"
        )
        expected = {f"{phase}-{width}.json" for width in BROWSER_WIDTHS}
        assert {path.name for path in self.output.glob(f"{phase}-*.json")} == expected, (
            "阶段文件不齐"
        )
        for width in BROWSER_WIDTHS:
            evidence = json.loads(
                (self.output / f"{phase}-{width}.json").read_text(encoding="utf-8")
            )
            report_id = reports[BROWSER_WIDTHS.index(width)]["id"] if reports else None
            validate_browser_evidence(evidence, self.run_id, self.build, phase, width, report_id)
        self.phases.append(phase)


def prepare_chrome(monkeypatch: pytest.MonkeyPatch) -> ChromeRun:
    assert os.environ.get("MAKB_E2E_MODE") == "chrome", "正式模式仅接受 MAKB_E2E_MODE=chrome"
    environment = node_environment()
    for key in ("MAKB_E2E_CHROME", "MAKB_E2E_PLAYWRIGHT", "MAKB_E2E_ARTIFACTS"):
        value = os.environ.get(key)
        assert value, f"正式 Chrome 缺少 {key}"
        environment[key] = str(Path(value).resolve())
    assert Path(environment["MAKB_E2E_CHROME"]).is_file(), "Chrome 可执行文件不存在"
    assert Path(environment["MAKB_E2E_PLAYWRIGHT"]).exists(), "Playwright 模块不存在"
    pnpm = which("pnpm.cmd" if os.name == "nt" else "pnpm")
    assert pnpm, "正式 Chrome 需要前端锁定依赖及 pnpm"
    frontend = Path(__file__).resolve().parents[2] / "frontend"
    run_id = uuid4().hex
    output = Path(environment["MAKB_E2E_ARTIFACTS"]) / run_id
    output.mkdir(parents=True, exist_ok=False)
    (output / "vitest.config.mjs").write_text(
        "export default { test: { environment: 'node' } };\n", encoding="utf-8"
    )
    dist = output / "production"
    with (output / "build.log").open("wb") as log:
        result = run(
            [pnpm, "build", "--outDir", str(dist)],
            cwd=frontend,
            env=environment,
            stdout=log,
            stderr=log,
            timeout=180,
            check=False,
        )
    print(f"Chrome build: exit={result.returncode}，证据目录 {output}", flush=True)
    assert result.returncode == 0, "当前源码生产构建失败，请查看 build.log"
    index = (dist / "index.html").read_bytes()
    (entry,) = re.findall(rb'<script[^>]+src="(/assets/[^"/]+\.js)"', index)
    entry_path = entry.decode("ascii")
    build = {
        "index": sha256(index).hexdigest(),
        "entry": entry_path,
        "script": sha256((dist / entry_path.lstrip("/")).read_bytes()).hexdigest(),
    }
    (output / "build.json").write_text(json.dumps(build, indent=2), encoding="utf-8")
    # 应用和实际 Chrome 只读本轮新构建，忽略工作树 dist 和以前的制品。
    monkeypatch.setenv("FRONTEND_DIST_DIR", str(dist))
    return ChromeRun(pnpm, frontend, output, run_id, build, environment)


@pytest.mark.parametrize(
    ("key", "replacement", "reason"),
    [
        ("runId", "old-run", "属于其他运行"),
        ("build", {"index": "old-index"}, "构建与本轮构建不符"),
        ("phase", None, "阶段或视口不符"),
        ("width", 1200, "阶段或视口不符"),
        ("readings", [], "缺少量测"),
        ("checkpoints", [], "业务检查点不齐"),
    ],
)
def test_ac07_rejects_wrong_browser_evidence(key: str, replacement: object, reason: str) -> None:
    build = {"index": "current-index", "entry": "/assets/index.js", "script": "current-script"}
    evidence: JsonObject = {
        "runId": "current-run",
        "build": build,
        "phase": "red",
        "width": 1440,
        "chrome": "158.0.8127.108",
        "failures": [],
        "checkpoints": ["publication:red"],
        "readings": [
            {
                "step": "publication",
                "geometry": {
                    "viewport": 1440,
                    "documentWidth": 1440,
                    "overflow": [],
                    "devCopy": [],
                    "weights": ["400", "500", "600"],
                    "roleWeights": {"title": "600", "body": "400", "activeNavigation": "500"},
                },
            }
        ],
    }
    validate_browser_evidence(evidence, "current-run", build, "red", 1440)
    with pytest.raises(AssertionError, match=reason):
        validate_browser_evidence({**evidence, key: replacement}, "current-run", build, "red", 1440)


@pytest.fixture
def bypass_loopback_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    # 官方 MCP HTTP/SSE 工厂读取环境代理。只在本票用例内补充实际回环地址。
    names = [name for name in os.environ if name.lower() == "no_proxy"] or ["NO_PROXY"]
    for name in names:
        existing = os.environ.get(name, "")
        if {"*", "127.0.0.1"}.isdisjoint(entry.strip() for entry in existing.split(",")):
            monkeypatch.setenv(name, f"{existing},127.0.0.1" if existing else "127.0.0.1")


@pytest.mark.slow
@pytest.mark.usefixtures("bypass_loopback_proxy")
def test_ac01_through_ac06_order_to_cash_public_journey(
    open_client: OpenClient, isolated_env: dict[str, str], local_model: LocalModelTraffic
) -> None:
    order_to_cash_public_journey(open_client, isolated_env, local_model)


@pytest.mark.slow
@pytest.mark.skipif("MAKB_E2E_MODE" not in os.environ, reason="普通模式未启用正式 Chrome 验收")
@pytest.mark.usefixtures("bypass_loopback_proxy")
def test_ac07_chrome_order_to_cash_public_journey(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    local_model: LocalModelTraffic,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chrome = prepare_chrome(monkeypatch)
    order_to_cash_public_journey(open_client, isolated_env, local_model, chrome)
    assert chrome.phases == list(BROWSER_STATES), "正式 Chrome 三阶段必须全部完成"


def order_to_cash_public_journey(
    open_client: OpenClient,
    isolated_env: dict[str, str],
    local_model: LocalModelTraffic,
    chrome: ChromeRun | None = None,
) -> None:
    """从同一组真实落仓单据读回业务变化，并验证两个 MCP 服务面。"""
    today = datetime.now(BUSINESS_TZ).date()

    def day(offset: int) -> str:
        return (today + timedelta(days=offset)).isoformat()

    with open_client() as client:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "e2e-pump", "青禾设备制造（合成案例）")["id"]
        foreign = create_workspace(client, token, "e2e-foreign", "隔离对照工厂")["id"]
        admin, other = headers(token, workspace), headers(token, foreign)
        sales = create_department(client, admin, "销售部")["id"]
        branch = create_department(client, admin, "销售跟单组", sales)["id"]
        finance = create_department(client, admin, "财务部")["id"]
        permissions = {
            "analytics:overview:read",
            "analytics:playbook:read",
            "analytics:report:read",
            "analytics:metric:receivables",
            "knowledge:read",
        }

        def role(
            scope: str,
            code: str,
            *,
            custom: list[ObjectId] | None = None,
            extra: tuple[str, ...] = (),
        ) -> ObjectId:
            payload = role_payload(
                scope, custom_dept_ids=custom, permissions=sorted(permissions | set(extra))
            )
            return create_role(client, admin, {**payload, "code": code, "name": code})["id"]

        chair = account(
            client,
            admin,
            "e2e_chair",
            finance,
            [
                role(
                    "ALL",
                    "e2e-chair",
                    extra=(
                        "analytics:settlement:supplement",
                        "knowledge:manage",
                        "knowledge:upload",
                        "ontology:ruling:read",
                        "ontology:ruling:create",
                        "ontology:ruling:confirm",
                        "ontology:mapping:read",
                        "mcp:publish",
                        "ingestion:gap:read",
                    ),
                )
            ],
        )
        manager = account(
            client, admin, "e2e_manager", sales, [role("DEPT_AND_CHILD", "e2e-manager")]
        )
        department = account(
            client, admin, "e2e_department", sales, [role("DEPT_ONLY", "e2e-department")]
        )
        custom = role("CUSTOM_DEPT", "e2e-sales", custom=[sales])
        custom_reader = account(client, admin, "e2e_custom", finance, [custom])
        own = role("SELF_ONLY", "e2e-own")
        employee = account(client, admin, "e2e_employee", branch, [own])
        union = account(
            client,
            admin,
            "e2e_union",
            finance,
            [custom, own],
        )

        red = read(client, admin, READINESS)
        assert red["status"] == "red" and not red["published"] and red["blockers"]
        checked(client.put(PUBLICATION, headers=admin, json={"published": True}), 409)
        print("AC-05 red: 阻断发布，公开入口列出阻断项")
        admin_name = isolated_env["BOOTSTRAP_FDE_ADMIN_USERNAME"]
        if chrome is not None:
            with serve_http() as origin:
                chrome.check(origin, chair, employee, admin_name, "red")
        mapping, _, _ = land_case(
            client,
            admin,
            today,
            [
                (manager.id, sales),
                (employee.id, branch),
                (chair.id, finance),
                (union.id, finance),
            ],
        )
        # 体检使用仓库正式的出库表名。分析引用同一批出库原单及签收缺口。
        batch = land_sheet(
            client,
            admin,
            "shipments",
            SHIPMENT_COLUMNS,
            [
                ("SH-101", "0007", 30, day(-6), day(-5), 25),
                ("SH-102", "0012", 45, day(-6), day(-5), 40),
                ("SH-103", "0019", 55, day(-6), None, None),
            ],
        )
        mapping_draft = deepcopy(mapping["draft"])
        bind_source(mapping_draft, "shipments", "shipments", batch)
        mapping = activate(client, admin, mapping_draft)
        ruling = confirm_delivery(client, chair, (sales, finance), mapping["id"], batch, day(-20))
        assert read(client, admin, f"{API}/ingestion/batches/{batch}")["row_count"] == 3

        original = read(client, chair.auth, OVERVIEW)
        assert original["priority"] == ORDER_FIRST
        assert (original["mapping_version_id"], original["ruling_version_id"]) == (
            mapping["id"],
            ruling,
        )
        checked(
            client.put(PREFERENCE, headers=chair.auth, json={"priority": PAYMENT_FIRST}), 200, 204
        )
        assert read(client, chair.sign_in(client), OVERVIEW)["priority"] == PAYMENT_FIRST
        assert read(client, employee.sign_in(client), OVERVIEW)["priority"] == ORDER_FIRST
        checked_orders(original, day(-3))
        assert SHORT not in orders(original)["ORD-08"]["labels"]
        checked(client.put(SETTINGS, headers=admin, json={"warning_days": 15}), 200, 204)
        assert SHORT in orders(read(client, chair.auth, OVERVIEW))["ORD-08"]["labels"]
        assert read(client, other, OVERVIEW)["warning_days"] == 7
        checked(client.put(SETTINGS, headers=admin, json={"warning_days": 7}), 200, 204)
        print("AC-01: 登录偏好、四标签、缺签收、未生效函件、工单余量及预警配置已读回")

        before = receivables(original)
        assert {
            key: before[key]["status"]
            for key in (
                "HT-77",
                "HT-88",
                "HT-TRIGGER",
                "HT-LATE",
                "HT-TODAY",
                "HT-PAID",
            )
        } == {
            "HT-77": INSUFFICIENT,
            "HT-88": INSUFFICIENT,
            "HT-TRIGGER": INSUFFICIENT,
            "HT-LATE": OVERDUE,
            "HT-TODAY": UPCOMING,
            "HT-PAID": PAID,
        }
        assert TERM in before["HT-77"]["missing_items"] and before["HT-77"]["due_date"] is None
        assert {TERM, CONFLICT} <= set(before["HT-88"]["missing_items"])
        assert TRIGGER in before["HT-TRIGGER"]["missing_items"]
        (ht77,) = contract_records(client, chair.auth, "HT-77")
        path77 = supplement_path(ht77)
        first = {"due_date": day(-2), "explanation": "财务与客户核对了余款到期日。"}
        checked(client.put(path77, headers=employee.auth, json=first), 403)
        assert receivables(read(client, chair.auth, OVERVIEW))["HT-77"] == before["HT-77"]
        checked(client.put(path77, headers=chair.auth, json=first), 204)
        after = receivables(read(client, chair.auth, OVERVIEW))["HT-77"]
        assert (after["status"], Decimal(str(after["outstanding_amount"]))) == (OVERDUE, 700)
        assert (after["source"]["label"], after["source"]["user_id"]) == (MANUAL, chair.id)
        assert datetime.fromisoformat(after["source"]["created_at"]).tzinfo is not None
        print("AC-02: 缺资料保持待补、越权补录拒绝、零附件使 HT-77 转逾期 700")

        full, staff = [Member(actor.id, actor.username, actor.auth) for actor in (chair, employee)]
        documents = create_space(client, admin, "海川合同正式依据", [full, staff])
        public = upload_evidence(
            client,
            full,
            documents,
            "HT-88",
            "海川合同.pdf",
            ("合同总金额：1200元",),
            "contract_total",
            staff,
        )
        private = upload_evidence(
            client,
            full,
            documents,
            "HT-88",
            PRIVATE_FILE,
            (f"合同总金额：{PRIVATE_AMOUNT}元", PRIVATE_TEXT),
            "contract_total",
        )
        checked(client.get(private.url, headers=employee.auth), 403, 404)
        custom_orders = set(orders(read(client, custom_reader.auth, OVERVIEW)))
        union_orders = set(orders(read(client, union.auth, OVERVIEW)))
        assert "0007" in custom_orders and "0030" not in custom_orders
        assert union_orders == custom_orders | {"0030"}
        assert {"0012", "0019"}.isdisjoint(union_orders)
        assert (
            read(client, union.auth, OVERVIEW)["orders"]
            != read(client, custom_reader.auth, OVERVIEW)["orders"]
        )
        for actor, expected in (
            (chair, 165),
            (manager, 155),
            (department, 150),
            (custom_reader, 150),
            (employee, 5),
            (union, 160),
        ):
            result = client.post(
                RUNS, headers=actor.auth, json={"scene": FULFILLMENT, "business_date": day(0)}
            )
            checked(result, 200, 201)
            material = result.json()
            assert Decimal(str(material["metrics"]["unshipped_quantity"])) == expected
            assert (material["mapping_version_id"], material["ruling_version_id"]) == (
                mapping["id"],
                ruling,
            )
            assert material["checks"] and all(item["passed"] for item in material["checks"])
            assert material["chart"]["series"]
        payload = {"scene": COLLECTION, "business_date": day(0)}
        full_result = client.post(RUNS, headers=chair.auth, json=payload)
        checked(full_result, 200, 201)
        original_run = full_result.json()
        assert PRIVATE_AMOUNT in serialized(local_model[-1]).replace(",", "")
        assert private.id in {row.get("document_id") for row in original_run["evidence"]}
        assert Decimal(str(original_run["metrics"]["overdue_receivables"])) == 1150
        start = len(local_model)
        employee_run = client.post(RUNS, headers=employee.auth, json=payload)
        checked(employee_run, 200, 201)
        limited = employee_run.json()
        assert limited["evidence_notice"] == RESTRICTED_NOTICE
        assert public.id in {row.get("document_id") for row in limited["evidence"]}
        assert private.id not in {row.get("document_id") for row in limited["evidence"]}
        assert local_model[start:] and "HT-88" in serialized(local_model[start:])
        no_material(
            serialized(limited) + serialized(local_model[start:]),
            PRIVATE_FILE,
            PRIVATE_AMOUNT,
            PRIVATE_TEXT,
        )
        for sql in (
            "UPDATE main.raw_overview_sales_orders SET order_quantity=0",
            'SELECT "责任人编号" FROM main.raw_overview_sales_orders',
        ):
            checked(
                client.post(RUNS, headers=employee.auth, json={**payload, "sql": sql}),
                400,
                403,
                422,
            )
        print("AC-03: 五档范围，销售部 0007 与本人 0030 同时可见，范围外 0012/0019 排除")

        saved = client.post(
            REPORTS,
            headers=chair.auth,
            json={"title": REPORT_TITLE, "analysis_id": original_run["analysis_id"]},
        )
        checked(saved, 200, 201)
        report_id = saved.json()["id"]
        report = f"{REPORTS}/{report_id}"
        snapshot = read(client, chair.auth, report)["snapshot"]
        assert snapshot["generated_at"] and snapshot["batch_ids"] and snapshot["warnings"]
        assert snapshot["ruling_version_id"] == ruling
        assert report_id not in {row["id"] for row in read_list(client, employee.auth, REPORTS)}
        checked(client.get(report, headers=employee.auth), 403, 404)
        target = {"user_ids": [employee.id], "department_ids": []}
        audit_before = {row["id"] for row in read_list(client, admin, AUDIT_LOGS)}
        warning = client.post(f"{report}/share", headers=chair.auth, json=target)
        checked(warning, 409, 428)
        assert "受限" in warning.text and "确认" in warning.text
        checked(client.get(report, headers=employee.auth), 403, 404)
        checked(
            client.post(
                f"{report}/share",
                headers=chair.auth,
                json={**target, "acknowledge_restricted": True},
            ),
            200,
            204,
        )
        projected = read(client, employee.sign_in(client), report)
        assert projected["id"] == report_id and projected["snapshot"] is None
        assert "超出当前可查范围" in projected["data_notice"]
        no_material(serialized(projected), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
        checked(client.get(report, headers=manager.auth), 403, 404)
        checked(client.get(report, headers=other), 403, 404)
        checked(client.get(private.url, headers=employee.auth), 403, 404)
        shares = [
            row
            for row in read_list(client, admin, AUDIT_LOGS)
            if row["id"] not in audit_before and row["action"] == SHARE_ACTION
        ]
        assert [(row["user_id"], row["resource_id"]) for row in shares] == [(chair.id, report_id)]
        corrected = {"due_date": day(3), "explanation": "客户确认了修订后的回款日期。"}
        checked(client.put(path77, headers=chair.auth, json=corrected), 204)
        corrected77 = receivables(read(client, chair.auth, OVERVIEW))["HT-77"]
        assert corrected77["status"] == UPCOMING
        history = sorted(
            read_list(client, chair.auth, f"{path77}/history"), key=lambda row: row["version"]
        )
        assert [(row["due_date"], row["attachment_ids"]) for row in history] == [
            (day(-2), []),
            (day(3), []),
        ]
        (ht88,) = contract_records(client, chair.auth, "HT-88")
        path88 = supplement_path(ht88)
        assert before["HT-88"]["outstanding_amount"] is None
        assert read_list(client, chair.auth, f"{path88}/history") == []
        resolution = {
            "due_date": day(-1),
            "payment_node": "验收后付款",
            "confirmed_amount": "1250",
            "explanation": "已核实原台账 1200 元与 1300 元的冲突，结算依据确认 1250 元。",
        }
        checked(client.put(path88, headers=chair.auth, json=resolution), 204)
        balances = receivables(read(client, chair.sign_in(client), OVERVIEW))
        resolved = balances["HT-88"]
        assert (resolved["status"], resolved["due_date"], resolved["missing_items"]) == (
            OVERDUE,
            day(-1),
            [],
        )
        assert resolved["payment_node"] == resolution["payment_node"]
        assert (Decimal(resolved["paid_amount"]), Decimal(resolved["outstanding_amount"])) == (
            50,
            1200,
        )
        source = resolved["source"]
        assert (source["label"], source["user_id"], source["username"]) == (
            MANUAL,
            chair.id,
            chair.username,
        )
        assert datetime.fromisoformat(source["created_at"]).tzinfo is not None
        (new_revision,) = read_list(client, chair.auth, f"{path88}/history")
        assert {key: new_revision[key] for key in resolution} == resolution
        assert (new_revision["attachment_ids"], new_revision["version"]) == ([], 1)
        assert balances["HT-77"] == corrected77
        assert contract_records(client, chair.auth, "HT-88") == [ht88]
        audit = read_list(client, admin, AUDIT_LOGS)
        assert {
            (row["resource_id"], row["user_id"])
            for row in audit
            if row["action"] == SUPPLEMENT_AUDIT
        } == {(row["id"], chair.id) for row in [*history, new_revision]}
        print(
            "AC-02: HT-88 原金额 1200/1300 冲突，确认 1250 元，实收 50 后余额 1200 元，零附件留痕"
        )
        assert read(client, chair.auth, report)["snapshot"] == snapshot
        exported = client.get(f"{report}/export", headers=chair.auth, params={"format": "json"})
        checked(exported, 200)
        assert exported.json()["snapshot"] == snapshot
        print("AC-04: 仅本人可见、未确认无分享、指定成员可见、审计一条，补录改版后导出快照不变")

        browser_reports = []
        if chrome is not None:
            for width in BROWSER_WIDTHS:
                fresh = client.post(
                    REPORTS,
                    headers=chair.auth,
                    json={
                        "title": f"海川财务结算复核（{width}）",
                        "analysis_id": original_run["analysis_id"],
                    },
                )
                checked(fresh, 200, 201)
                entry = fresh.json()
                browser_reports.append({"id": entry["id"], "title": entry["title"]})
                checked(client.get(f"{REPORTS}/{entry['id']}", headers=employee.auth), 403, 404)

        yellow = read(client, admin, READINESS)
        assert yellow["status"] == "yellow" and not yellow["published"]
        warnings = {item["code"] for item in yellow["warnings"]}
        assert {"missing_receipt_date", "missing_production_allocation"} <= warnings
        checked(client.put(PUBLICATION, headers=admin, json={"published": True}), 409)
        checked(
            client.put(
                PUBLICATION,
                headers=admin,
                json={
                    "published": True,
                    "confirm_warnings": True,
                    "warning_revision": yellow["warning_revision"],
                },
            ),
            200,
            204,
        )

        def issue_enterprise(account: Account) -> tuple[ObjectId, str]:
            issued = client.post(MCP_TOKENS, headers=admin, json=mcp_token_payload(account.id))
            assert issued.status_code == 201
            return issued.json()["id"], issued.json()["plain_token"]

        enterprise_id, enterprise = issue_enterprise(employee)
        chair_token_id, chair_token = issue_enterprise(chair)
        governance = client.post(
            TOKENS,
            headers=admin,
            json={"name": "合成治理联调", "expires_at": expiry(timedelta(minutes=15))},
        )
        assert governance.status_code == 201
        fde = Credential(
            governance.json()["id"],
            governance.json()["plain_token"],
            datetime.fromisoformat(governance.json()["expires_at"]),
        )
        quality = run_quality_check(client, admin)
        (quality_issue,) = [
            item
            for item in quality["issues"]
            if (item["table_name"], item["raw_doc_no"], item["field_name"])
            == ("raw_shipments", "SH-103", "customer_signed_at")
        ]
        item = read(client, admin, CHECKLISTS)["items"][0]["id"]
        archive_name = f"{INTERNAL_MARKER}.pdf"
        attachment = client.post(
            f"{ITEMS}/{item}/attachments",
            headers=admin,
            files={
                "file": (
                    archive_name,
                    contract_original("HT-88", INTERNAL_MARKER),
                    "application/pdf",
                )
            },
        )
        checked(attachment, 200, 201)
        assert archive_name in serialized(read(client, admin, ARCHIVE)["attachments"])
        checked(client.get(ARCHIVE, headers=employee.auth), 403)
        checked(client.get(ARCHIVE, headers=chair.auth), 403)

        def analysis_for(actor: Account, scene: str) -> JsonObject:
            response = client.post(RUNS, headers=actor.auth, json={**payload, "scene": scene})
            checked(response, 200, 201)
            return response.json()

        visible = read(client, employee.auth, OVERVIEW)
        question = f"核对海川合同总金额及 {INTERNAL_MARKER}"

        def unique_model_fields(pairs: list[tuple[str, object]]) -> JsonObject:
            fields = dict(pairs)
            assert len(fields) == len(pairs), "模型出站 JSON 出现重复字段"
            return fields

        def ask_with_materials(actor: Account) -> tuple[JsonObject, str]:
            offset = len(local_model.wire_requests)
            result = ask(client, actor.auth, documents, question)
            materials = []
            safe_question = question.replace(INTERNAL_MARKER, "", 1)
            for endpoint, payload in local_model.wire_requests[offset:]:
                request = json.loads(payload, object_pairs_hook=unique_model_fields)
                numbered = (
                    numbered_qa_materials(request) if endpoint == "/v1/chat/completions" else None
                )
                if numbered is not None:
                    materials.extend(numbered.values())
                    user_message = request["messages"][1]
                    user_input = json.loads(
                        user_message["content"], object_pairs_hook=unique_model_fields,
                    )
                    if numbered and user_input.get("问题") == question:
                        user_input["问题"] = safe_question
                        user_message["content"] = serialized(user_input)
                elif (
                    endpoint == "/v1/embeddings"
                    and isinstance(request.get("model"), str)
                    and request["model"].strip()
                    and request.get("input") == [question]
                ):
                    request["input"] = [safe_question]
                sent = serialized([endpoint, request])
                no_material(sent, archive_name, INTERNAL_MARKER)
                if actor == employee:
                    no_material(sent, PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
            assert materials, "问答模型须实际收到已授权且有编号的资料"
            return result, "\n\n".join(materials)

        async def compare_enterprise(
            origin: str, transport: str, credentials: str, actor: Account
        ) -> None:
            web = read(client, actor.auth, OVERVIEW)
            web_fulfillment = analysis_for(actor, FULFILLMENT)
            web_collection = analysis_for(actor, COLLECTION)
            web_citations, model_materials = ask_with_materials(actor)
            expected_docs = {public.id, private.id} if actor == chair else {public.id}
            web_anchors = anchor_locations(web_citations)
            assert {document_id for document_id, _, _ in web_anchors} == expected_docs
            authorized_evidence = (public, private) if actor == chair else (public,)
            assert {
                (item.id, item.source["page_no"], tuple(item.source["bbox"]))
                for item in authorized_evidence
            } <= web_anchors
            assert re.search(r"\[[1-9][0-9]*\]", web_citations["answer"])
            web_output = serialized([web_citations["answer"], web_citations["citations"]])
            no_material(web_output, archive_name, INTERNAL_MARKER)
            if actor == employee:
                no_material(web_output, PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
                local_model.cite_qa_materials = False
                try:
                    uncited, uncited_materials = ask_with_materials(actor)
                finally:
                    local_model.cite_qa_materials = True
                assert uncited_materials == model_materials
                assert uncited["answer"] and not re.search(r"\[[0-9]+\]", uncited["answer"])
                assert uncited["citations"] == []
                assert read(client, actor.auth, question_url(documents, uncited)) == uncited
            async with mcp_session(transport, origin, credentials) as session:
                assert {tool.name for tool in (await session.list_tools()).tools} == READ_TOOLS
                order_data = result_data(await session.call_tool(ORDERS, {}))
                assert {row["sales_order_no"]: row for row in order_data["rows"]} == orders(web)
                receipt_data = result_data(await session.call_tool(RECEIVABLES, {}))
                web_receipts = [*web["receivables"], *web["monitored_receivables"]]
                assert {row["id"]: row for row in receipt_data["rows"]} == {
                    row["id"]: {key: value for key, value in row.items() if key != "can_supplement"}
                    for row in web_receipts
                }
                metric = result_data(await session.call_tool(METRICS, {}))
                assert (
                    (metric["mapping_version_id"], metric["ruling_version_id"])
                    == (
                        web["mapping_version_id"],
                        web["ruling_version_id"],
                    )
                    == (mapping["id"], ruling)
                )
                metric_values = {row["code"]: row["value"] for row in metric["metrics"]}
                web_values = web_fulfillment["metrics"] | web_collection["metrics"]
                assert set(metric_values) == set(web_values)
                for code, value in web_values.items():
                    actual = metric_values[code]
                    assert (None if actual is None else Decimal(str(actual))) == (
                        None if value is None else Decimal(str(value))
                    ), f"{actor.username}/{code} Web 与 MCP 指标不一致"
                search = await session.call_tool(SEARCH, {"space_id": documents, "query": question})
                found = result_data(search)
                assert {row["document_id"] for row in found["citations"]} == expected_docs
                assert anchor_locations(found) == anchor_locations(web_citations)
                no_material(search.model_dump_json(), archive_name, INTERNAL_MARKER)
                result = await session.call_tool(ANALYZE, payload)
                analysis = result_data(result)
                assert analysis["metrics"] == web_collection["metrics"]
                assert (
                    analysis["ruling_version_id"] == web_collection["ruling_version_id"] == ruling
                )
                assert all(item in analysis["warnings"] for item in web_collection["warnings"])
                for result_data_with_warning in (order_data, receipt_data, metric, found, analysis):
                    publication_warnings = [
                        row
                        for row in result_data_with_warning["warnings"]
                        if isinstance(row, dict) and row.get("code") in warnings
                    ]
                    assert {row["code"] for row in publication_warnings} == warnings
                    assert all(
                        row["limitation"] in result_data_with_warning["limitations"]
                        for row in publication_warnings
                    )
                (citation,) = [
                    row for row in analysis["evidence"] if row.get("document_id") == public.id
                ]
                assert citation["page_no"] == public.source["page_no"]
                assert citation["bbox"] == public.source["bbox"]
                assert {
                    row["document_id"] for row in analysis["evidence"] if row.get("document_id")
                } == expected_docs
                if actor == employee:
                    assert RESTRICTED_NOTICE in serialized(analysis)
                    no_material(
                        search.model_dump_json(), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT
                    )
                    no_material(
                        result.model_dump_json(), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT
                    )
                await assert_tool_denied(session, GOVERNANCE_TOOL, {})
                await assert_tool_denied(session, WRITE_TOOL, {"record_id": ht77["id"], **first})

        async def use_both_surfaces(origin: str) -> tuple[list[JsonObject], ObjectId]:
            await compare_enterprise(origin, "http-sse", enterprise, employee)
            await compare_enterprise(origin, "stdio", chair_token, chair)
            async with fde_session(origin, fde, "stdio") as session:
                scoped_items = (await direct(session, ITEM_LIST))["items"]
                assert scoped_items == read(client, admin, CHECKLISTS)["items"]
            async with httpx.AsyncClient(base_url=origin, timeout=8, trust_env=False) as wire:
                assert (await wire.get(FDE_SSE, headers=headers(enterprise))).status_code == 403
                assert (
                    await wire.post(
                        FDE_MESSAGES, headers=headers(enterprise), json=call_message(ITEM_LIST)
                    )
                ).status_code == 403
                assert (await wire.get(SSE, headers=fde.auth())).status_code in {401, 403}

            mappings_before = read_list(client, admin, f"{MAPPINGS}/versions")
            rulings_before = read_list(client, admin, RULINGS)
            gap_before = read_list(client, admin, GAPS)
            other_gaps = read_list(client, other, GAPS)
            official_audit = {
                row["id"] for row in read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
            }
            rules = {
                "name": "青禾签收数量复核草稿",
                "metric_code": "delivered_quantity",
                "owner_user_id": chair.id,
                "mapping_version_id": mapping["id"],
                "batch_id": batch,
                "positions": [
                    {"department_id": sales, "method": SHIP},
                    {"department_id": finance, "method": SIGN},
                ],
            }
            mapping_proposal = deepcopy(mapping["draft"])
            assert validate(client, admin, mapping_proposal)["valid"]
            settlement = {
                "record_id": ht77["id"],
                "due_date": day(9),
                "explanation": "拟调整回款日，待网页确认。",
            }
            gap_input = {**gap_payload(RECEIPT), "title": "SH-103 签收原件待核对"}
            async with fde_session(origin, fde) as session:
                items = (await direct(session, ITEM_LIST))["items"]
                assert item in {row["id"] for row in items}
                result = await direct(
                    session, QUALITY, {"run_id": quality["id"], "issue_id": quality_issue["id"]}
                )
                assert result["id"] == quality["id"] and result["issues"] == [quality_issue]
                await direct(
                    session, ITEM_EDIT, {"item_id": item, "changes": {"status": "COMPLETED"}}
                )
                note = "已核对海川订单及签收资料缺口。"
                saved_note = await direct(session, NOTE, {"item_id": item, "content": note})
                checked_item = read(client, admin, f"{ITEMS}/{item}")
                assert checked_item["status"] == "COMPLETED" and checked_item["completed_at"]
                assert (
                    checked_item["completed_by"] == read(client, admin, f"{API}/auth/me")["user_id"]
                )
                assert saved_note in read_list(client, admin, f"{ITEMS}/{item}/notes")
                assert note in serialized(read(client, admin, ARCHIVE)["notes"])
                (gap,) = (await direct(session, GAP_BATCH, {"items": [gap_input]}))["items"]
                gap_id = gap["id"]
                gap_current = read(client, admin, f"{GAPS}/{gap_id}")
                assert gap_current["workspace_id"] == workspace and gap_current["status"] == "OPEN"
                assert {key: gap_current[key] for key in gap_input} == gap_input
                assert read_list(client, admin, GAPS) == [gap_current, *gap_before]
                assert read_list(client, other, GAPS) == other_gaps
                assert read_list(client, admin, DRAFTS) == [], "治理直办不应生成审批草案"
                updated = read(client, admin, READINESS)
                assert updated["warning_revision"] != yellow["warning_revision"]
                assert not updated["published"], "新增缺口后旧确认必须停止开放"
                checked(
                    client.put(
                        PUBLICATION,
                        headers=admin,
                        json={
                            "published": True,
                            "confirm_warnings": True,
                            "warning_revision": updated["warning_revision"],
                        },
                    ),
                    200,
                    204,
                )

                for kind, arguments in (
                    ("mapping", {"mapping": mapping_proposal}),
                    ("ruling", {"card": rules}),
                    ("settlement", settlement),
                ):
                    pending = await direct(session, DRAFT_TOOLS[kind], arguments)
                    route = f"{DRAFTS}/{pending['id']}"
                    detail = read(client, admin, route)
                    assert detail["kind"] == kind and detail["status"] == "PENDING"
                    assert (
                        detail["review_url"] == pending["review_url"]
                        and detail["decided_at"] is None
                    )
                    checked(client.post(f"{route}/confirm", headers=fde.auth()), 401, 403)
                    checked(client.post(f"{route}/confirm", headers=employee.auth), 403, 404)
                    assert read(client, admin, route)["status"] == "PENDING"
                    if kind == "mapping":
                        assert detail["arguments"]["base_mapping_version_id"] == mapping["id"]
                    elif kind == "ruling":
                        assert detail["arguments"]["card"]["name"] == rules["name"]
                    else:
                        assert detail["arguments"]["due_date"] == settlement["due_date"]
                        assert detail["arguments"]["base_version"] == history[-1]["version"]
                assert read_list(client, admin, f"{MAPPINGS}/versions") == mappings_before
                assert read_list(client, admin, RULINGS) == rulings_before
                assert receivables(read(client, chair.auth, OVERVIEW))["HT-77"] == corrected77
                assert (
                    sorted(
                        read_list(client, chair.auth, f"{path77}/history"),
                        key=lambda row: row["version"],
                    )
                    == history
                )
                audit_after = [
                    row
                    for row in read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
                    if row["id"] not in official_audit
                ]
                assert not {row["action"] for row in audit_after} & {
                    "ontology.mapping.activate",
                    "ontology.ruling.create",
                    SUPPLEMENT_AUDIT,
                }
                assert ("ingestion.gap.create", gap_id) in {
                    (row["action"], row["resource_id"]) for row in audit_after
                }
                drafts = [
                    await direct(session, DRAFT_TOOLS["publication"], {"published": False})
                    for _ in range(3)
                ]
            return drafts, gap_id

        with serve_http() as origin:
            drafts, gap_id = asyncio.run(use_both_surfaces(origin))
            print(
                "AC-05 yellow: 订单、回款、指标、文档及归因均附告警，权限与网页一致，写及治理操作拒绝"
            )
            assert read(client, admin, READINESS)["published"] is True
            for draft in drafts:
                assert draft["status"] == "PENDING" and draft["review_url"].startswith("/")
                route = f"{DRAFTS}/{draft['id']}"
                assert read(client, admin, route)["status"] == "PENDING"
                checked(client.post(f"{route}/confirm", headers=fde.auth()), 401, 403)
                checked(client.post(f"{route}/confirm", headers=employee.auth), 403, 404)
                checked(client.post(f"{route}/confirm", headers=other), 403, 404)
            if chrome is None:
                for draft, decision in zip(drafts, ("reject", "reject", "confirm"), strict=True):
                    checked(
                        client.post(f"{DRAFTS}/{draft['id']}/{decision}", headers=admin), 200, 204
                    )
            else:
                browser_report_ids = {row["id"] for row in browser_reports}
                before_share_audit = read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
                assert not any(
                    row["action"] == SHARE_ACTION and row["resource_id"] in browser_report_ids
                    for row in before_share_audit
                )
                chrome.check(
                    origin,
                    chair,
                    employee,
                    admin_name,
                    "yellow",
                    drafts=drafts,
                    reports=browser_reports,
                )
                self_visible = {row["id"] for row in read_list(client, employee.auth, REPORTS)}
                manager_visible = {row["id"] for row in read_list(client, manager.auth, REPORTS)}
                assert browser_report_ids <= self_visible
                assert browser_report_ids.isdisjoint(manager_visible)
                for browser_report in browser_reports:
                    path = f"{REPORTS}/{browser_report['id']}"
                    shared = read(client, employee.auth, path)
                    assert shared["title"] == browser_report["title"] and shared["snapshot"] is None
                    assert "超出当前可查范围" in shared["data_notice"]
                    no_material(serialized(shared), PRIVATE_FILE, PRIVATE_AMOUNT, PRIVATE_TEXT)
                    assert read(client, chair.auth, path)["snapshot"] == snapshot
                    checked(client.get(path, headers=manager.auth), 403, 404)
                    checked(client.get(path, headers=other), 403, 404)
                checked(client.get(private.url, headers=employee.auth), 403, 404)
                share_audit = read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
                assert sorted(
                    (row["resource_id"], row["user_id"])
                    for row in share_audit
                    if row["action"] == SHARE_ACTION and row["resource_id"] in browser_report_ids
                ) == sorted((report_id, chair.id) for report_id in browser_report_ids)
                print(
                    "AC-04 Chrome: 三份独立快照均先拒绝，风险取消后仍拒绝，网页确认后可见并分别审计"
                )
            for draft, status in zip(drafts, ("REJECTED", "REJECTED", "CONFIRMED"), strict=True):
                assert read(client, admin, f"{DRAFTS}/{draft['id']}")["status"] == status
            assert not read(client, admin, READINESS)["published"]
            assert (
                sorted(
                    read_list(client, chair.auth, f"{path77}/history"),
                    key=lambda row: row["version"],
                )
                == history
            )
            audit = read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
            fde_audit = [row for row in audit if row.get("fde_mcp_token_id") == fde.id]
            fde_actions = {row["action"] for row in fde_audit}
            assert {
                f"mcp.fde.call.{tool}.allowed"
                for tool in (
                    QUALITY,
                    ITEM_EDIT,
                    NOTE,
                    GAP_BATCH,
                    *(DRAFT_TOOLS[key] for key in ("mapping", "ruling", "settlement")),
                )
            } <= fde_actions
            assert {
                row["resource_id"] for row in fde_audit if row["action"] == "mcp.fde.draft.confirm"
            } == {drafts[-1]["id"]}
            assert {
                (row["mcp_token_id"], row["user_id"])
                for row in audit
                if row["action"] == f"mcp.call.{ORDERS}.allowed"
                and row.get("fde_mcp_token_id") is None
            } >= {
                (enterprise_id, employee.id),
                (chair_token_id, chair.id),
            }
            print(
                "AC-06: 体检命中 SH-103；打卡、备注、缺口可读回；三类草案均未落正式库；网页批准才停发"
            )

            fixed_batch = repair_source_records(client, admin, mapping, day(-6), day(-5))
            confirm_delivery(client, chair, (sales, finance), *fixed_batch, day(-1))
            unresolved = read(client, admin, READINESS)
            assert unresolved["status"] == "yellow"
            assert {row["code"] for row in unresolved["warnings"]} == {RECEIPT}
            closed = client.patch(f"{GAPS}/{gap_id}", headers=admin, json={"status": "RESOLVED"})
            checked(closed, 200)
            assert read(client, admin, f"{GAPS}/{gap_id}")["status"] == "RESOLVED"
            green = read(client, admin, READINESS)
            assert green["status"] == "green" and not green["published"]
            checked(client.put(PUBLICATION, headers=admin, json={"published": True}), 200, 204)
            if chrome is not None:
                chrome.check(origin, chair, employee, admin_name, "green")

            async def green_read() -> None:
                async with mcp_session("http-sse", origin, enterprise) as session:
                    data = result_data(await session.call_tool(ORDERS, {}))
                    assert {row["sales_order_no"] for row in data["rows"]} == set(orders(visible))
                    assert not data["warnings"]

            asyncio.run(green_read())
            checked(client.post(f"{MCP_TOKENS}/{enterprise_id}/revoke", headers=admin), 204)
            response = httpx.get(
                origin + SSE, headers=headers(enterprise), timeout=8, trust_env=False
            )
            checked(response, 401)
            assert read(client, chair.auth, report)["snapshot"] == snapshot
            print("AC-05 green: 同厂新批次与生效口径解除缺口，无黄灯确认即可发布，吊销立即拒绝")

            # 原件的分享、检索、归因和浏览器断言已完成，此时单独验证阅读授权的审批。
            acl_path = document_url(private.id, "acl")
            before_acl = read(client, chair.auth, acl_path)
            assert before_acl["scope_type"] == "USER"
            assert before_acl["user_grants"] == [user_access(full)]
            assert before_acl["allow_download"] is False
            before_audit = {
                row["id"] for row in read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
            }
            expected_grants = [user_access(full), user_access(staff)]
            proposed_acl = {
                "scope_type": "USER",
                "user_grants": expected_grants,
                "allow_download": False,
            }
            web_reader = employee.sign_in(client)
            checked(client.get(private.url, headers=web_reader), 403, 404)

            async def propose_read_access() -> JsonObject:
                async with fde_session(origin, fde) as session:
                    return await direct(
                        session,
                        DRAFT_TOOLS["acl"],
                        {"document_id": private.id, "acl": proposed_acl},
                    )

            acl_draft = asyncio.run(propose_read_access())
            acl_draft_id = acl_draft["id"]
            draft_path = f"{DRAFTS}/{acl_draft_id}"
            assert acl_draft["status"] == "PENDING"
            assert (
                acl_draft["review_url"]
                == f"/services/mcp/fde?workspace={workspace}&draft={acl_draft_id}"
            )
            pending = read(client, admin, draft_path)
            assert (pending["kind"], pending["status"], pending["decided_at"]) == (
                "acl",
                "PENDING",
                None,
            )
            assert pending["arguments"]["document_id"] == private.id
            assert pending["arguments"]["filename"] == PRIVATE_FILE
            assert {key: pending["arguments"]["acl"][key] for key in proposed_acl} == proposed_acl

            def acl_audit_rows() -> tuple[list[JsonObject], list[JsonObject]]:
                audit = [
                    row
                    for row in read_list(client, admin, f"{AUDIT_LOGS}?limit=200")
                    if row["id"] not in before_audit
                ]
                approvals = [
                    row
                    for row in audit
                    if row["action"] == "mcp.fde.draft.confirm"
                    and row["resource_id"] == acl_draft_id
                ]
                updates = [
                    row
                    for row in audit
                    if row["action"] == "knowledge.document.acl"
                    and row["resource_id"] == private.id
                ]
                return approvals, updates

            with httpx.Client(base_url=origin, timeout=8, trust_env=False) as web:
                decision = f"{draft_path}/confirm"
                checked(web.post(decision, headers=fde.auth()), 401, 403)
                checked(web.post(decision, headers=chair.auth), 403, 404)
                checked(web.post(decision, headers=web_reader), 403, 404)
                assert read(client, admin, draft_path) == pending
                assert read(client, chair.auth, acl_path) == before_acl
                checked(client.get(private.url, headers=web_reader), 403, 404)
                assert acl_audit_rows() == ([], [])
                checked(web.post(decision, headers=admin), 200, 204)

                confirmed = read(client, admin, draft_path)
                assert confirmed["status"] == "CONFIRMED" and confirmed["decided_at"]
                after_acl = read(client, chair.auth, acl_path)
                assert {key: after_acl[key] for key in proposed_acl} == proposed_acl
                assert after_acl["revision"] != before_acl["revision"]
                document = read(client, web_reader, document_url(private.id))
                assert (document["id"], document["filename"]) == (private.id, PRIVATE_FILE)
                assert document["can_read"] is True and document["can_download"] is False
                evidence = read(client, web_reader, private.url)
                assert evidence["document_id"] == private.id and evidence["eligible_for_formal"]
                assert evidence["evidence"][0] == private.source
                checked(client.get(private.url, headers=manager.auth), 403, 404)
                checked(client.get(acl_path, headers=web_reader), 403, 404)
                checked(
                    client.get(document_url(private.id, "download"), headers=web_reader), 403, 404
                )

                checked(web.post(decision, headers=admin), 200, 204, 409)
                assert read(client, admin, draft_path) == confirmed
                assert read(client, chair.auth, acl_path) == after_acl

            (approval,), (update,) = acl_audit_rows()
            approver = read(client, admin, f"{API}/auth/me")["user_id"]
            assert (approval["user_id"], approval["fde_mcp_token_id"]) == (approver, fde.id)
            assert update["user_id"] == approver
            print(
                "AC-06 ACL: 治理 MCP 草案待审且员工仍拒绝；授权 Web 确认后仅新增员工阅读，审批审计唯一"
            )


def bind_source(draft: JsonObject, name: str, sheet: str, batch: ObjectId) -> None:
    (binding,) = [row for row in draft["bindings"] if row["object"] == name]
    source = binding["source"]
    previous = source["table_name"]
    table = f"raw_{sheet}"
    source.update(table_name=table, sheet_name=sheet, batch_id=batch)
    for join in draft["joins"]:
        for key in ("from_table", "to_table"):
            if join[key] == previous:
                join[key] = table


def repair_source_records(
    client: TestClient, admin: dict[str, str], mapping: JsonObject, shipped: str, signed: str
) -> tuple[ObjectId, ObjectId]:
    draft = deepcopy(mapping["draft"])
    repaired = {
        "shipments": [
            ("SH-101", "0007", 30, shipped, signed, 25),
            ("SH-102", "0012", 45, shipped, signed, 40),
            ("SH-103", "0019", 55, shipped, signed, 55),
        ],
        "production_allocations": [
            ("AL-01", "WO-01", "0007", 60),
            ("AL-02", "WO-01", "0012", 40),
        ],
    }
    batches = {}
    for binding in draft["bindings"]:
        name = binding["object"]
        if name in repaired:
            sheet = "confirmed_shipments" if name == "shipments" else "confirmed_allocations"
            columns = list(binding["fields"].values())
            # 当前对象列均为同名映射，组装顺序与原台账逐列对应。
            ordered = {
                "shipments": SHIPMENT_COLUMNS,
                "production_allocations": [
                    "allocation_no",
                    "work_order_no",
                    "sales_order_no",
                    "allocated_quantity",
                ],
            }[name]
            assert set(columns) == set(ordered)
            batch = land_sheet(client, admin, sheet, ordered, repaired[name])
            batches[name] = batch
            bind_source(draft, name, sheet, batch)
    return activate(client, admin, draft)["id"], batches["shipments"]
