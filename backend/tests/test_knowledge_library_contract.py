"""工单 #13：通过真实应用验证企业资料库的权限契约。"""

import base64
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Integer, Select, column, select, values
from test_analytics_overview_contract import case_account_logins
from test_system_contract import (
    API,
    CHANGED_PASSWORD,
    EMPLOYEE_PASSWORD,
    JsonObject,
    ObjectId,
    OpenClient,
    admin_token,
    assert_status,
    create_department,
    create_employee,
    create_role,
    create_workspace,
    employee_payload,
    headers,
    login,
    role_payload,
    serialized,
)

from app.core.config import Settings
from app.core.policy import PermissionContext
from app.modules.system.models import DataScope
from tests.raw_warehouse_support import isolated_raw_database
from tests.sqlite_case_template import SqliteCaseRestore, SqliteCaseTemplates, prepared_sqlite_case

SPACES = f"{API}/knowledge/spaces"
DOCUMENTS = f"{API}/knowledge/documents"
LIBRARY_PERMISSIONS = ["knowledge:read", "knowledge:upload", "knowledge:download"]
LIBRARY_ACCOUNTS = ("parent", "child", "secretary", "colleague", "outside_space", "no_operation")
FILENAME = "设备验收交接.pdf"
VERSION = "设备交付-第3版"


def original_pdf() -> bytes:
    stream = b"BT /F1 14 Tf 30 160 Td (Confidential handover HN-2407) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    xref_offset = len(pdf)
    pdf.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref_offset)
    return bytes(pdf)


ORIGINAL = original_pdf()


@dataclass(frozen=True)
class Member:
    id: ObjectId
    username: str
    _auth: dict[str, str] | None = field(repr=False)

    @property
    def auth(self) -> dict[str, str]:
        assert self._auth is not None, f"用例准备阶段未登录 {self.username}"
        return self._auth


@contextmanager
def library_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # 可用独占的临时 PostgreSQL 测试库复跑，连接串由运行环境注入。
    postgres_url = os.environ.get("MAKB_ACL_TEST_POSTGRES_URL")
    database = isolated_raw_database(postgres_url) if postgres_url else nullcontext()
    with database as database_url:
        if database_url is not None:
            monkeypatch.setenv("DATABASE_URL", database_url)
        yield


def provision_library(client: TestClient, isolated_env: dict[str, str]) -> tuple[str, ObjectId]:
    token = admin_token(client, isolated_env)
    workspace = create_workspace(client, token, "acl-factory", "资料权限验收厂")
    return token, workspace["id"]


@pytest.fixture
def library(
    open_client: OpenClient, isolated_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, str, ObjectId]]:
    with library_database(monkeypatch), open_client() as client:
        token, workspace = provision_library(client, isolated_env)
        yield client, token, workspace


def member(
    client: TestClient,
    workspace_id: ObjectId,
    admin: dict[str, str],
    name: str,
    department_id: ObjectId,
    role_id: ObjectId,
    *,
    sign_in: bool = True,
) -> Member:
    employee = create_employee(client, admin, employee_payload(name, department_id, role_id))
    auth = (
        headers(login(client, name, EMPLOYEE_PASSWORD)["access_token"], workspace_id)
        if sign_in else None
    )
    return Member(employee["id"], name, auth)


def create_space(
    client: TestClient, admin: dict[str, str], name: str, members: list[Member]
) -> ObjectId:
    response = client.post(
        SPACES, headers=admin, json={"name": name, "member_ids": [item.id for item in members]}
    )
    assert_status(response, 201)
    return response.json()["id"]


@dataclass
class LibraryUsers:
    client: TestClient
    admin: dict[str, str]
    admin_id: ObjectId
    workspace_id: ObjectId
    space_id: ObjectId
    department_id: ObjectId
    parent: Member
    child: Member
    secretary: Member
    colleague: Member
    outside_space: Member
    no_operation: Member


type Library = tuple[TestClient, str, ObjectId]


def library_users(library: Library, logins: frozenset[str] | None = None) -> LibraryUsers:
    client, token, workspace_id = library
    admin = headers(token, workspace_id)
    admin_id = library_admin_id(client, admin)
    department = create_department(client, admin, "生产部")
    child = create_department(client, admin, "装配班", department["id"])
    other = create_department(client, admin, "办公室")
    reader_role = create_role(
        client, admin, role_payload("SELF_ONLY", permissions=LIBRARY_PERMISSIONS)
    )
    no_operation_role = create_role(client, admin, role_payload("ALL"))
    def prepare(account: str, department_id: ObjectId, role_id: ObjectId) -> Member:
        name = "acl_outside" if account == "outside_space" else f"acl_{account}"
        return member(
            client, workspace_id, admin, name, department_id, role_id,
            sign_in=logins is None or account in logins,
        )

    parent = prepare("parent", department["id"], reader_role["id"])
    team = prepare("child", child["id"], reader_role["id"])
    secretary = prepare("secretary", other["id"], reader_role["id"])
    colleague = prepare("colleague", other["id"], reader_role["id"])
    outside = prepare("outside_space", department["id"], reader_role["id"])
    no_operation = prepare("no_operation", department["id"], no_operation_role["id"])
    space = create_space(
        client, admin, "生产设备交付", [parent, team, secretary, colleague, no_operation]
    )
    return LibraryUsers(
        client,
        admin,
        admin_id,
        workspace_id,
        space,
        department["id"],
        parent,
        team,
        secretary,
        colleague,
        outside,
        no_operation,
    )


def library_admin_id(client: TestClient, admin: dict[str, str]) -> ObjectId:
    assert_status(client.get(SPACES, headers=admin), 200)
    profile = client.get(f"{API}/auth/me", headers=admin)
    assert_status(profile, 200)
    return profile.json()["user_id"]


@dataclass(frozen=True)
class LibrarySeed:
    workspace: ObjectId
    space: ObjectId
    department: ObjectId
    identities: tuple[tuple[ObjectId, str], ...]

    @classmethod
    def capture(cls, users: LibraryUsers) -> "LibrarySeed":
        members = (
            users.parent, users.child, users.secretary, users.colleague,
            users.outside_space, users.no_operation,
        )
        return cls(
            users.workspace_id, users.space_id, users.department_id,
            tuple((member.id, member.username) for member in members),
        )

    def open(
        self, client: TestClient, environment: dict[str, str], logins: frozenset[str],
    ) -> LibraryUsers:
        token = login(client, environment["BOOTSTRAP_FDE_ADMIN_USERNAME"], CHANGED_PASSWORD)
        admin = headers(token["access_token"], self.workspace)
        admin_id = library_admin_id(client, admin)

        parent, child, secretary, colleague, outside, no_operation = (
            Member(
                identity, name,
                headers(login(client, name, EMPLOYEE_PASSWORD)["access_token"], self.workspace)
                if account in logins else None,
            )
            for account, (identity, name) in zip(LIBRARY_ACCOUNTS, self.identities, strict=True)
        )
        return LibraryUsers(
            client, admin, admin_id, self.workspace, self.space, self.department,
            parent, child, secretary, colleague, outside, no_operation,
        )


@pytest.fixture(name="users")
def library_permission_case(
    request: pytest.FixtureRequest, open_client: OpenClient, isolated_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sqlite_case_restore: SqliteCaseRestore,
    sqlite_case_templates: SqliteCaseTemplates,
) -> Iterator[LibraryUsers]:
    def provision(client: TestClient) -> LibraryUsers:
        token, workspace = provision_library(client, isolated_env)
        return library_users((client, token, workspace), logins)

    with library_database(monkeypatch):
        database_url = f"sqlite+pysqlite:///{(tmp_path / 'test.db').as_posix()}"
        standard = (
            request.node.get_closest_marker("slow") is None
            and os.environ.get("DATABASE_URL") == isolated_env["DATABASE_URL"] == database_url
            and isolated_env["STORAGE_BACKEND"] == "local"
            and Path(isolated_env["STORAGE_LOCAL_ROOT"]) == tmp_path / "storage"
            and Path(isolated_env["DUCKDB_DATA_DIR"]) == tmp_path / "duckdb"
            and not Path(".env").exists()
            and all(
                key.casefold() not in Settings.model_fields
                or value == isolated_env.get(key.upper())
                for key, value in os.environ.items()
            )
        )
        logins = (
            case_account_logins(request, LIBRARY_ACCOUNTS) if standard else frozenset(LIBRARY_ACCOUNTS)
        )
        if not standard:
            with open_client() as client:
                yield provision(client)
            return
        with prepared_sqlite_case(
            request, isolated_env, open_client, sqlite_case_restore, sqlite_case_templates,
            "library_permissions", provision, LibrarySeed.capture,
            lambda client, seed: seed.open(client, isolated_env, logins),
        ) as prepared:
            yield prepared


def user_access(member: Member, access: str = "READ") -> JsonObject:
    return {"user_id": member.id, "access": access}


def dept_access(users: LibraryUsers, *, include_children: bool) -> JsonObject:
    return {"dept_id": users.department_id, "include_children": include_children}


def upload(
    users: LibraryUsers,
    scope_type: str,
    *,
    user_grants: list[JsonObject] | None = None,
    department_grants: list[JsonObject] | None = None,
    actor: Member | None = None,
    filename: str = FILENAME,
    version: str | None = VERSION,
    status: str = "ACTIVE",
    allow_download: bool = True,
    space_id: ObjectId | None = None,
) -> ObjectId:
    settings = {
        "scope_type": scope_type,
        "user_grants": user_grants or [],
        "department_grants": department_grants or [],
        "version": version,
        "status": status,
        "allow_download": allow_download,
    }
    response = users.client.post(
        f"{SPACES}/{space_id if space_id is not None else users.space_id}/documents",
        headers=actor.auth if actor else users.admin,
        data={"metadata": json.dumps(settings, ensure_ascii=False)},
        files={"file": (filename, ORIGINAL, "application/pdf")},
    )
    assert_status(response, 201)
    return response.json()["id"]


def list_documents(users: LibraryUsers, member: Member) -> list[JsonObject]:
    response = users.client.get(f"{SPACES}/{users.space_id}/documents", headers=member.auth)
    assert_status(response, 200)
    return response.json()


def document_url(document_id: ObjectId, action: str = "") -> str:
    path = f"{DOCUMENTS}/{document_id}"
    return f"{path}/{action}" if action else path


def assert_unavailable(users: LibraryUsers, member: Member, document_id: ObjectId) -> None:
    for action in ("", "preview", "download", "permission-logs"):
        response = users.client.get(
            document_url(document_id, action), headers=member.auth, follow_redirects=False
        )
        absent = users.client.get(
            document_url(2_147_483_647, action), headers=member.auth, follow_redirects=False
        )
        assert_status(response, 403, 404)
        assert response.status_code == absent.status_code
        assert response.content == absent.content
        assert "location" not in response.headers


def assert_readable(users: LibraryUsers, member: Member, document_id: ObjectId) -> None:
    assert document_id in {row["id"] for row in list_documents(users, member)}
    detail = users.client.get(document_url(document_id), headers=member.auth)
    assert_status(detail, 200)
    assert detail.json()["filename"] == FILENAME
    preview = users.client.get(document_url(document_id, "preview"), headers=member.auth)
    assert_status(preview, 200)
    assert preview.content


def assert_filename_only(users: LibraryUsers, member: Member, document_id: ObjectId) -> None:
    listing = list_documents(users, member)
    row = next(row for row in listing if row["id"] == document_id)
    assert row["filename"] == FILENAME
    detail = users.client.get(
        document_url(document_id), headers=member.auth, follow_redirects=False
    )
    assert_status(detail, 200, 403, 404)
    for response_body in (row, detail.json() if detail.is_success else {}):
        assert not {key for key, value in response_body.items() if value is not None} - {
            "id",
            "filename",
            "can_read",
            "can_download",
        }, "仅能看到文件名时不得返回其他文档元数据"
        assert not response_body.get("can_read")
        assert not response_body.get("can_download")
    for action in ("preview", "download", "permission-logs"):
        response = users.client.get(
            document_url(document_id, action), headers=member.auth, follow_redirects=False
        )
        assert_status(response, 403, 404)
        assert "location" not in response.headers
        assert "HN-2407" not in response.text


@pytest.mark.parametrize(
    "scope_type,include_children,allowed",
    [
        ("COMPANY", False, ("parent", "child", "secretary", "colleague")),
        ("DEPT", False, ("parent",)),
        ("DEPT", True, ("parent", "child")),
        ("USER", False, ("secretary",)),
        ("COMBINED", True, ("parent", "secretary")),
    ],
    ids=["公司", "仅本部门", "部门含下级", "指定个人", "组合且个人排除优先"],
)
def test_ac03_file_scope_and_space_gate(
    users: LibraryUsers, scope_type: str, include_children: bool, allowed: tuple[str, ...]
) -> None:
    selected = [user_access(users.secretary)] if scope_type in {"USER", "COMBINED"} else []
    if scope_type == "COMBINED":
        selected.append(user_access(users.child, "DENY"))
    document_id = upload(
        users,
        scope_type,
        user_grants=selected,
        department_grants=[dept_access(users, include_children=include_children)]
        if scope_type in {"DEPT", "COMBINED"}
        else [],
    )
    space = users.client.get(SPACES, headers=users.outside_space.auth)
    assert_status(space, 200)
    assert users.space_id not in {row["id"] for row in space.json()}
    outside_list = users.client.get(
        f"{SPACES}/{users.space_id}/documents", headers=users.outside_space.auth
    )
    assert_status(outside_list, 403, 404)
    denied_operations = users.client.get(SPACES, headers=users.no_operation.auth)
    assert_status(denied_operations, 403)
    for account in ("parent", "child", "secretary", "colleague"):
        employee = getattr(users, account)
        if account in allowed:
            assert_readable(users, employee, document_id)
        else:
            assert FILENAME not in serialized(list_documents(users, employee))
            assert_unavailable(users, employee, document_id)
    for employee in (users.outside_space, users.no_operation):
        assert_unavailable(users, employee, document_id)


@pytest.mark.case_account_logins("parent", "child", "secretary", "colleague")
def test_ac03_upload_can_explicitly_grant_self_or_leave_only_filename(users: LibraryUsers) -> None:
    ordinary = upload(users, "USER", actor=users.parent, user_grants=[user_access(users.parent)])
    assert_readable(users, users.parent, ordinary)
    delegated = upload(
        users,
        "COMBINED",
        actor=users.secretary,
        department_grants=[dept_access(users, include_children=True)],
        user_grants=[
            user_access(users.secretary, "DISCOVER"),
            user_access(users.child, "DISCOVER"),
        ],
    )
    assert_filename_only(users, users.secretary, delegated)
    assert_filename_only(users, users.child, delegated)
    assert_readable(users, users.parent, delegated)
    assert FILENAME not in serialized(list_documents(users, users.colleague))


@pytest.mark.case_account_logins("parent")
def test_ac03_company_grant_is_confined_to_its_enterprise_workspace(users: LibraryUsers) -> None:
    document_id = upload(users, "COMPANY")
    assert_readable(users, users.parent, document_id)

    client = users.client
    token = users.admin["Authorization"].removeprefix("Bearer ")
    other_workspace = create_workspace(client, token, "acl-partner", "协作工厂")
    other_id = other_workspace["id"]
    other_admin = headers(token, other_id)
    department = create_department(client, other_admin, "生产部")
    role = create_role(client, other_admin, role_payload("ALL", permissions=LIBRARY_PERMISSIONS))
    partner = member(client, other_id, other_admin, "acl_partner", department["id"], role["id"])
    other_space = create_space(client, other_admin, "生产设备交付", [partner])
    spaces = client.get(SPACES, headers=partner.auth)
    assert_status(spaces, 200)
    assert {space["id"] for space in spaces.json()} == {other_space}
    assert_unavailable(users, partner, document_id)


@pytest.mark.case_account_logins("parent", "child")
def test_ac03_protected_preview_is_personalized_without_delivering_original(
    users: LibraryUsers,
) -> None:
    document_id = upload(users, "COMPANY", allow_download=False)
    # 预览是受控内容响应。实际水印视觉位置在固定提交的界面复检当中检查。
    rendered = []
    for employee in (users.parent, users.child):
        response = users.client.get(
            document_url(document_id, "preview"), headers=employee.auth, follow_redirects=False
        )
        assert_status(response, 200)
        assert response.content
        assert ORIGINAL not in response.content
        assert base64.b64encode(ORIGINAL) not in response.content
        assert "location" not in response.headers
        assert "attachment" not in response.headers.get("content-disposition", "").lower()
        assert "no-store" in response.headers.get("cache-control", "").lower()
        rendered.append(response.content)
        download = users.client.get(
            document_url(document_id, "download"), headers=employee.auth, follow_redirects=False
        )
        assert_status(download, 403, 404)
        assert "location" not in download.headers
    assert rendered[0] != rendered[1], "在线预览必须按当前读者生成水印"

    downloadable = upload(users, "COMPANY")
    original = users.client.get(
        document_url(downloadable, "download"), headers=users.parent.auth, follow_redirects=False
    )
    assert_status(original, 200)
    assert original.content == ORIGINAL


@pytest.mark.case_account_logins("parent")
@pytest.mark.parametrize(
    "version,status",
    [(None, "ACTIVE"), (VERSION, "UNKNOWN")],
    ids=["版本不明", "有效状态不明"],
)
def test_ac04_unknown_document_remains_readable_with_exclusion_notice(
    users: LibraryUsers, version: str | None, status: str
) -> None:
    document_id = upload(users, "COMPANY", version=version, status=status)
    assert_readable(users, users.parent, document_id)
    detail = users.client.get(document_url(document_id), headers=users.parent.auth).json()
    assert detail["excluded_from_formal_qa"] is True


@pytest.mark.case_account_logins("parent", "child", "secretary", "colleague")
def test_ac04_unset_scope_grants_no_discovery_or_read_even_to_uploader(users: LibraryUsers) -> None:
    document_id = upload(users, "UNSET", actor=users.parent)
    for employee in (users.parent, users.child, users.secretary, users.colleague):
        assert FILENAME not in serialized(list_documents(users, employee))
        assert_unavailable(users, employee, document_id)


@pytest.mark.case_account_logins("parent", "child")
def test_ac09_permission_change_is_audited_and_old_links_follow_current_rights(
    users: LibraryUsers,
) -> None:
    document_id = upload(
        users, "USER", user_grants=[user_access(users.parent), user_access(users.child)]
    )
    preview_url = document_url(document_id, "preview")
    log_url = document_url(document_id, "permission-logs")
    assert_readable(users, users.parent, document_id)
    assert_status(
        users.client.get(document_url(document_id, "download"), headers=users.parent.auth), 200
    )
    before = users.client.get(log_url, headers=users.admin)
    assert_status(before, 200)
    existing = {entry["id"] for entry in before.json()}
    changed_after = datetime.now().astimezone()
    change = users.client.put(
        document_url(document_id, "acl"),
        headers=users.admin,
        json={
            "scope_type": "USER",
            "user_grants": [user_access(users.parent, "DISCOVER"), user_access(users.child)],
            "department_grants": [],
        },
    )
    assert_status(change, 200, 204)
    assert_filename_only(users, users.parent, document_id)
    assert_status(users.client.get(preview_url, headers=users.parent.auth), 403, 404)
    assert_readable(users, users.child, document_id)
    audit = users.client.get(log_url, headers=users.admin)
    assert_status(audit, 200)
    changes = [entry for entry in audit.json() if entry["id"] not in existing]
    assert len(changes) == 1
    entry = changes[0]
    assert entry["actor_id"] == users.admin_id
    assert entry["subject_user_id"] == users.parent.id
    assert (entry["old_access"], entry["new_access"]) == ("READ", "DISCOVER")
    change_time = datetime.fromisoformat(entry["created_at"])
    assert changed_after.replace(microsecond=0) <= change_time <= datetime.now().astimezone()
    assert_status(users.client.get(log_url, headers=users.parent.auth), 403, 404)

    removal = users.client.put(
        document_url(document_id, "acl"),
        headers=users.admin,
        json={
            "scope_type": "USER",
            "user_grants": [user_access(users.child)],
            "department_grants": [],
        },
    )
    assert_status(removal, 200, 204)
    assert FILENAME not in serialized(list_documents(users, users.parent))
    assert_unavailable(users, users.parent, document_id)


def read_filter() -> Callable[[PermissionContext, ObjectId], Select[tuple[int]]]:
    """检索模块消费的公共入口，返回可在同一条数据库语句中组合的 ID 查询。"""
    module_name = "app.modules.knowledge.permissions"
    try:
        module = import_module(module_name)
    except ModuleNotFoundError as error:
        if error.name not in {"app.modules.knowledge", module_name}:
            raise
        pytest.fail("AC-03 缺少供检索组合的数据库权限查询", pytrace=False)
    predicate = getattr(module, "readable_document_ids", None)
    assert callable(predicate), "AC-03 缺少公开的 readable_document_ids 查询"
    return cast(Callable[[PermissionContext, ObjectId], Select[tuple[int]]], predicate)


def test_ac03_database_read_condition_filters_before_rank_limit(library: Library) -> None:
    # 先确认复用入口，缺失时在红灯基线给出明确诊断。
    readable_document_ids = read_filter()
    users = library_users(library)
    client = users.client
    assert isinstance(client.app, FastAPI)
    allowed = upload(users, "USER", user_grants=[user_access(users.parent)])
    discover_only = upload(users, "USER", user_grants=[user_access(users.parent, "DISCOVER")])
    excluded = upload(
        users,
        "COMBINED",
        department_grants=[dept_access(users, include_children=True)],
        user_grants=[user_access(users.parent, "DENY")],
    )
    private_space = create_space(client, users.admin, "办公室资料", [users.secretary])
    gated = upload(users, "COMPANY", space_id=private_space)
    shared_space = create_space(client, users.admin, "全厂培训", [users.parent])
    other_space = upload(users, "COMPANY", space_id=shared_space)
    public_profile = client.get(f"{API}/auth/me", headers=users.parent.auth)
    assert_status(public_profile, 200)
    profile = public_profile.json()
    context = PermissionContext(
        workspace_id=profile["workspace_id"],
        user_id=profile["user_id"],
        is_fde_admin=profile["is_fde_admin"],
        role_ids=tuple(profile["role_ids"]),
        dept_id=profile["dept_id"],
        dept_descendants=frozenset(profile["dept_descendants"]),
        data_scope=DataScope(profile["data_scope"]),
        permissions=frozenset(profile["permissions"]),
        allowed_dept_ids=frozenset(),
        include_self=True,
        credential_type="web",
        web_auth_version=client.app.state.session_tokens.verify(
            users.parent.auth["Authorization"].removeprefix("Bearer ")
        )[1],
    )
    contenders = (
        values(column("document_id", Integer), column("score", Integer))
        .data(
            [
                (discover_only, 100),
                (excluded, 99),
                (gated, 98),
                (other_space, 97),
                (allowed, 10),
            ]
        )
        .cte("contenders")
    )
    with client.app.state.session_factory() as db:
        for scope, expected in ((users.space_id, [allowed]), (private_space, [])):
            readable = readable_document_ids(context, scope)
            result = db.scalars(
                select(contenders.c.document_id)
                .where(contenders.c.document_id.in_(readable))
                .order_by(contenders.c.score.desc())
                .limit(1)
            ).all()
            assert list(result) == expected
