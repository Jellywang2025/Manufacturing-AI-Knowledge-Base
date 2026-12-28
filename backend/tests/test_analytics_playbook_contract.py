"""工单 #21 · AC-03。分析 HTTP 路径、权限点、请求与响应字段为拟定。

以实际账号、落仓、映射、口径和合同原件验证行为。收发模型请求仅替换外部传输。
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from json import loads

import knowledge_qa_support as external_model
import pytest
from fastapi.testclient import TestClient
from knowledge_qa_support import ModelTraffic, recognized, upload_original
from test_contract_link_transfer_contract import contract_records, linked_document
from test_knowledge_library_contract import Member, create_space, document_url, user_access

from tests.sqlite_case_template import (
    SqliteCaseRestore,
    SqliteCaseTemplates,
    prepared_sqlite_case,
    wait_for_template_indexes,
)
from tests.test_analytics_overview_contract import (
    BUSINESS_TZ,
    INSUFFICIENT,
    OVERDUE,
    OVERVIEW,
    SUPPLEMENT,
    VIEW,
    Account,
    AccountIdentity,
    account,
    case_account_logins,
    checked,
    land_case,
    read,
    read_list,
    restore_accounts,
)
from tests.test_ingestion_raw_contract import Auth
from tests.test_metric_ruling_contract import RULINGS, SHIP, SIGN
from tests.test_system_contract import (
    API,
    CHANGED_PASSWORD,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    create_department,
    create_role,
    create_workspace,
    headers,
    login,
    role_payload,
    serialized,
)

RUNS = f"{API}/analysis/otc/runs"  # 拟定 POST
FULFILLMENT, COLLECTION = "fulfillment", "receivables"  # 拟定场景值
PLAYBOOK_READ = "analytics:playbook:read"  # 拟定操作权限
REPORT_READ = "analytics:report:read"
RECEIVABLES_DOMAIN = "analytics:metric:receivables"  # 拟定，沿用角色权限目录授权
RESTRICTED_NOTICE = "另有受限关联文件，您当前无查阅权限，本次分析未纳入其条款"
PRIVATE_FILE = "仅董事长核价单-KJ827.pdf"
PRIVATE_TEXT = "核价专线仅供董事会核对"
PRIVATE_AMOUNT = "827461.35"  # 仅写在合成机密文件，不进入业务台账
UNKNOWN_TEXT = "未定版合同备注WZ841"
PUBLIC_TEXT = "合同总金额：1200元"
MODEL_ADVICE = "建议按合同核对责任人和下次跟进日期。"
PLAYBOOK_ROLES = (
    "chair", "manager", "employee", "dept_reader", "custom_reader", "union_reader",
    "domain_denied", "outsider",
)

model_traffic = external_model.model_traffic


@dataclass(frozen=True)
class DocumentEvidence:
    id: ObjectId
    source: JsonObject
    url: str


@dataclass(frozen=True)
class PlaybookCase:
    client: TestClient
    admin: Auth
    chair: Account
    manager: Account
    employee: Account
    dept_reader: Account
    custom_reader: Account
    union_reader: Account
    domain_denied: Account
    outsider: Account
    sales: ObjectId
    today: date
    mapping: ObjectId
    shipment_batch: ObjectId
    ruling: ObjectId
    ruling_card: str
    contract_record: str
    documents: dict[str, DocumentEvidence]
    traffic: ModelTraffic


def contract_original(number: str, *terms: str) -> bytes:
    """合成电子 PDF 走真实全文识别和正式依据提取，保留原文坐标。"""
    lines = ("设备销售合同", f"合同编号：{number}", "甲方（买方）：脱敏客户甲", *terms)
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


def upload_evidence(
    client: TestClient,
    owner: Member,
    space: ObjectId,
    number: str,
    filename: str,
    terms: tuple[str, ...],
    field: str,
    *readers: Member,
) -> DocumentEvidence:
    doc = upload_original(
        client,
        owner.auth,
        space,
        filename,
        contract_original(number, *terms),
        scope_type="USER",
        user_grants=[user_access(person) for person in (owner, *readers)],
        allow_download=False,
    )
    recognized(client, owner.auth, doc)
    (record,) = contract_records(client, owner.auth, number)
    assert linked_document(client, owner.auth, doc)["record_id"] == record["id"]
    path = document_url(doc, "formal-evidence")
    available = read_list(client, owner.auth, path)
    (evidence,) = [row for row in available if row["field"] == field]
    assert evidence["evidence"]
    source = evidence["evidence"][0]
    assert source["page_no"] == 1 and any(term in source["text"] for term in terms)
    left, top, right, bottom = source["bbox"]
    assert 0 <= left < right <= 1 and 0 <= top < bottom <= 1
    return DocumentEvidence(doc, source, f"{path}/{evidence['id']}")


def active_version(client: TestClient, auth: Auth, card: str, method: str, day: date) -> ObjectId:
    version = client.post(
        f"{card}/versions", headers=auth, json={"method": method, "effective_on": day.isoformat()}
    )
    checked(version, 201)
    return version.json()["id"]


@dataclass(frozen=True)
class PlaybookSeed:
    workspace: ObjectId
    identities: tuple[AccountIdentity, ...]
    sales: ObjectId
    today: date
    mapping: ObjectId
    shipment_batch: ObjectId
    ruling: ObjectId
    ruling_card: str
    contract_record: str
    documents: tuple[tuple[str, ObjectId, str, str], ...]

    @classmethod
    def capture(cls, prepared: PlaybookCase) -> "PlaybookSeed":
        actors = (
            prepared.chair, prepared.manager, prepared.employee, prepared.dept_reader,
            prepared.custom_reader, prepared.union_reader, prepared.domain_denied,
            prepared.outsider,
        )
        return cls(
            int(prepared.admin["X-Workspace-Id"]), tuple(actor.identity for actor in actors),
            prepared.sales, prepared.today, prepared.mapping, prepared.shipment_batch,
            prepared.ruling, prepared.ruling_card, prepared.contract_record,
            tuple(
                (name, evidence.id, serialized(evidence.source), evidence.url)
                for name, evidence in prepared.documents.items()
            ),
        )

    def open(
        self, client: TestClient, environment: dict[str, str], traffic: ModelTraffic,
        logins: frozenset[str],
    ) -> PlaybookCase:
        token = login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        chair, manager, employee, dept, custom, union, denied, outsider = restore_accounts(
            client, PLAYBOOK_ROLES, self.identities, logins,
        )
        return PlaybookCase(
            client, headers(token["access_token"], self.workspace),
            chair, manager, employee, dept, custom, union, denied, outsider,
            self.sales, self.today, self.mapping, self.shipment_batch,
            self.ruling, self.ruling_card, self.contract_record,
            {
                name: DocumentEvidence(doc, loads(evidence), url)
                for name, doc, evidence, url in self.documents
            },
            traffic,
        )


@pytest.fixture
def playbook_case(
    request: pytest.FixtureRequest,
    open_client: OpenClient,
    isolated_env: dict[str, str],
    model_traffic: ModelTraffic,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[PlaybookCase]:
    monkeypatch.setenv("DEFAULT_LLM_BASE_URL", external_model.MODEL_URL)
    monkeypatch.setenv("LLM_MOCK_MODE", "false")
    model_traffic.answer = MODEL_ADVICE
    today = datetime.now(BUSINESS_TZ).date()
    logins = case_account_logins(request, PLAYBOOK_ROLES)

    def provision(client: TestClient) -> PlaybookCase:
        token = admin_token(client, isolated_env)
        workspace = create_workspace(client, token, "playbook-case", "合成经营案例工厂")["id"]
        other = create_workspace(client, token, "playbook-peer", "其他经营案例工厂")["id"]
        admin, other_admin = headers(token, workspace), headers(token, other)
        sales = create_department(client, admin, "销售部")["id"]
        child = create_department(client, admin, "销售一组", sales)["id"]
        finance = create_department(client, admin, "财务部")["id"]
        foreign_dept = create_department(client, other_admin, "异厂财务部")["id"]
        registered = {row["code"] for row in read_list(client, admin, f"{API}/system/permissions")}
        viewer = {VIEW, PLAYBOOK_READ, REPORT_READ, "knowledge:read", "ontology:mapping:read"}

        def role(
            scope: str,
            *,
            code: str,
            custom: list[ObjectId] | None = None,
            domain: bool = True,
            extra: tuple[str, ...] = (),
            owner: Auth = admin,
        ) -> ObjectId:
            requested = viewer | set(extra) | ({RECEIVABLES_DOMAIN} if domain else set())
            # 候选未注册的拟定权限由后续实现接通。已上线权限用真实角色配置。
            payload = role_payload(
                scope, custom_dept_ids=custom, permissions=sorted(requested & registered)
            )
            return create_role(client, owner, {**payload, "code": code, "name": code})["id"]

        chair_role = role(
            "ALL",
            code="analytics-chair",
            extra=(
                SUPPLEMENT,
                "knowledge:manage",
                "knowledge:upload",
                "ontology:ruling:read",
                "ontology:ruling:create",
                "ontology:ruling:confirm",
            ),
        )
        chair = account(client, admin, "otc_chair", finance, [chair_role])
        manager = account(
            client,
            admin,
            "otc_manager",
            sales,
            [
                role("DEPT_AND_CHILD", code="analytics-manager"),
            ],
        )
        self_role = role("SELF_ONLY", code="analytics-self")
        employee = account(client, admin, "otc_employee", child, [self_role])
        dept = account(
            client,
            admin,
            "otc_department",
            sales,
            [
                role("DEPT_ONLY", code="analytics-department"),
            ],
        )
        custom_role = role("CUSTOM_DEPT", code="analytics-custom", custom=[sales])
        custom = account(client, admin, "otc_custom", finance, [custom_role])
        union = account(client, admin, "otc_union", finance, [custom_role, self_role])
        denied = account(
            client,
            admin,
            "otc_no_finance",
            finance,
            [
                role("ALL", code="analytics-no-domain", domain=False),
            ],
        )
        foreign_role = role("ALL", code="analytics-foreign", owner=other_admin)
        outsider = account(client, other_admin, "otc_foreign", foreign_dept, [foreign_role])
        mapping, _, shipment_batch = land_case(
            client,
            admin,
            today,
            [(dept.id, sales), (employee.id, child), (union.id, finance), (chair.id, finance)],
        )
        new_card = client.post(
            RULINGS,
            headers=chair.auth,
            json={
                "name": "场景分析交付件数",
                "metric_code": "delivered_quantity",
                "owner_user_id": chair.id,
                "mapping_version_id": mapping["id"],
                "batch_id": shipment_batch,
                "positions": [
                    {"department_id": sales, "method": SHIP},
                    {"department_id": finance, "method": SIGN},
                ],
            },
        )
        checked(new_card, 201)
        card = f"{RULINGS}/{new_card.json()['id']}"
        ruling = active_version(client, chair.auth, card, SHIP, today - timedelta(days=20))
        active_version(client, chair.auth, card, SIGN, today + timedelta(days=10))
        confirmed = client.post(
            f"{card}/snapshots",
            headers=chair.auth,
            json={
                "business_date": today.isoformat(),
            },
        )
        checked(confirmed, 200, 201)
        assert (confirmed.json()["version_id"], Decimal(confirmed.json()["value"])) == (ruling, 130)

        chairman, staff, lead = [
            Member(user.id, user.username, user.auth)
            for user in (
                chair,
                employee,
                manager,
            )
        ]
        space = create_space(client, admin, "生效合同与核价", [chairman, staff, lead])
        due = today - timedelta(days=3)
        documents = {
            "delivery": upload_evidence(
                client,
                chairman,
                space,
                "HT-01",
                "履约交货依据.pdf",
                (f"首批备件应于{due.year}年{due.month}月{due.day}日交货。",),
                "delivery_date",
                staff,
                lead,
            ),
            "public": upload_evidence(
                client,
                chairman,
                space,
                "HT-88",
                "业务合同依据.pdf",
                (PUBLIC_TEXT,),
                "contract_total",
                staff,
                lead,
            ),
            "private": upload_evidence(
                client,
                chairman,
                space,
                "HT-88",
                PRIVATE_FILE,
                (f"合同总金额：{PRIVATE_AMOUNT}元", PRIVATE_TEXT),
                "contract_total",
            ),
        }
        unknown = upload_original(
            client,
            chairman.auth,
            space,
            "未定版合同WZ841.pdf",
            contract_original("HT-88", "合同总金额：983147元", UNKNOWN_TEXT),
            version=None,
            scope_type="USER",
            user_grants=[user_access(chairman), user_access(staff)],
        )
        recognized(client, chairman.auth, unknown)
        (contract,) = contract_records(client, chairman.auth, "HT-88")
        # 当前正式挂接入口拒绝未定版本。保留已入库的阴性资料作为跨空间取材对照。
        checked(
            client.put(
                document_url(unknown, "contract-link"),
                headers=chairman.auth,
                json={"record_id": contract["id"]},
            ),
            422,
        )

        if request.node.get_closest_marker("slow") is None:
            wait_for_template_indexes(
                client, {int(unknown)} | {int(doc.id) for doc in documents.values()}
            )
        return PlaybookCase(
            client,
            admin,
            chair,
            manager,
            employee,
            dept,
            custom,
            union,
            denied,
            outsider,
            sales,
            today,
            mapping["id"],
            shipment_batch,
            ruling,
            card,
            contract["id"],
            documents,
            model_traffic,
        )

    # 快检套用已完成的资料输入。全链路慢检仍现场上传、识别、挂接及校验原文。
    with prepared_sqlite_case(
        request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates, today,
        provision, PlaybookSeed.capture,
        lambda client, seed: seed.open(client, isolated_env, model_traffic, logins),
    ) as prepared:
        yield prepared


def run_analysis(case: PlaybookCase, actor: Account, scene: str) -> JsonObject:
    # 拟定：scene、business_date 是业务参数，服务端从实际账号提取工作空间与范围。
    result = case.client.post(
        RUNS,
        headers=actor.auth,
        json={
            "scene": scene,
            "business_date": case.today.isoformat(),
        },
    )
    checked(result, 200, 201)
    return result.json()


def no_material(surface: str, *forbidden: str) -> None:
    normalized = surface.replace(",", "").replace("，", "")
    assert all(secret not in normalized for secret in forbidden)


def formal_anchor(result: JsonObject, source: DocumentEvidence) -> JsonObject:
    # 拟定 evidence[].document_id/page_no/bbox/text，几何与文字来自已确认正式原件。
    (anchor,) = [row for row in result["evidence"] if row.get("document_id") == source.id]
    assert anchor["page_no"] == source.source["page_no"]
    assert anchor["bbox"] == pytest.approx(source.source["bbox"], abs=1e-5)
    assert source.source["text"] in anchor["text"]
    return anchor


@pytest.mark.slow
@pytest.mark.sqlite_slow
def test_existing_public_data_scope_and_document_anchors_are_available(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    chair = read(case.client, case.chair.auth, OVERVIEW)
    employee = read(case.client, case.employee.auth, OVERVIEW)
    assert (chair["mapping_version_id"], chair["ruling_version_id"]) == (case.mapping, case.ruling)
    assert {row["sales_order_no"] for row in employee["orders"]} == {"0012"}
    (contract,) = [row for row in employee["receivables"] if row["contract_no"] == "HT-88"]
    assert contract["status"] == INSUFFICIENT
    assert {"payment_term", "amount_conflict"} <= set(contract["missing_items"])
    assert Decimal(contract["paid_amount"]) == 50 and contract["outstanding_amount"] is None
    (chair_record,) = contract_records(case.client, case.chair.auth, "HT-88")
    assert Decimal(chair_record["contract_amount"]) == 1200
    assert {item["id"] for item in chair_record["documents"]} == {
        case.documents["public"].id,
        case.documents["private"].id,
    }
    # 台账工作台要求全公司数据权限；员工的业务事实及原文需走各自受控入口。
    checked(
        case.client.get(
            f"{API}/knowledge/contracts",
            headers=case.employee.auth,
            params={"contract_no": "HT-88"},
        ),
        403,
    )
    visible = read(case.client, case.employee.auth, case.documents["public"].url)
    assert PUBLIC_TEXT in serialized(visible)
    checked(case.client.get(case.documents["private"].url, headers=case.chair.auth), 200)
    checked(case.client.get(case.documents["private"].url, headers=case.employee.auth), 403, 404)


@pytest.mark.parametrize(
    ("actor", "scope", "raw_orders", "shipments", "unshipped"),
    [
        pytest.param(
            actor, scope, orders, shipments, unshipped, marks=pytest.mark.case_account_logins(actor)
        )
        for actor, scope, orders, shipments, unshipped in (
            ("chair", "ALL", {"0007", "0012", "0019", "0030"}, {"SH-101", "SH-102", "SH-103"}, 165),
            ("manager", "DEPT_AND_CHILD", {"0007", "0012"}, {"SH-101", "SH-102"}, 155),
            ("dept_reader", "DEPT_ONLY", {"0007"}, {"SH-101"}, 150),
            ("custom_reader", "CUSTOM_DEPT", {"0007"}, {"SH-101"}, 150),
            ("employee", "SELF_ONLY", {"0012"}, {"SH-102"}, 5),
            ("union_reader", "CUSTOM_DEPT", {"0007", "0019"}, {"SH-101", "SH-103"}, 150),
        )
    ],
)
def test_ac03_fulfillment_is_calculated_from_each_authorized_data_scope(
    playbook_case: PlaybookCase,
    actor: str,
    scope: str,
    raw_orders: set[str],
    shipments: set[str],
    unshipped: int,
) -> None:
    case = playbook_case
    person: Account = getattr(case, actor)
    assert read(case.client, person.auth, f"{API}/auth/me")["data_scope"] == scope
    result = run_analysis(case, person, FULFILLMENT)
    # 拟定 analysis_id、mapping_version_id、ruling_version_id、batch_ids、
    # metrics、evidence[].raw_doc_no、checks[].passed、chart.series、warnings、limitations、narrative。
    assert (
        result["mapping_version_id"] == case.mapping and result["ruling_version_id"] == case.ruling
    )
    assert case.shipment_batch in result["batch_ids"]
    facts = result["metrics"]
    assert Decimal(str(facts["unshipped_quantity"])) == unshipped
    raw = {row.get("raw_doc_no") for row in result["evidence"]}
    assert raw & {"0007", "0012", "0019", "0030"} == raw_orders
    assert raw & {"SH-101", "SH-102", "SH-103"} == shipments
    assert result["checks"] and all(row["passed"] for row in result["checks"])
    assert result["chart"]["series"] and result["limitations"]
    assert MODEL_ADVICE in result["narrative"]
    if actor == "chair":
        assert Decimal(str(facts["shipment_difference"])) == 10
        assert Decimal(str(facts["awaiting_receipt_quantity"])) == 55
        assert Decimal(str(facts["unallocated_quantity"])) == 10
        formal_anchor(result, case.documents["delivery"])
        assert "分配待定" in serialized(result)
        assert "缺签收凭据" in serialized(result)


@pytest.mark.case_account_logins("chair", "manager", "employee")
def test_ac03_receivables_validate_book_values_and_prune_confidential_model_input(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    start = len(case.traffic.prompts)
    full = run_analysis(case, case.chair, COLLECTION)
    owner_prompts = case.traffic.prompts[start:]
    assert owner_prompts, "须实际捕获有权账号发往外部模型替身的输入"
    owner_prompt = "\n".join(owner_prompts)
    assert PRIVATE_AMOUNT in owner_prompt.replace(",", "")  # 阳性对照，证明收集点能看到真实输入
    no_material(owner_prompt, UNKNOWN_TEXT, "983147")
    formal_anchor(full, case.documents["private"])
    assert Decimal(str(full["metrics"]["overdue_receivables"])) == 450
    assert Decimal(str(full["metrics"]["upcoming_receivables"])) == 1400

    manager = run_analysis(case, case.manager, COLLECTION)
    assert Decimal(str(manager["metrics"]["upcoming_receivables"])) == 800
    assert Decimal(str(manager["metrics"]["overdue_receivables"])) == 450
    assert "HT-TRIGGER" not in serialized(manager)

    start = len(case.traffic.prompts)
    restricted = run_analysis(case, case.employee, COLLECTION)
    prompts = case.traffic.prompts[start:]
    assert prompts, "须实际捕获受限账号发往外部模型替身的输入"
    staff_prompt = "\n".join(prompts)
    no_material(staff_prompt, PRIVATE_FILE, PRIVATE_TEXT, PRIVATE_AMOUNT, UNKNOWN_TEXT, "983147")
    no_material(
        serialized(restricted), PRIVATE_FILE, PRIVATE_TEXT, PRIVATE_AMOUNT, UNKNOWN_TEXT, "983147"
    )
    assert "HT-88" in staff_prompt and re.search(r"\b1200(?:\.0+)?\b", staff_prompt)
    assert restricted["evidence_notice"] == RESTRICTED_NOTICE  # 拟定字段，文案已冻结
    formal_anchor(restricted, case.documents["public"])
    assert any(row.get("raw_doc_no") == "PAY-88" for row in restricted["evidence"])
    assert all(
        row.get("document_id") != case.documents["private"].id for row in restricted["evidence"]
    )
    assert Decimal(str(restricted["metrics"]["overdue_receivables"])) == 0
    assert restricted["warnings"] and "HT-88" in serialized(restricted["warnings"])
    assert restricted["checks"] and restricted["chart"]["series"] and restricted["limitations"]
    assert MODEL_ADVICE in restricted["narrative"]


@pytest.mark.case_account_logins("chair", "employee")
def test_ac03_live_receivables_binds_only_authorized_contract_evidence(playbook_case: PlaybookCase) -> None:
    case = playbook_case
    run = run_analysis(case, case.chair, COLLECTION)
    anchor = formal_anchor(run, case.documents["public"])
    (basis,) = [
        item for item in run["contract_evidence_basis"] if item["evidence_id"] == anchor["evidence_id"]
    ]
    assert set(basis) == {"evidence_id", "binding"}
    assert re.fullmatch(r"[0-9a-f]{64}", basis["binding"])
    exposes_record = case.contract_record in serialized(run)
    assert not exposes_record
    receipt = case.client.get(f"{API}/knowledge/contracts", headers=case.chair.auth, params={
        "contract_no": "HT-88", "record_id": case.contract_record, "analysis_receipt": "true",
    })
    checked(receipt, 200)
    (record,) = receipt.json()
    (reference,) = [
        item for item in record["analysis_receipt"]["references"] if item["document_id"] == anchor["document_id"]
    ]
    assert reference["record_id"] == case.contract_record
    assert reference["document_version"] == anchor["document_version"]
    matches = basis in reference["evidence_bindings"]
    assert matches
    assert "contract_record_id" not in anchor

    limited = run_analysis(case, case.employee, COLLECTION)
    formal_anchor(limited, case.documents["public"])
    assert not limited.get("contract_evidence_basis")
    exposes_record = case.contract_record in serialized(limited)
    assert not exposes_record


@pytest.mark.case_account_logins("chair", "employee", "outsider", "domain_denied")
def test_ac03_rejects_unapproved_query_input_and_sensitive_domain_without_side_effects(
    playbook_case: PlaybookCase,
) -> None:
    case = playbook_case
    client = case.client
    run_analysis(case, case.employee, FULFILLMENT)
    before = read(client, case.chair.auth, OVERVIEW)
    prompt_count = len(case.traffic.prompts)
    authorized = {"scene": FULFILLMENT, "business_date": case.today.isoformat()}
    # 场景入口拒绝调用者提供 SQL。现有 #20 护栏测试另直接覆盖 SQLGlot 的 SQL AST。
    for sql in (
        "UPDATE main.raw_overview_sales_orders SET order_quantity = 0",
        'SELECT "责任人编号" FROM main.raw_overview_sales_orders',
    ):
        response = client.post(RUNS, headers=case.employee.auth, json={**authorized, "sql": sql})
        checked(response, 400, 403, 422)
    checked(
        client.post(
            RUNS,
            headers={**case.outsider.auth, "X-Workspace-Id": str(case.chair.workspace)},
            json=authorized,
        ),
        403,
        404,
    )
    checked(
        client.post(
            RUNS,
            headers=case.domain_denied.auth,
            json={
                **authorized,
                "scene": COLLECTION,
            },
        ),
        403,
    )
    assert len(case.traffic.prompts) == prompt_count
    assert read(client, case.chair.auth, OVERVIEW) == before
    assert any(row["status"] == OVERDUE for row in before["receivables"])
