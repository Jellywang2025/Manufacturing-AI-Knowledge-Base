"""工单 #15，AC-06：从真实合同台账、资料库和实施档案验证受控原件。"""

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Queue
from threading import Event
from time import monotonic
from urllib.parse import quote

import knowledge_qa_support as support
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from knowledge_qa_support import (
    ModelTraffic,
    ask,
    assert_status,
    recognized,
    upload_original,
)
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session
from test_fde_checklist_contract import (
    ARCHIVE,
    ATTACHMENTS,
    CHECKLISTS,
    ITEMS,
    create_note,
    get_json,
)
from test_knowledge_library_contract import (
    LIBRARY_PERMISSIONS,
    ORIGINAL,
    SPACES,
    Library,
    create_space,
    document_url,
    library_users,
    list_documents,
    member,
    user_access,
)
from test_system_contract import (
    API,
    JsonObject,
    ObjectId,
    create_department,
    create_role,
    create_workspace,
    headers,
    role_payload,
    serialized,
)

from app.modules.knowledge.models import Space
from app.modules.knowledge.qa_material import lock_material
from app.modules.knowledge.qa_models import ContractLink
from app.modules.ontology import mapping_service
from app.modules.system.models import AuditLog, Role, Workspace
from app.modules.system.service import audit
from tests.raw_warehouse_support import backend_pid
from tests.test_knowledge_upload_atomicity import short_upload_session
from tests.test_ontology_mapping_contract import MAPPINGS, activate, land_sheet, landed_mapping

CONTRACTS = f"{API}/knowledge/contracts"
CUSTOMER = "脱敏客户甲"
FOREIGN_CUSTOMER = "脱敏客户乙"
qa_library = support.qa_library
model_traffic = support.model_traffic


def contract_pdf(number: str, buyer: str) -> bytes:
    # 在 PDF 电子正文写入业务标签与两项匹配依据，识别和字段判断走产品默认流程。
    lines = ("设备销售合同", f"合同编号：{number}", f"甲方（买方）：{buyer}")
    stream = (
        b"BT /F1 18 Tf 30 520 Td 30 TL "
        + b" T* ".join(
            b"<" + value.encode("utf-16-be").hex().encode("ascii") + b"> Tj" for value in lines
        )
        + b" ET\n"
    )
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 600] "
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
    result = bytearray(b"%PDF-1.4\n")
    offsets = []
    for object_id, obj in enumerate(objects, start=1):
        offsets.append(len(result))
        result.extend(b"%d 0 obj\n%s\nendobj\n" % (object_id, obj))
    xref = len(result)
    result.extend(b"xref\n0 7\n0000000000 65535 f \n")
    for offset in offsets:
        result.extend(b"%010d 00000 n \n" % offset)
    result.extend(b"trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref)
    return bytes(result)


def contract_link_path(document_id: ObjectId) -> str:
    # 拟定：资料详情供有权经办人查看关联和提交核对结果。
    return document_url(document_id, "contract-link")


def contract_records(client: TestClient, auth: dict[str, str], number: str) -> list[JsonObject]:
    # 拟定：从已生效映射的合同台账按合同号核实源记录，并获取获准的原件链接。
    response = client.get(CONTRACTS, headers=auth, params={"contract_no": number})
    assert response.status_code == 200, (
        f"已生效映射的合同台账应提供业务原件入口，HTTP {response.status_code}: {response.text}"
    )
    return response.json()


def linked_document(client: TestClient, auth: dict[str, str], doc: ObjectId) -> JsonObject:
    response = client.get(contract_link_path(doc), headers=auth)
    assert response.status_code == 200, (
        f"合同资料应提供关联核对状态，HTTP {response.status_code}: {response.text}"
    )
    return response.json()


def test_contract_list_disregards_inactive_company_scope(qa_library: Library) -> None:
    client, token, workspace = qa_library
    admin = headers(token, workspace)
    department = create_department(client, admin, "合同流转组")["id"]
    scoped = create_role(client, admin, role_payload(
        "SELF_ONLY", permissions=["ontology:mapping:read"],
    ))["id"]
    company = create_role(client, admin, role_payload("ALL"))["id"]
    from tests.test_analytics_overview_contract import account

    reader = account(client, admin, "ledger_reader", department, [scoped, company])
    assert_status(client.get(CONTRACTS, headers=reader.auth), 200)
    app = client.app
    assert isinstance(app, FastAPI)
    with app.state.session_factory.begin() as db:
        # 模拟旧账保留的绑定。访问检查须使用角色当前状态。
        db.get_one(Role, company).is_active = False
    assert_status(client.get(CONTRACTS, headers=reader.auth), 403)


def test_ac06_contract_auto_link_reads_activated_warehouse_and_manual_review_handles_ambiguity(
    qa_library: Library, model_traffic: ModelTraffic
) -> None:
    client, token, workspace_id = qa_library
    admin = headers(token, workspace_id)
    local_mapping = landed_mapping(client, admin, merged=False)
    cols = ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"]
    duplicate_batch = land_sheet(
        client,
        admin,
        "contracts",
        cols,
        [
            ("HT-77", "C-01", "direct", "2026-05-02", 200),
            ("HT-77", "C-01", "direct", "2026-05-03", 300),
        ],
    )
    active = activate(client, admin, local_mapping)

    other_workspace = create_workspace(client, token, "contracts-other", "另一家签约工厂")
    other_admin = headers(token, other_workspace["id"])
    foreign_mapping = landed_mapping(client, other_admin, merged=False)
    other_batch = land_sheet(
        client,
        other_admin,
        "contracts",
        cols,
        [
            ("HT-99", "C-01", "direct", "2026-05-02", 400),
        ],
    )
    foreign_active = activate(client, other_admin, foreign_mapping)
    assert active["id"] != foreign_active["id"]
    for auth, version in ((admin, active), (other_admin, foreign_active)):
        version_response = client.get(f"{MAPPINGS}/versions/{version['id']}", headers=auth)
        assert_status(version_response, 200)
        assert "raw_contracts" in version_response.json()["yaml"]

    department = create_department(client, admin, "合同经办部")
    clerk_role = create_role(
        client,
        admin,
        role_payload(
            "ALL",
            permissions=[
                *LIBRARY_PERMISSIONS,
                "knowledge:manage",
                "ontology:mapping:read",
            ],
        ),
    )
    reader_role = create_role(
        client,
        admin,
        {
            **role_payload("ALL", permissions=[*LIBRARY_PERMISSIONS, "ontology:mapping:read"]),
            "code": "contract-reader",
            "name": "合同只读人员",
        },
    )
    clerk = member(client, workspace_id, admin, "qa_link_clerk", department["id"], clerk_role["id"])
    reader = member(
        client, workspace_id, admin, "qa_link_reader", department["id"], reader_role["id"]
    )
    space = create_space(client, admin, "本厂合同", [clerk, reader])
    examples = (
        ("清楚且一致", "HT-01", CUSTOMER),
        ("号码模糊", "HT-0?", CUSTOMER),
        ("号码重复", "HT-77", CUSTOMER),
        ("客户不符", "HT-01", FOREIGN_CUSTOMER),
        ("仅异厂有号", "HT-99", CUSTOMER),
    )
    docs = {}
    for label, number, buyer in examples:
        doc = upload_original(
            client,
            clerk.auth,
            space,
            f"{label}.pdf",
            contract_pdf(number, buyer),
            scope_type="USER",
            allow_download=False,
            user_grants=[user_access(clerk), user_access(reader)],
        )
        docs[label] = doc
        scan = serialized(recognized(client, clerk.auth, doc))
        assert number in scan and buyer in scan
    listing = client.get(f"{SPACES}/{space}/documents", headers=clerk.auth)
    assert_status(listing, 200)
    assert set(docs.values()) <= {item["id"] for item in listing.json()}

    unique = linked_document(client, clerk.auth, docs["清楚且一致"])
    assert unique["status"] == "LINKED"
    (record,) = contract_records(client, clerk.auth, "HT-01")
    assert record["contract_no"] == "HT-01" and record["customer_name"] == CUSTOMER
    assert unique["record_id"] == record["id"]
    assert record["source_record_no"] == "HT-01" and record["source_batch_id"]
    assert {item["id"] for item in record["documents"]} == {docs["清楚且一致"]}
    for label, _, _ in examples[1:]:
        ambiguous = linked_document(client, clerk.auth, docs[label])
        assert ambiguous["status"] == "NEEDS_REVIEW" and ambiguous.get("record_id") is None
    assert contract_records(client, clerk.auth, "HT-99") == []
    (foreign_same_number,) = contract_records(client, other_admin, "HT-01")
    (foreign_only,) = contract_records(client, other_admin, "HT-99")
    assert foreign_same_number["documents"] == []
    assert foreign_only["source_batch_id"] == other_batch
    candidates = contract_records(client, clerk.auth, "HT-77")
    assert len({item["id"] for item in candidates}) == 2
    assert {item["source_batch_id"] for item in candidates} == {duplicate_batch}
    page = client.get(CONTRACTS, headers=clerk.auth, params={
        "customer_name": CUSTOMER, "source_batch_id": duplicate_batch, "limit": 1, "offset": 1,
    })
    assert_status(page, 200)
    assert page.headers["X-Total-Count"] == "2"
    assert [row["id"] for row in page.json()] == [candidates[1]["id"]]
    signed = client.get(CONTRACTS, headers=clerk.auth, params={
        "signed_from": "2026-05-03", "signed_to": "2026-05-03", "contract_no": "HT-77",
    })
    assert_status(signed, 200)
    assert signed.headers["X-Total-Count"] == "1"
    assert signed.json()[0]["signed_date"] == "2026-05-03"

    pending = docs["号码模糊"]
    path = contract_link_path(pending)
    assert_status(client.put(path, headers=reader.auth, json={"record_id": record["id"]}), 403, 404)
    assert_status(
        client.put(path, headers=clerk.auth, json={"record_id": foreign_only["id"]}), 403, 404, 422
    )
    assert linked_document(client, clerk.auth, pending)["status"] == "NEEDS_REVIEW"
    assert_status(client.put(path, headers=clerk.auth, json={"record_id": record["id"]}), 200, 204)
    resolved = linked_document(client, clerk.auth, pending)
    assert resolved["record_id"] == record["id"] and resolved["status"] == "LINKED"

    (business_record,) = contract_records(client, reader.auth, "HT-01")
    original = next(item for item in business_record["documents"] if item["id"] == pending)
    preview_url = original["preview_url"]
    assert preview_url.split("?", 1)[0] == document_url(pending, "preview")
    preview = client.get(preview_url, headers=reader.auth, follow_redirects=False)
    assert_status(preview, 200)
    assert preview.headers["content-type"].startswith("image/png")
    assert "location" not in preview.headers
    assert_status(
        client.put(
            document_url(pending, "acl"),
            headers=clerk.auth,
            json={
                "scope_type": "USER",
                "user_grants": [user_access(clerk)],
            },
        ),
        204,
    )
    denied = client.get(preview_url, headers=reader.auth, follow_redirects=False)
    assert_status(denied, 403, 404)
    assert "location" not in denied.headers
    (reopened_record,) = contract_records(client, reader.auth, "HT-01")
    assert "号码模糊.pdf" not in serialized(reopened_record)
    assert all(item["id"] != pending for item in reopened_record["documents"])


@dataclass(frozen=True)
class ContractReview:
    client: TestClient
    admin: dict[str, str]
    actor: dict[str, str]
    actor_id: int
    workspace: int
    space: int
    document: int
    record_id: str
    mapping: JsonObject
    writes: dict[int, tuple[str, bool]]

    def saved(self) -> tuple[str | None, list[int]]:
        with self.client.app.state.session_factory() as db:  # type: ignore[union-attr]
            link = db.get(ContractLink, self.document)
            events = db.scalars(
                select(AuditLog.id).where(
                    AuditLog.workspace_id == self.workspace,
                    AuditLog.resource_id == self.document,
                    AuditLog.action == "knowledge.contract.confirm",
                ),
            )
            return (link.record_id if link is not None else None), list(events)


@pytest.fixture
def contract_review(
    qa_library: Library, model_traffic: ModelTraffic, request: pytest.FixtureRequest,
) -> ContractReview:
    client, token, workspace = qa_library
    admin = headers(token, workspace)
    mapping = landed_mapping(client, admin, merged=False)
    activate(client, admin, mapping)
    department = create_department(client, admin, "合同经办部")
    role = create_role(
        client, admin, role_payload(
            "ALL", permissions=[*LIBRARY_PERMISSIONS, "knowledge:manage", "ontology:mapping:read"],
        ),
    )
    clerk = member(client, workspace, admin, "contract_short_session", department["id"], role["id"])
    space = create_space(client, admin, "待确认合同", [clerk])
    document = upload_original(
        client, clerk.auth, space, "待确认.pdf", contract_pdf("HT-0?", CUSTOMER),
        scope_type="USER", user_grants=[user_access(clerk)],
    )
    (record,) = contract_records(client, clerk.auth, "HT-01")
    # PG 默认只保留 1 KiB 活动 SQL，长权限条件会截掉末尾的锁模式。
    # 驱动侧只记连接号、表与锁模式，等待关系仍由数据库验证。
    engine = client.app.state.session_factory.kw["bind"]  # type: ignore[union-attr]
    writes: dict[int, tuple[str, bool]] = {}

    def track_write(connection, _cursor, statement, _parameters, _context, _many) -> None:
        pid = connection.connection.driver_connection.info.backend_pid
        writes.pop(pid, None)
        if statement.endswith(("FOR UPDATE", "FOR NO KEY UPDATE")):
            for table in ("kb_space", "sys_workspace"):
                if f"FROM {table}" in statement:
                    writes[pid] = (table, statement.endswith("FOR NO KEY UPDATE"))
                    break

    event.listen(engine, "before_cursor_execute", track_write)
    request.addfinalizer(lambda: event.remove(engine, "before_cursor_execute", track_write))
    return ContractReview(
        client, admin, clerk.auth, int(clerk.id), int(workspace), int(space), int(document),
        record["id"], mapping, writes,
    )


def blocked_sessions(observer: Session, holder: int, deadline: float) -> set[int]:
    # 同一行上可能已有资料读取排队，后来的写入会等待该读者的 tuple 锁。
    # 对本库取一次等待图，用 UNION 去重，保留能追溯到指定持锁者的全部连接。
    blocked = observer.scalars(text("""
        WITH RECURSIVE waits AS MATERIALIZED (
            SELECT pid, pg_blocking_pids(pid) AS blockers
            FROM pg_stat_activity WHERE datname = current_database()
        ), blocked(pid) AS (
            SELECT pid FROM waits WHERE :holder = ANY(blockers)
            UNION
            SELECT w.pid FROM waits w JOIN blocked b ON b.pid = ANY(w.blockers)
        )
        SELECT pid FROM blocked
    """), {"holder": holder}).all()
    observer.rollback()
    assert monotonic() < deadline
    return set(blocked)


def wait_for_contract_lock(
    case: ContractReview, holder: int, table: str, *, deadline: float | None = None,
) -> bool:
    # 识别索引也可能排队。只接受正式合同请求对应的写锁等待。
    if deadline is None:
        deadline = monotonic() + 5
    with case.client.app.state.session_factory() as observer:  # type: ignore[union-attr]
        while True:
            for pid in blocked_sessions(observer, holder, deadline):
                write = case.writes.get(pid)
                if write is not None and write[0] == table:
                    return write[1]
            Event().wait(0.05)


def queue_confirmation_behind_space(
    case: ContractReview, pool: ThreadPoolExecutor, blocker: Session, headers: dict[str, str],
):
    # 先让合同请求拿到工作空间锁。否则预索引可能先等在资料空间，
    # 使合同请求实际等在工作空间，无法验证本用例指定的第二处等待。
    ready, proceed = Event(), Event()
    engine = blocker.get_bind()

    def after_workspace(_connection, _cursor, statement, _parameters, _context, _many) -> None:
        if "FROM sys_workspace" in statement and statement.endswith("FOR NO KEY UPDATE"):
            ready.set()
            assert proceed.wait(5)

    event.listen(engine, "after_cursor_execute", after_workspace)
    try:
        pending = pool.submit(
            case.client.put, contract_link_path(case.document),
            headers=headers, json={"record_id": case.record_id},
        )
        try:
            assert ready.wait(5)
            space = blocker.get(Space, case.space, with_for_update=True)
            assert space is not None
        finally:
            proceed.set()
        wait_for_contract_lock(case, backend_pid(blocker), "kb_space")
        return pending, space
    finally:
        event.remove(engine, "after_cursor_execute", after_workspace)


def test_contract_confirmation_validates_web_session_after_waiting_for_space_lock(
    contract_review: ContractReview, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = contract_review
    client = case.client
    path, payload = contract_link_path(case.document), {"record_id": case.record_id}
    factory = client.app.state.session_factory  # type: ignore[union-attr]
    short, expire = short_upload_session(client.app, case.actor, monkeypatch)  # type: ignore[arg-type]
    with ThreadPoolExecutor(max_workers=1) as pool, factory() as blocker:
        pending, _ = queue_confirmation_behind_space(case, pool, blocker, short)
        expire()
        blocker.commit()
        response = pending.result(timeout=10)

    assert_status(response, 401)
    assert case.saved() == (None, [])
    assert_status(client.put(path, headers=case.actor, json=payload), 200)
    record_id, events = case.saved()
    assert record_id == case.record_id and len(events) == 1


@pytest.mark.parametrize("competitor", ["qa", "space_audit"])
def test_contract_confirmation_serializes_with_qa_and_space_writes(
    contract_review: ContractReview, competitor: str,
) -> None:
    case = contract_review
    factory = case.client.app.state.session_factory  # type: ignore[union-attr]
    path = contract_link_path(case.document)
    with ThreadPoolExecutor(max_workers=1) as pool, factory() as blocker:
        blocker.execute(text("SET LOCAL lock_timeout = '1500ms'"))
        if competitor == "qa":
            assert blocker.get(Workspace, case.workspace, with_for_update={"read": True}) is not None
            pending = pool.submit(
                case.client.put, path, headers=case.actor, json={"record_id": case.record_id},
            )
            no_key_update = wait_for_contract_lock(case, backend_pid(blocker), "sys_workspace")
            lock_material(blocker, case.workspace, case.space, {case.document})
            assert no_key_update is True
        else:
            pending, space = queue_confirmation_behind_space(case, pool, blocker, case.actor)
            space.name = "已核对资料空间"
            audit(blocker, case.actor_id, case.workspace, "knowledge.space.update", case.space)
            blocker.flush()
        blocker.commit()
        response = pending.result(timeout=10)

    assert_status(response, 200)
    record_id, events = case.saved()
    assert record_id == case.record_id and len(events) == 1
    if competitor == "space_audit":
        with factory() as db:
            assert db.scalar(select(Space.name).where(Space.id == case.space)) == "已核对资料空间"
            assert db.scalar(select(AuditLog.id).where(
                AuditLog.workspace_id == case.workspace,
                AuditLog.action == "knowledge.space.update",
                AuditLog.resource_id == case.space,
            )) is not None


def queue_material_read(
    case: ContractReview, pool: ThreadPoolExecutor, holder: int, deadline: float,
) -> Future[None]:
    factory = case.client.app.state.session_factory  # type: ignore[union-attr]
    reader: Queue[int] = Queue()

    def read() -> None:
        with factory() as db:
            reader.put(backend_pid(db))
            lock_material(db, case.workspace, case.space, {case.document})

    pending = pool.submit(read)
    pid = reader.get(timeout=max(0, deadline - monotonic()))
    with factory() as observer:
        while pid not in blocked_sessions(observer, holder, deadline):
            Event().wait(0.05)
    return pending


@pytest.mark.parametrize("queued_reader", [False, True])
def test_contract_confirmation_uses_mapping_published_while_waiting(
    contract_review: ContractReview, monkeypatch: pytest.MonkeyPatch, queued_reader: bool,
) -> None:
    case = contract_review
    land_sheet(
        case.client, case.admin, "replacement_contracts",
        ["contract_no", "customer_no", "contract_type", "signed_date", "contract_amount"],
        [("HT-01", "C-01", "direct", "2026-05-02", 650)],
    )
    for binding in case.mapping["bindings"]:
        if binding["object"] == "contracts":
            binding["source"]["table_name"] = "raw_replacement_contracts"
    for join in case.mapping["joins"]:
        if join["to_table"] == "raw_contracts":
            join["to_table"] = "raw_replacement_contracts"

    started: Queue[tuple[int, float]] = Queue()
    release = Event()
    open_catalog = mapping_service.mapping_warehouse

    @contextmanager
    def hold_mapping_read(db, context):
        with open_catalog(db, context) as warehouse:
            holder = db.scalar(text("SELECT pg_backend_pid()"))
            # 读者排队与确认等待共用五秒，不能各自计时超过发布闸门。
            started.put((holder, monotonic() + 5))
            assert release.wait(8)
            yield warehouse

    monkeypatch.setattr(mapping_service, "mapping_warehouse", hold_mapping_read)
    path = contract_link_path(case.document)
    with ThreadPoolExecutor(max_workers=3) as pool:
        publishing = pool.submit(activate, case.client, case.admin, case.mapping)
        try:
            holder, deadline = started.get(timeout=5)
            reader = queue_material_read(case, pool, holder, deadline) if queued_reader else None
            confirmation = pool.submit(
                case.client.put, path, headers=case.actor, json={"record_id": case.record_id},
            )
            assert wait_for_contract_lock(case, holder, "sys_workspace", deadline=deadline) is True
        finally:
            release.set()
        publishing.result(timeout=10)
        if reader is not None:
            reader.result(timeout=10)
        assert_status(confirmation.result(timeout=10), 422)

    assert case.saved() == (None, [])
    (current,) = contract_records(case.client, case.actor, "HT-01")
    assert current["id"] != case.record_id
    assert_status(case.client.put(path, headers=case.actor, json={"record_id": current["id"]}), 200)
    assert case.saved()[0] == current["id"]


def test_ac06_only_selected_fde_attachment_enters_qa_after_new_access(
    qa_library: Library, model_traffic: ModelTraffic
) -> None:
    users = library_users(qa_library)
    client = users.client
    item = get_json(client, users.admin, CHECKLISTS)["items"][0]["id"]
    note_text = "访谈纪要内部专用 QA-FDE-NOTE"
    create_note(client, users.admin, item, content=note_text)
    create_note(client, users.admin, item, content="实施过程备注 QA-FDE-MEMO")
    chosen_name, other_name = "批准转存的交接原件.pdf", "未选实施附件.pdf"
    chosen_pdf = ORIGINAL.replace(b"HN-2407", b"FDEPUBL")
    other_pdf = ORIGINAL.replace(b"HN-2407", b"FDEPRIV")
    attachments = {}
    for name, data in ((chosen_name, chosen_pdf), (other_name, other_pdf)):
        response = client.post(
            f"{ITEMS}/{item}/attachments",
            headers=users.admin,
            files={"file": (name, data, "application/pdf")},
        )
        assert_status(response, 201)
        attachments[name] = response.json()["id"]
    archive = get_json(client, users.admin, ARCHIVE)
    assert {chosen_name, other_name} <= {row["filename"] for row in archive["attachments"]}
    assert note_text in serialized(archive["notes"])
    assert_status(client.get(ARCHIVE, headers=users.parent.auth), 403, 404)
    assert list_documents(users, users.parent) == []

    question = "本空间有哪些交接材料和实施访谈记录？"
    questions = f"{SPACES}/{users.space_id}/questions"
    before = client.post(questions, headers=users.parent.auth, json={"question": question})
    prompts_before = list(model_traffic.prompts)
    # 拟定：只转存 URL 中选定的附件，目标沿用资料上传的单文件范围和文档状态字段。
    transfer = f"{ATTACHMENTS}/{attachments[chosen_name]}/transfer"
    options = {
        "space_id": users.space_id,
        "scope_type": "USER",
        "version": "正式签署版",
        "status": "ACTIVE",
        "allow_download": True,
        "user_grants": [user_access(users.parent)],
    }
    employee_attempt = client.post(transfer, headers=users.parent.auth, json=options)
    missing_scope = client.post(
        transfer,
        headers=users.admin,
        json={
            "space_id": users.space_id,
            "version": "正式签署版",
            "status": "ACTIVE",
        },
    )
    assert list_documents(users, users.parent) == []
    result = client.post(transfer, headers=users.admin, json=options)
    assert result.status_code == 201, (
        f"实施人员应能选择附件、重设阅读权后转存，HTTP {result.status_code}: {result.text}"
    )
    assert_status(employee_attempt, 403, 404)
    assert_status(missing_scope, 422)
    assert_status(before, 200, 201)
    private_markers = ("FDEPRIV", "QA-FDE-NOTE", "QA-FDE-MEMO", other_name)
    assert before.json()["citations"] == []
    assert all(secret not in before.text for secret in (*private_markers, "FDEPUBL", chosen_name))
    assert all("FDEPUBL" not in prompt for prompt in prompts_before)

    doc = result.json()["id"]
    assert "FDEPUBL" in serialized(recognized(client, users.parent.auth, doc))
    (published,) = list_documents(users, users.parent)
    assert published["id"] == doc and published["filename"] == chosen_name
    assert list_documents(users, users.child) == []
    download = client.get(document_url(doc, "download"), headers=users.parent.auth)
    assert_status(download, 200)
    assert download.content == chosen_pdf
    query = ask(client, users.parent.auth, users.space_id, question)
    assert {item["document_id"] for item in query["citations"]} == {doc}
    assert "FDEPUBL" in model_traffic.prompts[-1]
    denied = ask(client, users.child.auth, users.space_id, question)
    assert denied["citations"] == [] and "FDEPUBL" not in serialized(denied)
    assert all(
        secret not in serialized((query, denied, model_traffic.prompts))
        for secret in private_markers
    )

    archive = get_json(client, users.admin, ARCHIVE)
    assert other_name in {row["filename"] for row in archive["attachments"]}
    assert note_text in serialized(archive["notes"])
    other_url = f"{ATTACHMENTS}/{quote(str(attachments[other_name]))}/download"
    original = client.get(other_url, headers=users.admin)
    assert_status(original, 200)
    assert original.content == other_pdf
    assert_status(client.get(other_url, headers=users.parent.auth), 403, 404)
