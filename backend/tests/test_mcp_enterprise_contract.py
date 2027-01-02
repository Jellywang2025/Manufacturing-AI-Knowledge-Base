"""#22 AC-05。以下测试从正式工作台接口与 MCP 客户端验证企业消费面。"""

import asyncio
import json
import os
import re
import socket
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging import getLogger
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import anyio
import httpx
import httpx2
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from knowledge_qa_support import ask, recognized, upload_original
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult
from sqlalchemy import select
from test_contract_link_transfer_contract import contract_records, linked_document
from test_fde_checklist_contract import (
    ARCHIVE,
    CHECKLISTS,
    FILENAME,
    create_item,
    create_note,
    item_payload,
    upload_attachment,
)
from test_knowledge_library_contract import Member, create_space, document_url
from test_knowledge_qa_contract import handover_pdf

from app.infra.worker_queue import Task
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case
from tests.test_analytics_overview_contract import (
    BUSINESS_TZ,
    OVERVIEW,
    VIEW,
    Account,
    AccountIdentity,
    account,
    case_account_logins,
    orders,
    read,
    read_list,
    receivables,
)
from tests.test_data_gap_contract import GAPS, RECEIPT, gap_payload
from tests.test_metric_ruling_contract import RULING_PERMISSIONS, RULINGS, SHIP, SIGN
from tests.test_ontology_mapping_contract import Rows, activate, land_sheet, validate
from tests.test_system_contract import (
    API,
    AUDIT_LOGS,
    CHANGED_PASSWORD,
    MCP_TOKENS,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_no_plaintext,
    assert_status,
    create_department,
    create_role,
    create_workspace,
    headers,
    login,
    mcp_token_payload,
    persisted_rows,
    role_payload,
    serialized,
)

# 拟定 S3 HTTP 发布路径及 published、confirm_warnings、warning_revision；Web 页面 /services/mcp 已冻结。
READINESS = f"{API}/services/mcp/readiness"
PUBLICATION = f"{API}/services/mcp/publication"
PUBLISH_PERMISSION = "mcp:publish"
GAP_READ = "ingestion:gap:read"
PUBLICATION_ENABLED = "mcp.publication.enable"
SSE = "/mcp/enterprise/sse"
# 拟定 stdio 启动入口与单进程令牌变量，启动参数不传明文令牌。
STDIO_MODULE = "app.modules.mcp_server.transport"
STDIO_TOKEN_VARIABLE = "MAKB_MCP_TOKEN"
# 拟定 MCP 工具名，arguments、rows、metrics、citations 及 warning/limitation 等字段见各断言。
ORDERS, RECEIVABLES, METRICS = "query_orders", "query_receivables", "query_metrics"
ANALYZE, SEARCH = "analyze_otc", "search_documents"
READ_TOOLS = {ORDERS, RECEIVABLES, METRICS, ANALYZE, SEARCH}
WRITE_TOOL, GOVERNANCE_TOOL = "supplement_settlement", "fde_checklist_update"
# 拟定 S2 场景 HTTP 路径及输入 scene、business_date，与 #21 的公开契约一致。
PLAYBOOK = f"{API}/analysis/otc/runs"
RESTRICTED = "另有受限关联文件，您当前无查阅权限，本次分析未纳入其条款"
ARCHIVE_MARKER = "AC05-PRIVATE-FDE-ARCHIVE"
CUSTOMER = "脱敏客户甲"
ORD = "AC05-ORD-"
CON = "AC05-HT-"
GAP_SHIPMENT = "AC05-SH-1"
PRIVATE_GAP_TEXT = {
    "title": "AC05-PRIVATE-GAP-TITLE",
    "affected_scope": "AC05-PRIVATE-GAP-SCOPE",
    "degradation_strategy": "AC05-PRIVATE-GAP-STRATEGY",
}
REVISED_GAP_SCOPE = "试点订单第二批签收 AC05-PRIVATE-GAP-SCOPE-V2"
REVISED_GAP_STRATEGY = "仅依据可查签收记录统计，待回单复核 AC05-PRIVATE-GAP-STRATEGY-V2"
RECEIPT_GAP = re.compile(
    rf"\b(?:{RECEIPT}|missing_receipt_evidence|incomplete_receipt_evidence)\b"
    r"|(?:缺(?:少|失)?|未(?:登记|录入|取得|提供)|无)(?:客户)?签收(?:日期|记录|依据|凭据|凭证|证据|资料|回单)"
    r"|签收(?:日期|记录|依据|凭据|凭证|证据|资料|回单)(?:不全|不足|不完整|缺失|未(?:登记|录入|提供))"
)
VERIFIED_RECEIPTS_ONLY = re.compile(
    r"\b(?:verified_receipts_only|verifiable_receipts_only|verified_receipt_records_only)\b"
    r"|(?<!不)(?<!不再)(?:仅|只)[^。；，\n]{0,12}"
    r"(?:(?:可(?:查|核验|核对|核实|验证|追溯)|[已经](?:核验|核对|核实|确认))的?(?:客户)?签收"
    r"|有签收(?:记录|依据|凭据|凭证|证据|回单)"
    r"|签收(?:日期|记录|依据|凭据|凭证|证据|回单)(?:齐全|可查|可核验))"
    r"|(?:缺少|没有|无)(?:可查|可核验)?签收(?:记录|依据|凭据|凭证|证据|回单)"
    r"[^。；，\n]{0,12}(?:不|不得)(?:计入|纳入|参与|用于)(?:签收)?统计"
)
BACKEND = Path(__file__).resolve().parents[1]
TRANSPORT_TIMEOUT = 8


@dataclass(frozen=True)
class Case:
    client: TestClient
    admin: dict[str, str] = field(repr=False)
    other_admin: dict[str, str] = field(repr=False)
    users: dict[str, Account] = field(repr=False)
    owners: list[tuple[ObjectId, ObjectId]]
    sales: ObjectId
    other_workspace: ObjectId
    business_date: date | None = None

    @property
    def workspace(self) -> int:
        return int(self.admin["X-Workspace-Id"])

    def day(self, offset: int) -> str:
        today = self.business_date or datetime.now(BUSINESS_TZ).date()
        return (today + timedelta(days=offset)).isoformat()


@dataclass(frozen=True)
class EnterpriseSeed:
    workspace: ObjectId
    other_workspace: ObjectId
    sales: ObjectId
    users: tuple[tuple[str, AccountIdentity], ...]
    owners: tuple[tuple[ObjectId, ObjectId], ...]
    business_date: date | None

    @classmethod
    def capture(cls, fixture: Case) -> "EnterpriseSeed":
        return cls(
            fixture.workspace, fixture.other_workspace, fixture.sales,
            tuple((scope, actor.identity) for scope, actor in fixture.users.items()),
            tuple(fixture.owners),
            fixture.business_date,
        )

    def open(
        self, client: TestClient, environment: dict[str, str], request: pytest.FixtureRequest,
    ) -> Case:
        logins = case_account_logins(request, tuple(scope for scope, _ in self.users))
        token = login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        return Case(
            client, headers(token["access_token"], self.workspace),
            headers(token["access_token"], self.other_workspace),
            {
                scope: actor.enter(client) if scope in logins else actor.without_session()
                for scope, actor in self.users
            },
            list(self.owners), self.sales, self.other_workspace,
            self.business_date,
        )


@pytest.fixture
def case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    local_model: list[str],
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[Case]:
    business_date = (
        datetime.now(BUSINESS_TZ).date()
        if (
            request.node.get_closest_marker("mcp_warehouse") is not None
            and request.node.get_closest_marker("slow") is None
            and os.environ.get("DATABASE_URL") == isolated_env["DATABASE_URL"]
        ) else None
    )

    def provision(client: TestClient) -> Case:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "mcp-ac05-a", "脱敏泵厂甲")["id"]
        other = create_workspace(client, token, "mcp-ac05-b", "脱敏泵厂乙")["id"]
        admin, other_admin = headers(token, workspace), headers(token, other)
        sales = create_department(client, admin, "销售中心")["id"]
        child = create_department(client, admin, "泵件销售组", sales)["id"]
        finance = create_department(client, admin, "财务部")["id"]
        planning = create_department(client, admin, "计划部")["id"]
        registered = {row["code"] for row in read_list(client, admin, f"{API}/system/permissions")}
        playbook_permissions = {"analytics:playbook:read", "analytics:metric:receivables"}
        reader_permissions = [VIEW, "knowledge:read", "ontology:mapping:read", GAP_READ] + sorted(
            playbook_permissions & registered
        )
        role_ids = {}
        for scope in ("ALL", "CUSTOM_DEPT", "DEPT_AND_CHILD", "DEPT_ONLY", "SELF_ONLY"):
            permissions = reader_permissions + (
                sorted(RULING_PERMISSIONS | {"analytics:settlement:supplement"})
                if scope == "ALL"
                else []
            )
            role_ids[scope] = create_role(
                client,
                admin,
                role_payload(
                    scope,
                    permissions=permissions,
                    custom_dept_ids=[finance] if scope == "CUSTOM_DEPT" else [],
                ),
            )["id"]
        users = {
            scope: account(client, admin, f"ac05_{scope.lower()}", dept, [role_ids[scope]])
            for scope, dept in {
                "ALL": sales,
                "DEPT_ONLY": sales,
                "DEPT_AND_CHILD": sales,
                "CUSTOM_DEPT": planning,
                "SELF_ONLY": planning,
            }.items()
        }
        users["UNION"] = account(
            client,
            admin,
            "ac05_union",
            child,
            [role_ids["DEPT_ONLY"], role_ids["SELF_ONLY"]],
        )
        owners = [
            (users["DEPT_ONLY"].id, sales),
            (users["DEPT_AND_CHILD"].id, child),
            (users["SELF_ONLY"].id, finance),
            (users["UNION"].id, planning),
        ]
        prepared = Case(client, admin, other_admin, users, owners, sales, other, business_date)
        if business_date is not None:
            confirm_ruling(prepared, land_warehouse(prepared))
        return prepared

    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, business_date,
        provision,
        EnterpriseSeed.capture,
        lambda client, seed: seed.open(client, isolated_env, request),
    ) as prepared:
        yield prepared


@dataclass(frozen=True)
class Landed:
    draft: JsonObject
    mapping_id: ObjectId
    card_id: ObjectId
    order_columns: list[str]
    order_rows: Rows


def land_warehouse(
    case: Case, *, local_gap: bool = False, worker_payment_no: str = "AC05-PAY-3",
) -> Landed:
    day = case.day
    indexed = list(enumerate(case.owners, start=1))
    order_rows: Rows = [
        (f"{ORD}{i}", f"{CON}{i}", "P-01", 10 + i, 100 + i, day(2), *owner) for i, owner in indexed
    ]
    tables: dict[str, tuple[str, Rows]] = {
        "customers": ("customer_no customer_name", [("C-AC05", CUSTOMER)]),
        "contracts": (
            (
                "contract_no customer_no contract_type signed_date contract_amount payment_node "
                "payment_trigger_date payment_due_date receivable_amount prepayment_amount 经办人 归属班组"
            ),
            [
                (
                    f"{CON}{i}",
                    "C-AC05",
                    "direct",
                    day(-10),
                    100 + i,
                    "交付后付款",
                    day(-6),
                    day(-2),
                    100 + i,
                    0,
                    *owner,
                )
                for i, owner in indexed
            ],
        ),
        "sales_orders": (
            "sales_order_no contract_no product_code order_quantity order_amount promised_date 经办人 归属班组",
            order_rows,
        ),
        "work_orders": (
            "work_order_no production_mode sales_order_no product_code completed_quantity completed_date",
            [
                (f"AC05-WO-{i}", "make_to_order", f"{ORD}{i}", "P-01", 10 + i, day(-8))
                for i, _ in indexed
            ],
        ),
        "shipments": (
            "shipment_no sales_order_no shipped_quantity shipped_date customer_signed_at signed_quantity",
            [
                (
                    f"AC05-SH-{i}",
                    f"{ORD}{i}",
                    5 + i,
                    day(-7),
                    None if local_gap and i == 1 else day(-6),
                    None if local_gap and i == 1 else 5 + i,
                )
                for i, _ in indexed
            ],
        ),
        "invoices": (
            "invoice_no contract_no sales_order_no invoice_date invoice_amount",
            [(f"AC05-INV-{i}", f"{CON}{i}", f"{ORD}{i}", day(-5), 100 + i) for i, _ in indexed],
        ),
        "payments": (
            "payment_no invoice_no contract_no payment_date payment_amount",
            [
                (
                    worker_payment_no if i == 3 else f"AC05-PAY-{i}",
                    f"AC05-INV-{i}", f"{CON}{i}", day(-4), 20,
                )
                for i, _ in indexed
            ],
        ),
    }
    field_names = {"经办人": "owner_user_id", "归属班组": "department_id"}
    bindings, batches = [], {}
    for obj, (headings, rows) in tables.items():
        name, cols = f"mcp_{obj}", headings.split()
        batches[obj] = land_sheet(case.client, case.admin, name, cols, rows)
        bindings.append(
            {
                "object": obj,
                "kind": "main",
                "source": {"table_name": f"raw_{name}"},
                "fields": {field_names.get(column, column): column for column in cols},
            }
        )
    draft = {
        "enabled_paths": ["direct", "make_to_order"],
        "bindings": bindings,
        "joins": [
            {
                "from_table": f"raw_mcp_{source}",
                "from_column": key,
                "to_table": f"raw_mcp_{target}",
                "to_column": key,
            }
            for source, key, target in (
                ("sales_orders", "contract_no", "contracts"),
                ("work_orders", "sales_order_no", "sales_orders"),
                ("shipments", "sales_order_no", "sales_orders"),
                ("invoices", "contract_no", "contracts"),
                ("payments", "contract_no", "contracts"),
            )
        ],
    }
    preview = validate(case.client, case.admin, draft)
    assert preview["valid"], f"AC-05 夹具映射校验失败 {preview['issues']}"
    mapping = activate(case.client, case.admin, draft)
    owner = case.users["ALL"]
    card = case.client.post(
        RULINGS,
        headers=owner.auth,
        json={
            "name": "本厂交付数量",
            "metric_code": "delivered_quantity",
            "owner_user_id": owner.id,
            "mapping_version_id": mapping["id"],
            "batch_id": batches["shipments"],
            "positions": [
                {"department_id": case.sales, "method": SHIP},
                {"department_id": case.owners[2][1], "method": SIGN},
            ],
        },
    )
    assert_status(card, 201)
    return Landed(
        draft, mapping["id"], card.json()["id"], tables["sales_orders"][0].split(), order_rows
    )


def confirm_ruling(case: Case, landed: Landed) -> ObjectId:
    path = f"{RULINGS}/{landed.card_id}"
    actor = case.users["ALL"].auth
    confirmed = case.client.post(
        f"{path}/versions",
        headers=actor,
        json={
            "method": SHIP,
            "effective_on": case.day(-1),
        },
    )
    assert_status(confirmed, 201)
    version = confirmed.json()["id"]
    snapshot = case.client.post(
        f"{path}/snapshots", headers=actor, json={"business_date": case.day(0)}
    )
    assert_status(snapshot, 200, 201)
    assert snapshot.json()["version_id"] == version
    assert Decimal(snapshot.json()["value"]) == 30
    return version


def issue(case: Case, scope: str) -> tuple[ObjectId, str]:
    issued = case.client.post(
        MCP_TOKENS, headers=case.admin, json=mcp_token_payload(case.users[scope].id)
    )
    assert_status(issued, 201)
    return issued.json()["id"], issued.json()["plain_token"]


def web_overview(case: Case, scope: str) -> JsonObject:
    return read(case.client, case.users[scope].auth, OVERVIEW)


def readiness(case: Case, actor: dict[str, str] | None = None) -> JsonObject:
    return read(case.client, actor or case.admin, READINESS)


def warning_revision(state: JsonObject) -> str:
    assert state["status"] == "yellow"
    revision = state["warning_revision"]
    assert isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{64}", revision)
    return revision


def publish(case: Case, *, confirm: bool = False) -> httpx2.Response:
    payload: JsonObject = {"published": True}
    if confirm:
        payload.update(confirm_warnings=True, warning_revision=warning_revision(readiness(case)))
    return case.client.put(PUBLICATION, headers=case.admin, json=payload)


def ready_green(case: Case) -> None:
    if case.business_date is None:
        confirm_ruling(case, land_warehouse(case))
    assert readiness(case)["status"] == "green"  # 拟定 status 及 green/yellow/red 序列化值。
    assert_status(publish(case), 200, 204)
    assert readiness(case)["published"] is True


def register_gap(case: Case) -> JsonObject:
    details = {
        "title": f"{GAP_SHIPMENT} 缺签收日期",
        "affected_scope": f"{GAP_SHIPMENT} 对应订单的客户签收",
        "degradation_strategy": "仅依据可查签收记录统计，不把出库当作签收。",
    }
    payload = gap_payload(RECEIPT) | {
        key: f"{detail} {PRIVATE_GAP_TEXT[key]}" for key, detail in details.items()
    }
    result = case.client.post(GAPS, headers=case.admin, json=payload)
    assert_status(result, 200, 201)
    return result.json()


def edit_open_gap(case: Case, gap: JsonObject, change: dict[str, str]) -> None:
    route = f"{GAPS}/{gap['id']}"
    assert_status(case.client.patch(route, headers=case.admin, json=change), 200, 204)
    updated = read(case.client, case.admin, route)
    assert (updated["id"], updated["gap_type"], updated["status"]) == (
        gap["id"],
        gap["gap_type"],
        "OPEN",
    )
    assert all(updated[field] == value for field, value in change.items())


def publication_audit_ids(case: Case) -> set[ObjectId]:
    return {
        row["id"]
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["action"] == PUBLICATION_ENABLED
    }


def gap_publisher(case: Case, *, can_read_gap: bool) -> Account:
    permissions = [PUBLISH_PERMISSION, GAP_READ] if can_read_gap else [PUBLISH_PERMISSION]
    username = "ac05_gap_publisher" if can_read_gap else "ac05_publisher"
    name = "有缺口台账读权的发布者" if can_read_gap else "仅有发布权的发布者"
    payload = role_payload("ALL", permissions=permissions) | {"code": username, "name": name}
    role = create_role(case.client, case.admin, payload)
    return account(case.client, case.admin, username, case.sales, [role["id"]])


@contextmanager
def serve_http(*, sqlite_inline_worker: bool | None = None) -> Iterator[str]:
    # 用例已经在主测试应用里完成数据准备，可避免在同一 SQLite 上再启动一个消费者。
    from app.core.config import Settings
    from app.main import create_app

    settings = Settings()  # pyright: ignore[reportCallIssue]
    if sqlite_inline_worker is not None:
        settings = settings.model_copy(update={"sqlite_inline_worker": sqlite_inline_worker})

    # Uvicorn 关闭访问日志时会清除这个进程级 logger 的处理器和传播设置。
    access_logger = getLogger("uvicorn.access")
    handlers, propagate = access_logger.handlers, access_logger.propagate
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            config = uvicorn.Config(
                create_app(settings),
                log_config=None,
                log_level=None,
                access_log=False,
            )
            server = uvicorn.Server(config)
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = monotonic() + TRANSPORT_TIMEOUT
                while not server.started and thread.is_alive() and monotonic() < deadline:
                    sleep(0.02)
                assert server.started, "正式应用未在回环端口启动"
                yield f"http://127.0.0.1:{port}"
            finally:
                server.should_exit = True
                thread.join(TRANSPORT_TIMEOUT)
    finally:
        access_logger.handlers = handlers
        access_logger.propagate = propagate


@asynccontextmanager
async def mcp_session(transport: str, origin: str, token: str) -> AsyncIterator[ClientSession]:
    with anyio.fail_after(30):
        if transport == "http-sse":
            async with (
                sse_client(origin + SSE, headers=headers(token), sse_read_timeout=8) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                yield session
        else:
            # 启动产品入口。传递测试夹具的所有配置，同时沿用平台启动子进程所需环境。
            environment = {
                key: value
                for key, value in os.environ.items()
                if key
                in {
                    "DATABASE_URL",
                    "STORAGE_BACKEND",
                    "STORAGE_LOCAL_ROOT",
                    "DUCKDB_DATA_DIR",
                    "APP_SECRET_ENCRYPTION_KEY",
                    "LLM_MOCK_MODE",
                    "DEFAULT_LLM_BASE_URL",
                    "DEFAULT_LLM_API_KEY",
                    "DEFAULT_LLM_MODEL",
                    "BOOTSTRAP_FDE_ADMIN_USERNAME",
                    "BOOTSTRAP_FDE_ADMIN_PASSWORD",
                    "TEMP",
                    "TMP",
                    "TMPDIR",
                    "PYTHONPYCACHEPREFIX",
                    "PYTHONDONTWRITEBYTECODE",
                }
            }
            environment[STDIO_TOKEN_VARIABLE] = token
            arguments = StdioServerParameters(
                command=sys.executable, args=["-m", STDIO_MODULE], cwd=BACKEND, env=environment
            )
            async with stdio_client(arguments) as streams, ClientSession(*streams) as session:
                await session.initialize()
                yield session


def result_data(result: CallToolResult) -> JsonObject:
    assert not result.isError, "已获授权的只读调用未返回业务结果"
    if result.structuredContent is not None:
        return result.structuredContent
    for item in result.content:
        if item.type == "text":
            data = json.loads(item.text)
            assert isinstance(data, dict)
            return data
    pytest.fail("只读工具应返回结构化内容或等价的 JSON 文本", pytrace=False)


async def assert_tool_denied(session: ClientSession, tool: str, arguments: JsonObject) -> None:
    try:
        result = await session.call_tool(tool, arguments)
    except McpError:
        return
    assert result.isError, f"企业消费面必须拒绝 {tool}"


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_ac05_existing_workspace_mapping_web_context_and_token_prerequisites(
    case: Case,
    tmp_path: Path,
) -> None:
    landed = land_warehouse(case)
    version = confirm_ruling(case, landed)
    self_scope = case.users["SELF_ONLY"]
    token_id, token = issue(case, "SELF_ONLY")
    web = read(case.client, self_scope.auth, f"{API}/auth/me")
    external = read(case.client, headers(token), f"{API}/auth/me")
    assert external == web
    assert web["workspace_id"] == case.workspace and web["data_scope"] == "SELF_ONLY"
    overview = web_overview(case, "ALL")
    assert (overview["mapping_version_id"], overview["ruling_version_id"]) == (
        landed.mapping_id,
        version,
    )
    assert len(orders(overview)) == len(receivables(overview)) == 4
    assert_status(case.client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin), 204)
    assert_status(case.client.get(f"{API}/auth/me", headers=headers(token)), 401)
    stored = persisted_rows(tmp_path, "sys_audit_log")
    assert any(row["action"] == "mcp.revoke" and row["resource_id"] == token_id for row in stored)
    assert_no_plaintext(serialized(stored), token)


@pytest.mark.parametrize(
    "obstacle",
    [
        pytest.param("missing_mapping", marks=pytest.mark.case_account_logins()),
        pytest.param("unconfirmed_ruling", marks=pytest.mark.case_account_logins("ALL")),
        pytest.param("broken_primary_keys", marks=pytest.mark.case_account_logins("ALL")),
    ],
)
def test_ac05_red_names_blocker_and_cannot_publish(case: Case, obstacle: str) -> None:
    if obstacle != "missing_mapping":
        landed = land_warehouse(case)
        if obstacle == "broken_primary_keys":
            confirm_ruling(case, landed)
            # 每条原单追加同号不同数量的主单；表级绑定读到的问题由正式映射校验确认。
            duplicate_orders = [(*row[:4], 50, *row[5:]) for row in landed.order_rows]
            land_sheet(
                case.client, case.admin, "mcp_sales_orders", landed.order_columns, duplicate_orders
            )
            assert not validate(case.client, case.admin, landed.draft)["valid"]
        else:
            assert (
                read_list(
                    case.client, case.users["ALL"].auth, f"{RULINGS}/{landed.card_id}/versions"
                )
                == []
            )
    state = readiness(case)
    # 拟定 blockers[] 和 code，分别表达实际检查到的三类业务阻断。
    assert state["status"] == "red" and not state["published"]
    assert obstacle in {reason["code"] for reason in state["blockers"]}
    assert_status(
        case.client.put(
            PUBLICATION,
            headers=case.admin,
            json={"published": True, "confirm_warnings": True, "warning_revision": "0" * 64},
        ),
        409,
    )
    assert readiness(case)["published"] is False


@pytest.mark.case_account_logins("ALL")
def test_ac05_green_can_be_published_without_yellow_override(case: Case) -> None:
    ready_green(case)
    assert readiness(case)["blockers"] == []
    other = read(case.client, case.other_admin, READINESS)
    assert other["status"] == "red" and not other["published"]


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
@pytest.mark.parametrize("received", [5, None])
def test_receipt_supplement_rechecks_publication_and_fulfillment(
    case: Case, received: int | None,
) -> None:
    confirm_ruling(case, land_warehouse(case))
    number = "AC05-SH-RECEIPT"
    land_sheet(
        case.client, case.admin, "mcp_shipments",
        ["shipment_no", "sales_order_no", "shipped_quantity", "shipped_date",
         "customer_signed_at", "signed_quantity"],
        [(number, f"{ORD}1", 6, case.day(-7), None, received)],
    )
    gap = case.client.post(GAPS, headers=case.admin, json=gap_payload(RECEIPT))
    assert_status(gap, 201)
    route = f"{GAPS}/{gap.json()['id']}"
    before = readiness(case)
    assert number in serialized(before["warnings"])
    assert_status(publish(case, confirm=True), 200, 204)

    def supplement(offset: int) -> None:
        data = (
            f"shipment_no,signed_date\n{number},{case.day(offset)}\n"
            f"{GAP_SHIPMENT},{case.day(-2)}\n"
        )
        response = case.client.post(
            f"{route}/supplements", headers=case.admin,
            files={"file": ("receipt.csv", data.encode(), "text/csv")},
        )
        assert_status(response, 201)

    # 签收不得早于出库或晚于业务日。补录日期也不能替代缺失的签收数量。
    for offset in (-8, 1):
        supplement(offset)
        assert number in serialized(readiness(case)["warnings"])
    for offset in (-6, -5):
        supplement(offset)
        state = readiness(case)
        assert state["status"] == "yellow" and state["gap_basis"]
        assert (number in serialized(state["warnings"])) == (received is None)
        visible = orders(read(case.client, case.users["ALL"].auth, OVERVIEW))
        shipments = {row["shipment_no"]: row for row in visible[f"{ORD}1"]["shipments"]}
        assert shipments[GAP_SHIPMENT]["signed_date"] == case.day(-6)
        shipment = shipments[number]
        assert shipment["signed_date"] == (case.day(offset) if received is not None else None)
        assert shipment["signed_quantity"] == (str(received) if received is not None else None)
        limited = read(case.client, case.users["SELF_ONLY"].auth, OVERVIEW)
        assert number not in serialized(limited)
        if received is not None:
            assert "未结案" in serialized(state["warnings"])
            assert warning_revision(state) != warning_revision(before)
            assert not state["published"]
    # 人工台账由经办人结案。真正仍缺数量时，自动门禁必须继续阻止无确认发布。
    closed = case.client.patch(route, headers=case.admin, json={"status": "RESOLVED"})
    assert_status(closed, 200, 204)
    current = readiness(case)
    assert current["status"] == ("green" if received is not None else "yellow")
    assert not current["gap_basis"]
    if received is None:
        assert number in serialized(current["warnings"])
        assert_status(publish(case), 409)
    else:
        assert current["warnings"] == []
        run = case.client.post(
            PLAYBOOK, headers=case.users["ALL"].auth,
            json={"scene": "fulfillment", "business_date": case.day(0)},
        )
        assert_status(run, 201)
        (record,) = (row for row in run.json()["rows"] if row["number"] == number)
        assert record["facts"]["签收日期"] == case.day(-5)
        assert record["facts"]["签收日期来源"] == "人工补录"
        metrics = run.json()["metrics"]
        assert Decimal(metrics["awaiting_receipt_quantity"]) == 0
        assert Decimal(metrics["shipment_difference"]) == 1


@pytest.mark.case_account_logins("ALL")
def test_ac05_yellow_requires_explicit_admin_confirmation(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    register_gap(case)
    state = readiness(case)
    assert state["status"] == "yellow" and not state["published"]
    # 管理页可把限制放在告警条目内，企业工具仍须随每次结果提供限制。
    assert_yellow_warning(
        state["warnings"], [state.get("limitations"), state["warnings"]], can_view_source=True
    )
    assert_status(publish(case), 409)
    publisher = gap_publisher(case, can_read_gap=False)
    publisher_state = readiness(case, publisher.auth)
    assert not publisher_state["published"]
    assert_yellow_warning(
        publisher_state["warnings"], publisher_state["warnings"], can_view_source=False
    )
    assert_no_private_gap_material(publisher_state)
    assert GAP_SHIPMENT not in serialized(publisher_state)
    confirmed = {
        "published": True,
        "confirm_warnings": True,
        "warning_revision": warning_revision(publisher_state),
    }
    audit_before = publication_audit_ids(case)
    assert_status(case.client.put(PUBLICATION, headers=case.users["ALL"].auth, json=confirmed), 403)
    assert readiness(case)["published"] is False
    assert publication_audit_ids(case) == audit_before
    assert_status(case.client.put(PUBLICATION, headers=publisher.auth, json=confirmed), 200, 204)
    assert readiness(case)["published"] is True
    (created,) = [
        row
        for row in read_list(case.client, case.admin, AUDIT_LOGS)
        if row["action"] == PUBLICATION_ENABLED and row["id"] not in audit_before
    ]
    assert created["user_id"] == publisher.id


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_ac05_readiness_exposes_gap_details_only_to_authorized_publishers(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    gap = register_gap(case)
    route = f"{GAPS}/{gap['id']}"
    limited = gap_publisher(case, can_read_gap=False)
    authorized = gap_publisher(case, can_read_gap=True)
    for actor in (limited, authorized):
        assert_status(case.client.get(OVERVIEW, headers=actor.auth), 403)
    assert_status(case.client.get(route, headers=limited.auth), 403)
    for actor in (authorized, case.users["ALL"], case.users["SELF_ONLY"]):
        saved = read(case.client, actor.auth, route)
        assert all(marker in saved[field] for field, marker in PRIVATE_GAP_TEXT.items())
    assert_status(case.client.get(READINESS, headers=case.users["ALL"].auth), 403)
    limited_state = readiness(case, limited.auth)
    assert_yellow_warning(
        limited_state["warnings"], limited_state["warnings"], can_view_source=False
    )
    assert_no_private_gap_material(limited_state)
    assert GAP_SHIPMENT not in serialized(limited_state)
    authorized_state = readiness(case, authorized.auth)
    assert_yellow_warning(
        authorized_state["warnings"], authorized_state["warnings"], can_view_source=False
    )
    assert warning_revision(authorized_state) == warning_revision(limited_state)
    for gap_field, marker in PRIVATE_GAP_TEXT.items():
        assert marker in serialized(authorized_state), f"具备缺口台账读权的发布者未取得 {gap_field}"


@pytest.mark.parametrize(
    ("revision_fields", "expected_status"),
    [({}, 409), ({"warning_revision": None}, 409), ({"warning_revision": "无效版本"}, 422)],
    ids=["omitted", "null", "malformed"],
)
@pytest.mark.case_account_logins("ALL")
def test_ac05_yellow_confirmation_rejects_missing_or_invalid_revision(
    case: Case, revision_fields: JsonObject, expected_status: int
) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    register_gap(case)
    before = readiness(case)
    warning_revision(before)
    assert not before["published"] and not before["enabled"]
    audit_before = publication_audit_ids(case)
    response = case.client.put(
        PUBLICATION,
        headers=case.admin,
        json={"published": True, "confirm_warnings": True, **revision_fields},
    )
    after = readiness(case)
    assert (
        response.status_code,
        after["published"],
        after["enabled"],
        publication_audit_ids(case),
    ) == (expected_status, False, False, audit_before)


@pytest.mark.case_account_logins("ALL")
def test_ac05_yellow_edit_revokes_revision_seen_before_confirmation(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    gap = register_gap(case)
    previously_seen = warning_revision(readiness(case))
    audit_before = publication_audit_ids(case)
    edit_open_gap(case, gap, {"affected_scope": REVISED_GAP_SCOPE})
    rejected = case.client.put(
        PUBLICATION,
        headers=case.admin,
        json={"published": True, "confirm_warnings": True, "warning_revision": previously_seen},
    )
    after = readiness(case)
    assert (
        rejected.status_code,
        after["published"],
        after["enabled"],
        publication_audit_ids(case),
    ) == (409, False, False, audit_before)
    assert warning_revision(after) != previously_seen


@pytest.mark.case_account_logins("ALL", "SELF_ONLY")
def test_ac05_yellow_edit_pauses_live_mcp_until_fresh_confirmation(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    gap = register_gap(case)
    previously_confirmed = warning_revision(readiness(case))
    confirmation = {
        "published": True,
        "confirm_warnings": True,
        "warning_revision": previously_confirmed,
    }
    assert_status(case.client.put(PUBLICATION, headers=case.admin, json=confirmation), 204)
    assert readiness(case)["published"]
    audit_before = publication_audit_ids(case)
    _, token = issue(case, "SELF_ONLY")

    async def call() -> None:
        async with mcp_session("http-sse", http_origin, token) as session:
            assert yellow_call_data(await session.call_tool(ORDERS, {}), "SELF_ONLY")["rows"]
            edit_open_gap(case, gap, {"degradation_strategy": REVISED_GAP_STRATEGY})
            after_edit = readiness(case)
            await assert_tool_denied(session, ORDERS, {})
            assert after_edit["enabled"] and not after_edit["published"]
            current = warning_revision(after_edit)
            assert current != previously_confirmed
            assert_status(case.client.put(PUBLICATION, headers=case.admin, json=confirmation), 409)
            assert not readiness(case)["published"]
            assert publication_audit_ids(case) == audit_before
            assert_status(
                case.client.put(
                    PUBLICATION,
                    headers=case.admin,
                    json={**confirmation, "warning_revision": current},
                ),
                204,
            )
            assert readiness(case)["published"]
            assert len(publication_audit_ids(case) - audit_before) == 1
            assert yellow_call_data(await session.call_tool(ORDERS, {}), "SELF_ONLY")["rows"]

    with serve_http() as http_origin:
        asyncio.run(call())


VISIBLE_ROWS = {
    "ALL": {1, 2, 3, 4},
    "DEPT_AND_CHILD": {1, 2},
    "DEPT_ONLY": {1},
    "CUSTOM_DEPT": {3},
    "SELF_ONLY": {3},
    "UNION": {2, 4},
}


def test_ac05_existing_web_projects_all_five_scopes_plus_role_union(case: Case) -> None:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    gap = register_gap(case)
    assert gap["gap_type"] == RECEIPT
    assert all(marker in gap[key] for key, marker in PRIVATE_GAP_TEXT.items())
    for scope, expected in VISIBLE_ROWS.items():
        overview = web_overview(case, scope)
        visible = orders(overview)
        assert set(visible) == {f"{ORD}{i}" for i in expected}
        assert set(receivables(overview)) == {f"{CON}{i}" for i in expected}
        if scope == "ALL":
            assert [
                (order_no, shipment["shipment_no"])
                for order_no, row in visible.items()
                for shipment in row["shipments"]
                if shipment["signed_date"] is None
            ] == [(f"{ORD}1", GAP_SHIPMENT)]
        if scope == "SELF_ONLY":
            (own_shipment,) = visible[f"{ORD}3"]["shipments"]
            assert own_shipment["shipment_no"] == "AC05-SH-3" and own_shipment["signed_date"]


@pytest.mark.parametrize(
    "transport",
    [
        pytest.param("http-sse", marks=pytest.mark.case_account_logins("ALL")),
        pytest.param("stdio", marks=[pytest.mark.slow, pytest.mark.sqlite_slow]),
    ],
)
@pytest.mark.mcp_warehouse
def test_ac05_real_protocol_lists_business_read_tools_and_applies_current_revocation(
    case: Case,
    tmp_path: Path,
    transport: str,
) -> None:
    ready_green(case)
    token_id, token = issue(case, "ALL")
    web_before = web_overview(case, "ALL")

    async def probe(origin: str) -> None:
        async with mcp_session(transport, origin, token) as session:
            listed = await session.list_tools()
            assert {tool.name for tool in listed.tools} == READ_TOOLS
            before = result_data(await session.call_tool(ORDERS, {}))
            assert {row["sales_order_no"] for row in before["rows"]} == set(orders(web_before))
            await assert_tool_denied(session, GOVERNANCE_TOOL, {})
            await assert_tool_denied(
                session,
                WRITE_TOOL,
                {
                    "record_id": receivables(web_before)[f"{CON}1"]["id"],
                    "due_date": case.day(9),
                    "explanation": "验收拒绝测试",
                },
            )
            assert_status(
                case.client.post(f"{MCP_TOKENS}/{token_id}/revoke", headers=case.admin), 204
            )
            try:
                await assert_tool_denied(session, ORDERS, {})
            except (anyio.EndOfStream, httpx.HTTPStatusError):
                # 协议端也可以关闭被吊销的连接，新的连接仍须拒绝。
                pass
        try:
            async with mcp_session(transport, origin, token) as new_session:
                await assert_tool_denied(new_session, ORDERS, {})
        except (McpError, anyio.EndOfStream, httpx.HTTPStatusError):
            # 新连接也可在建立协议上下文前被拒绝。
            pass
        except ExceptionGroup as errors:
            network_rejections, unexpected = errors.split(
                (McpError, anyio.EndOfStream, httpx.HTTPStatusError)
            )
            if unexpected is not None or network_rejections is None:
                raise

    if transport == "http-sse":
        with serve_http() as http_origin:
            asyncio.run(probe(http_origin))
    else:
        asyncio.run(probe(""))
    web_after = web_overview(case, "ALL")
    assert receivables(web_after) == receivables(web_before)
    audit = read_list(case.client, case.admin, AUDIT_LOGS)
    persisted = persisted_rows(tmp_path, "sys_audit_log")
    # 拟定动作码 mcp.call.*，须可辨认工具和结果；mcp.authenticate 不抵充工具留痕。
    expected = {
        f"mcp.call.{ORDERS}.allowed",
        f"mcp.call.{GOVERNANCE_TOOL}.denied",
        f"mcp.call.{WRITE_TOOL}.denied",
        f"mcp.call.{ORDERS}.denied",
    }
    assert expected <= {row["action"] for row in audit if row["mcp_token_id"] == token_id}
    assert expected <= {
        row["action"]
        for row in persisted
        if row["mcp_token_id"] == token_id and row["workspace_id"] == case.workspace
    }
    assert_no_plaintext(serialized(audit) + serialized(persisted), token)


@pytest.mark.mcp_warehouse
@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac05_protocol_and_web_use_same_scope_rows_and_effective_ruling(
    case: Case,
) -> None:
    ready_green(case)

    async def compare() -> None:
        for scope, expected in VISIBLE_ROWS.items():
            web = web_overview(case, scope)
            _, token = issue(case, scope)
            async with mcp_session("http-sse", http_origin, token) as session:
                order_body = result_data(await session.call_tool(ORDERS, {}))
                cash_body = result_data(await session.call_tool(RECEIVABLES, {}))
                metrics = result_data(await session.call_tool(METRICS, {}))
                # AC-01 企业工具返回业务对象与原单见证，省略映射用的物理表名。
                for body in (order_body, cash_body, metrics):
                    wire = json.dumps(body, ensure_ascii=False)
                    assert not re.search(r'"(?:table_name|target_table|source_table)"\s*:', wire)
                assert {
                    row["sales_order_no"]: Decimal(row["order_quantity"])
                    for row in order_body["rows"]
                } == {key: Decimal(row["order_quantity"]) for key, row in orders(web).items()}
                assert {
                    row["contract_no"]: Decimal(row["outstanding_amount"])
                    for row in cash_body["rows"]
                } == {
                    key: Decimal(row["outstanding_amount"]) for key, row in receivables(web).items()
                }
                assert metrics["ruling_version_id"] == web["ruling_version_id"]
                delivered = next(
                    row for row in metrics["metrics"] if row["code"] == "delivered_quantity"
                )
                assert Decimal(delivered["value"]) == sum(5 + i for i in expected)

    with serve_http() as http_origin:
        _, bound = issue(case, "SELF_ONLY")
        for auth, expected in (
            ({}, (401, 403)),
            (case.users["ALL"].auth, (401, 403)),
            (headers(bound, case.other_workspace), (403,)),
        ):
            with httpx.stream("GET", http_origin + SSE, headers=auth, timeout=5) as response:
                assert_status(response, *expected)
        asyncio.run(compare())


def numbered_qa_materials(request: JsonObject) -> dict[int, str] | None:
    messages = request.get("messages", [])
    if (
        len(messages) < 2
        or messages[0]["role"] != "system"
        or "仅用本轮资料编号标注实际引用" not in messages[0]["content"]
        or messages[1]["role"] != "user"
    ):
        return None

    evidence = json.loads(messages[1]["content"]).get("资料")
    if not isinstance(evidence, str) or not evidence.strip():
        return {}
    materials: dict[int, str] = {}
    for block in re.split(r"\n\n(?=资料 [1-9][0-9]*，)", evidence):
        header, _, excerpt = block.partition("\n")
        marker = re.fullmatch(r"资料 ([1-9][0-9]?)，(.+)", header)
        if marker is None or not marker[2].strip() or not excerpt.strip():
            return {}
        index = int(marker[1])
        if index != len(materials) + 1:
            return {}
        materials[index] = block
    return materials


class LocalModelTraffic(list[str]):
    cite_qa_materials = True

    def __init__(self) -> None:
        super().__init__()
        self.wire_requests: list[tuple[str, bytes]] = []


@pytest.fixture
def local_model(monkeypatch: pytest.MonkeyPatch) -> Iterator[LocalModelTraffic]:
    """仅替换外部模型 HTTP 响应。识别、索引、排序、权限与引用保留实际应用逻辑。"""
    submitted = LocalModelTraffic()

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            submitted.wire_requests.append((self.path, payload))
            request = json.loads(payload)
            submitted.append(serialized(request))
            if self.path == "/v1/embeddings":
                texts = request["input"]
                reply = {
                    "data": [
                        {"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(texts)
                    ]
                }
            elif self.path == "/v1/chat/completions":
                content = "请按本次可查依据核对业务。"
                materials = numbered_qa_materials(request)
                if materials is not None:
                    if submitted.cite_qa_materials:
                        content += "".join(f"[{index}]" for index in materials)
                    if request.get("response_format", {}).get("type") in {"json_schema", "json_object"}:
                        content = serialized({"answer": content})
                reply = {"choices": [{"message": {"content": content}}]}
            else:
                self.send_error(404)
                return
            body = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as model:
        monkeypatch.setenv("DEFAULT_LLM_BASE_URL", f"http://127.0.0.1:{model.server_port}/v1")
        monkeypatch.setenv("DEFAULT_LLM_API_KEY", "")
        monkeypatch.setenv("LLM_MOCK_MODE", "false")
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            yield submitted
        finally:
            model.shutdown()
            thread.join()


@dataclass(frozen=True)
class Documents:
    space: ObjectId
    visible: dict[str, set[ObjectId]]
    company_id: ObjectId
    secret_id: ObjectId
    forbidden_filenames: dict[str, set[str]]


def create_documents(case: Case) -> Documents:
    all_user, worker = case.users["ALL"], case.users["SELF_ONLY"]
    members = [Member(user.id, user.username, user.auth) for user in (all_user, worker)]
    space = create_space(case.client, case.admin, "AC05 合同资料", members)
    admin_id = read(case.client, case.admin, f"{API}/auth/me")["user_id"]
    admin_grant = {"user_id": admin_id, "access": "READ"}
    parent = {"dept_id": case.sales, "include_children": True}
    worker_read = {"user_id": worker.id, "access": "READ"}

    def put(
        filename: str,
        marker: str,
        scope: str,
        *,
        departments: list[JsonObject] | None = None,
        grants: list[JsonObject] | None = None,
        **metadata: object,
    ) -> ObjectId:
        original = handover_pdf(marker)
        if marker == "QZSECRT":
            original = original.replace(b"Confidential handover", b"Quoted 9375147 amount")
        doc = upload_original(
            case.client,
            case.admin,
            space,
            filename,
            original,
            scope_type=scope,
            department_grants=departments or [],
            user_grants=[admin_grant, *(grants or [])],
            **metadata,
        )
        recognized_text = serialized(recognized(case.client, case.admin, doc))
        if marker not in recognized_text:
            pytest.fail(f"电子原件未读回合成标记 {marker}", pytrace=False)
        if marker == "QZSECRT":
            assert "9375147" in recognized_text
        return doc

    company = put("公司交接甲.pdf", "ACODOCA", "COMPANY")
    dept = put("销售中心附件.pdf", "ACODOCB", "COMBINED", departments=[parent])
    personal = put("员工本人附件.pdf", "ACODOCC", "USER", grants=[worker_read])
    discover = put(
        "仅可见文件名.pdf",
        "ACODOCD",
        "COMPANY",
        grants=[{"user_id": worker.id, "access": "DISCOVER"}],
    )
    denied = put(
        "企业范围个人拒绝.pdf",
        "ACODOCE",
        "COMPANY",
        grants=[{"user_id": worker.id, "access": "DENY"}],
    )
    unknown = put("生效状态未知附件.pdf", "ACODOCF", "COMPANY", status="UNKNOWN")
    secret = put(
        "合同核价保密页.pdf", "QZSECRT", "USER", grants=[{"user_id": all_user.id, "access": "READ"}]
    )
    dept_only = upload_original(
        case.client,
        case.admin,
        space,
        "本部门附件.pdf",
        handover_pdf("ACODOCG"),
        scope_type="DEPT",
        department_grants=[parent],
    )
    assert "ACODOCG" in serialized(recognized(case.client, all_user.auth, dept_only))
    unset = upload_original(
        case.client,
        case.admin,
        space,
        "未开放附件.pdf",
        handover_pdf("ACODOCH"),
        scope_type="UNSET",
    )
    assert_status(case.client.get(document_url(unset), headers=all_user.auth), 403, 404)

    # DEPT 与 COMBINED 都走正式 ACL。改成部门范围后验证当前读权限立即更新，再恢复组合范围。
    acl = document_url(dept, "acl")
    assert_status(
        case.client.put(
            acl,
            headers=case.admin,
            json={
                "scope_type": "DEPT",
                "department_grants": [parent],
                "user_grants": [],
            },
        ),
        204,
    )
    assert_status(case.client.get(document_url(dept), headers=all_user.auth), 200)
    assert_status(case.client.get(document_url(dept), headers=worker.auth), 403, 404)
    assert_status(
        case.client.put(
            acl,
            headers=case.admin,
            json={
                "scope_type": "COMBINED",
                "department_grants": [parent],
                "user_grants": [admin_grant],
            },
        ),
        204,
    )
    assert_status(case.client.get(document_url(discover), headers=worker.auth), 200)
    assert_status(case.client.get(document_url(discover, "preview"), headers=worker.auth), 403, 404)
    assert_status(case.client.get(document_url(denied), headers=worker.auth), 403, 404)
    assert_status(case.client.get(document_url(unknown, "recognition"), headers=worker.auth), 200)
    (contract,) = contract_records(case.client, case.admin, f"{CON}3")
    for doc in (company, secret):
        linked = case.client.put(
            document_url(doc, "contract-link"),
            headers=case.admin,
            json={"record_id": contract["id"]},
        )
        assert_status(linked, 200)
    assert linked_document(case.client, all_user.auth, secret)["record_id"] == contract["id"]
    assert_status(
        case.client.get(document_url(secret, "contract-link"), headers=worker.auth), 403, 404
    )

    checklist = read(case.client, case.admin, CHECKLISTS)
    stage = checklist["summary"]["stages"][0]["stage_code"]
    item = create_item(case.client, case.admin, item_payload(stage))
    create_note(case.client, case.admin, item["id"], content=ARCHIVE_MARKER)
    upload_attachment(case.client, case.admin, item["id"])
    fde = serialized(read(case.client, case.admin, ARCHIVE))
    assert ARCHIVE_MARKER in fde and FILENAME in fde
    assert_status(case.client.get(ARCHIVE, headers=worker.auth), 403)
    return Documents(
        space,
        {
            "ALL": {company, dept, dept_only, discover, denied, secret},
            "SELF_ONLY": {company, personal},
        },
        company,
        secret,
        {
            "ALL": {"员工本人附件.pdf", "生效状态未知附件.pdf", "未开放附件.pdf"},
            "SELF_ONLY": {
                "销售中心附件.pdf",
                "本部门附件.pdf",
                "仅可见文件名.pdf",
                "企业范围个人拒绝.pdf",
                "生效状态未知附件.pdf",
                "未开放附件.pdf",
                "合同核价保密页.pdf",
                "QZSECRT",
                "9375147",
            },
        },
    )


type Anchor = tuple[ObjectId, int, tuple[float, ...]]


def anchor_locations(data: JsonObject) -> set[Anchor]:
    # 拟定 MCP citations，锚点语义沿用现有知识问答的 document_id、page_no、bbox。
    return {
        (item["document_id"], item["page_no"], tuple(item["bbox"])) for item in data["citations"]
    }


def wait_for_knowledge_fixture(case: Case) -> None:
    # 识别 READY 后索引还在异步提交。先收齐准备任务，再用另一个进程或连接做协议竞态。
    app = case.client.app
    assert isinstance(app, FastAPI)
    factory = app.state.session_factory
    deadline = monotonic() + 12
    while monotonic() < deadline:
        with factory() as db:
            unfinished = db.scalar(
                select(Task.id)
                .where(
                    Task.kind.in_(("recognize", "index_recognition")),
                    Task.state.in_(("QUEUED", "RUNNING")),
                )
                .limit(1)
            )
        if unfinished is None:
            return
        sleep(0.04)
    pytest.fail("协议用例的知识夹具未完成后台准备")


def web_document_locations(case: Case, documents: Documents) -> dict[str, set[Anchor]]:
    locations = {}
    for scope, expected in documents.visible.items():
        web = ask(case.client, case.users[scope].auth, documents.space, "核对本空间的交接依据")
        anchors = anchor_locations(web)
        assert {doc for doc, _, _ in anchors} == expected
        assert all(page == 1 and len(box) == 4 for _, page, box in anchors)
        assert all(text not in serialized(web) for text in documents.forbidden_filenames[scope])
        locations[scope] = anchors
    return locations


def test_ac05_existing_web_knowledge_search_filters_formal_anchors_and_fde_archive(
    case: Case,
) -> None:
    confirm_ruling(case, land_warehouse(case))
    web_document_locations(case, create_documents(case))


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac05_protocol_search_uses_same_current_file_acl_and_formal_anchors(
    case: Case,
) -> None:
    confirm_ruling(case, land_warehouse(case))
    documents = create_documents(case)
    web = web_document_locations(case, documents)
    assert_status(publish(case), 200, 204)
    wait_for_knowledge_fixture(case)

    async def compare() -> None:
        for scope, anchors in web.items():
            _, token = issue(case, scope)
            async with mcp_session("http-sse", http_origin, token) as session:
                results = result_data(
                    await session.call_tool(
                        SEARCH,
                        {
                            "space_id": documents.space,
                            "query": "核对本空间的交接依据",
                        },
                    )
                )
                assert anchor_locations(results) == anchors
                assert not any(
                    text in serialized(results) for text in documents.forbidden_filenames[scope]
                )
                archive = result_data(
                    await session.call_tool(
                        SEARCH,
                        {
                            "space_id": documents.space,
                            "query": ARCHIVE_MARKER,
                        },
                    )
                )
                assert ARCHIVE_MARKER not in serialized(archive) and FILENAME not in serialized(
                    archive
                )
                if scope == "SELF_ONLY":
                    manager = case.users["ALL"]
                    updated = case.client.put(
                        document_url(documents.company_id, "acl"),
                        headers=case.admin,
                        json={
                            "scope_type": "USER",
                            "user_grants": [{"user_id": manager.id, "access": "READ"}],
                        },
                    )
                    assert_status(updated, 204)
                    question = "核对本空间的交接依据"
                    web_changed = ask(
                        case.client, case.users[scope].auth, documents.space, question
                    )
                    changed = result_data(
                        await session.call_tool(
                            SEARCH,
                            {
                                "space_id": documents.space,
                                "query": question,
                            },
                        )
                    )
                    remaining = {anchor for anchor in anchors if anchor[0] != documents.company_id}
                    assert anchor_locations(changed) == anchor_locations(web_changed) == remaining
                    assert "公司交接甲.pdf" not in serialized(changed)

    with serve_http(sqlite_inline_worker=False) as http_origin:
        asyncio.run(compare())


@pytest.fixture
def yellow_documents(case: Case) -> Documents:
    confirm_ruling(case, land_warehouse(case, local_gap=True))
    documents = create_documents(case)
    register_gap(case)
    return documents


SCENARIO_CONTRACT = f"{CON}3"
SCENARIO_PRIVATE_FILE = "合同核价保密页.pdf"
SCENARIO_PRIVATE_AMOUNT = "37.45"
SCENARIO_PRIVATE_CLAUSE = f"预付款金额：{SCENARIO_PRIVATE_AMOUNT}元"
SCENARIO_PRIVATE_MATERIAL = (
    SCENARIO_PRIVATE_FILE,
    SCENARIO_PRIVATE_CLAUSE,
    SCENARIO_PRIVATE_AMOUNT,
)


def receivables_contract_pdf(clause: str) -> bytes:
    """与 #21 原件采用相同的电子正文构造，独立于 #21 测试模块。"""
    lines = ("设备销售合同", f"合同编号：{SCENARIO_CONTRACT}", f"甲方（买方）：{CUSTOMER}", clause)
    words = b" T* ".join(
        b"<" + line.encode("utf-16-be").hex().encode("ascii") + b"> Tj" for line in lines
    )
    stream = b"BT /F1 16 Tf 30 520 Td 28 TL " + words + b" ET\n"
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 600] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >>"
        ),
        (
            b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light "
            b"/Encoding /UniGB-UCS2-H /DescendantFonts [5 0 R] >>"
        ),
        (
            b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> /DW 1000 >>"
        ),
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    )
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    xref = len(pdf)
    pdf.extend(b"xref\n0 7\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return bytes(pdf)


@pytest.fixture
def yellow_receivables_evidence(case: Case) -> dict[str, dict[ObjectId, JsonObject]]:
    confirm_ruling(case, land_warehouse(case, local_gap=True, worker_payment_no="raw_AC05-PAY-3"))
    register_gap(case)
    chair, worker = case.users["ALL"], case.users["SELF_ONLY"]
    space = create_space(
        case.client,
        case.admin,
        "AC05 回款合同原件",
        [Member(actor.id, actor.username, actor.auth) for actor in (chair, worker)],
    )
    admin_id = read(case.client, case.admin, f"{API}/auth/me")["user_id"]
    (record,) = contract_records(case.client, case.admin, SCENARIO_CONTRACT)

    def upload(filename: str, clause: str, scope_type: str, *reader_ids: ObjectId) -> ObjectId:
        doc = upload_original(
            case.client,
            case.admin,
            space,
            filename,
            receivables_contract_pdf(clause),
            scope_type=scope_type,
            user_grants=[{"user_id": user_id, "access": "READ"} for user_id in reader_ids],
        )
        assert clause in serialized(recognized(case.client, chair.auth, doc))
        response = case.client.put(
            document_url(doc, "contract-link"), headers=case.admin, json={"record_id": record["id"]}
        )
        assert_status(response, 200)
        assert linked_document(case.client, chair.auth, doc)["record_id"] == record["id"]
        return doc

    public_clause = "合同总金额：103元"
    company = upload("公司回款合同.pdf", public_clause, "COMPANY", admin_id)
    secret = upload(SCENARIO_PRIVATE_FILE, SCENARIO_PRIVATE_CLAUSE, "USER", admin_id, chair.id)

    def formal(actor: Account, doc: ObjectId, field: str, clause: str) -> JsonObject:
        path = document_url(doc, "formal-evidence")
        formal_rows = read_list(case.client, actor.auth, path)
        assert formal_rows, f"合同原件 {doc} 未生成可供归因的正式依据"
        (item,) = formal_rows
        assert item["document_id"] == doc and item["field"] == field
        reference = read(case.client, actor.auth, f"{path}/{item['id']}")
        assert reference["eligible_for_formal"] and reference["document_id"] == doc
        (source,) = reference["evidence"]
        assert source["page_no"] == 1 and clause in source["text"]
        left, top, right, bottom = source["bbox"]
        assert 0 <= left < right <= 1 and 0 <= top < bottom <= 1
        return {**source, "evidence_id": item["id"]}

    company_chair = formal(chair, company, "contract_total", public_clause)
    company_worker = formal(worker, company, "contract_total", public_clause)
    assert company_chair == company_worker
    secret_chair = formal(chair, secret, "advance_payment", SCENARIO_PRIVATE_CLAUSE)
    for route in (
        document_url(secret, "contract-link"),
        document_url(secret, "formal-evidence"),
        document_url(secret, f"formal-evidence/{secret_chair['evidence_id']}"),
    ):
        assert_status(case.client.get(route, headers=worker.auth), 403, 404)
    return {
        "ALL": {company: company_chair, secret: secret_chair},
        "SELF_ONLY": {company: company_worker},
    }


def warning_terms(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if item is True:
                yield str(key)
            else:
                yield from warning_terms(item)
    elif isinstance(value, list):
        for item in value:
            yield from warning_terms(item)


def assert_yellow_warning(warnings: object, limitations: object, *, can_view_source: bool) -> None:
    # 拟定 warnings、limitations。具体类别和限制可用结构化值或受控文案表达。
    assert any(RECEIPT_GAP.search(term) for term in warning_terms(warnings)), "缺少签收依据缺口类别"
    assert any(VERIFIED_RECEIPTS_ONLY.search(term) for term in warning_terms(limitations)), (
        "缺少仅依据可核查签收记录的限制"
    )
    if can_view_source:
        assert GAP_SHIPMENT in serialized(warnings)


def assert_no_private_gap_material(*surfaces: object) -> None:
    payload = serialized(surfaces)
    leaked = sorted(marker for marker in PRIVATE_GAP_TEXT.values() if marker in payload)
    assert not leaked, f"企业输出或模型入参出现缺口登记的自由文本 {leaked}"


def assert_no_hidden_gap_material(*surfaces: object) -> None:
    assert_no_private_gap_material(*surfaces)
    outside_scope = VISIBLE_ROWS["ALL"] - VISIBLE_ROWS["SELF_ONLY"]
    hidden = {GAP_SHIPMENT} | {
        f"{prefix}{i}"
        for prefix in (ORD, CON, "AC05-SH-", "AC05-WO-", "AC05-INV-", "AC05-PAY-")
        for i in outside_scope
    }
    payload = serialized(surfaces)
    leaked = sorted(marker for marker in hidden if marker in payload)
    assert not leaked, f"仅本人响应或模型入参出现范围外的合成标记 {leaked}"


def yellow_call_data(result: CallToolResult, scope: str) -> JsonObject:
    value = result_data(result)
    can_view_source = scope == "ALL"
    assert_yellow_warning(value["warnings"], value["limitations"], can_view_source=can_view_source)
    packet = result.model_dump(mode="json", by_alias=True)
    if can_view_source:
        assert_no_private_gap_material(packet)
    else:
        # 同时检查结构化内容、兼容文本与协议结果的其他公开字段。
        assert_no_hidden_gap_material(packet)
    return value


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac05_yellow_warns_on_each_order_receivable_metric_and_document_call(
    case: Case,
    yellow_documents: Documents,
) -> None:
    assert_status(publish(case, confirm=True), 200, 204)
    # 主应用完成发证和所有附件的异步索引后，再让 SSE 应用写入授权审计。
    tokens = {scope: issue(case, scope)[1] for scope in ("ALL", "SELF_ONLY")}
    wait_for_knowledge_fixture(case)
    args = {
        ORDERS: ({}, "rows"),
        RECEIVABLES: ({}, "rows"),
        METRICS: ({}, "metrics"),
        SEARCH: (
            {"space_id": yellow_documents.space, "query": "核对本空间的交接依据"},
            "citations",
        ),
    }

    async def call() -> None:
        for scope, token in tokens.items():
            async with mcp_session("http-sse", http_origin, token) as session:
                for tool, (arguments, result_field) in args.items():
                    value = yellow_call_data(await session.call_tool(tool, arguments), scope)
                    assert value[result_field]

    with serve_http(sqlite_inline_worker=False) as http_origin:
        asyncio.run(call())


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_ac05_yellow_scenario_matches_web_facts_and_current_restricted_contract_evidence(
    case: Case,
    yellow_receivables_evidence: dict[str, dict[ObjectId, JsonObject]],
    local_model: list[str],
) -> None:
    assert_status(publish(case, confirm=True), 200, 204)
    # #21 必须真实联测，模型替身仅提供确定性文本和向量。
    scene = {"scene": "receivables", "business_date": case.day(0)}

    def scenario_anchors(value: JsonObject, scope: str) -> set[Anchor]:
        expected = yellow_receivables_evidence[scope]
        citations = [item for item in value["evidence"] if item.get("document_id")]
        assert {item["document_id"] for item in citations} == set(expected)
        assert len(citations) == len(expected)
        for item in citations:
            source = expected[item["document_id"]]
            assert item["contract_no"] == SCENARIO_CONTRACT
            assert item["evidence_id"] == source["evidence_id"]
            assert source["text"] in item["text"]
            assert item["page_no"] == source["page_no"]
            assert item["bbox"] == pytest.approx(source["bbox"], abs=1e-5)
        return anchor_locations({"citations": citations})

    async def call() -> None:
        for scope in ("ALL", "SELF_ONLY"):
            _, token = issue(case, scope)
            local_model.clear()
            async with mcp_session("http-sse", http_origin, token) as session:
                result = await session.call_tool(ANALYZE, scene)
                value = yellow_call_data(result, scope)
            mcp_prompts = serialized(local_model)
            assert "合同总金额 103元" in mcp_prompts
            if scope == "SELF_ONLY":
                assert_no_hidden_gap_material(local_model)
            local_model.clear()
            response = case.client.post(PLAYBOOK, headers=case.users[scope].auth, json=scene)
            assert_status(response, 200, 201)
            web = response.json()
            web_prompts = serialized(local_model)
            assert "合同总金额 103元" in web_prompts
            assert_no_private_gap_material(web, mcp_prompts, web_prompts)
            # 拟定 metrics、checks、evidence、evidence_notice，与 #21 同一业务结果。
            assert value["metrics"] == web["metrics"] and value["metrics"]
            assert value["checks"] == web["checks"] and value["checks"]
            assert value["mapping_version_id"] == web["mapping_version_id"]
            assert value["ruling_version_id"] == web["ruling_version_id"]
            assert scenario_anchors(value, scope) == scenario_anchors(web, scope)
            if scope == "ALL":
                assert SCENARIO_PRIVATE_AMOUNT in mcp_prompts
                assert SCENARIO_PRIVATE_AMOUNT in web_prompts
                assert Decimal(web["metrics"]["overdue_receivables"]) == 330
            else:
                assert_no_hidden_gap_material(web, local_model)
                surfaces = serialized(
                    (result.model_dump(mode="json", by_alias=True), web, mcp_prompts, web_prompts)
                )
                normalized = surfaces.replace(",", "").replace("，", "")
                assert value["evidence_notice"] == web["evidence_notice"] == RESTRICTED
                assert Decimal(web["metrics"]["overdue_receivables"]) == 83
                for evidence in (value["evidence"], web["evidence"]):
                    assert any(item.get("raw_doc_no") == "raw_AC05-PAY-3" for item in evidence)
                assert all(text not in normalized for text in SCENARIO_PRIVATE_MATERIAL)

    with serve_http() as http_origin:
        asyncio.run(call())
