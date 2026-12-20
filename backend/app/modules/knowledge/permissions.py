from functools import cache

from sqlalchemy import (
    Select,
    String,
    and_,
    bindparam,
    case,
    cast,
    false,
    literal,
    or_,
    select,
    true,
)
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations

from app.core.policy import (
    PermissionContext,
    current_operation_condition,
    has_operation,
    operation_condition,
    web_session_not_revoked,
)
from app.modules.knowledge.models import (
    Access,
    DepartmentGrant,
    Document,
    Scope,
    Space,
    SpaceMember,
    Status,
    UserGrant,
)
from app.modules.system.models import Department, User

READ = "knowledge:read"
UPLOAD = "knowledge:upload"
DOWNLOAD = "knowledge:download"
MANAGE = "knowledge:manage"
PERMISSIONS = {
    READ: "查看企业资料",
    UPLOAD: "上传企业资料",
    DOWNLOAD: "下载企业资料原件",
    MANAGE: "管理资料空间与授权",
}


def _space_membership_condition(
    workspace_id: int | SQLCoreOperations[int | None],
    user_id: int | SQLCoreOperations[int],
    is_fde_admin: bool,
) -> ColumnElement[bool]:
    selected = Space.workspace_id == workspace_id
    if is_fde_admin:
        return selected
    return and_(
        selected,
        select(SpaceMember.user_id)
        .where(SpaceMember.space_id == Space.id, SpaceMember.user_id == user_id)
        .exists(),
    )


def space_condition(context: PermissionContext) -> ColumnElement[bool]:
    if context.workspace_id is None or context.user_id is None:
        return false()
    return _space_membership_condition(context.workspace_id, context.user_id, context.is_fde_admin)


@cache
def _space_statements(
    is_fde_admin: bool, check_operation: bool, versioned: bool,
) -> tuple[Select[tuple[Space]], Select[tuple[Space]]]:
    """复用有限的 SQL 结构。授权数据由每次执行传入，并由数据库实时核验。"""
    workspace = bindparam("space_workspace_id")
    user = bindparam("space_actor_id")
    query = (
        select(Space)
        .where(_space_membership_condition(workspace, user, is_fde_admin), Space.id == bindparam("space_id"))
        .execution_options(populate_existing=True)
    )
    if check_operation:
        query = query.where(operation_condition(
            workspace,
            user,
            is_fde_admin=is_fde_admin,
            version=bindparam("space_auth_version") if versioned else None,
            role_ids=bindparam("space_role_ids", expanding=True),
            permission=bindparam("space_permission"),
        ))
    return query, query.with_for_update()


_UNAVAILABLE_SPACE = select(Space).where(false()).execution_options(populate_existing=True)
_UNAVAILABLE_SPACE_STATEMENTS = _UNAVAILABLE_SPACE, _UNAVAILABLE_SPACE.with_for_update()


def _space_lookup(
    context: PermissionContext, space_id: int, operation: str | None,
) -> tuple[tuple[Select[tuple[Space]], Select[tuple[Space]]], dict[str, object]]:
    if (
        context.user_id is None or context.workspace_id is None
        or (operation is not None and not has_operation(context, operation))
    ):
        return _UNAVAILABLE_SPACE_STATEMENTS, {}
    params: dict[str, object] = {"space_id": space_id, "space_workspace_id": context.workspace_id}
    if not context.is_fde_admin or operation is not None:
        params["space_actor_id"] = context.user_id
    versioned = operation is not None and context.credential_type != "mcp"
    if versioned:
        params["space_auth_version"] = context.web_auth_version
    if operation is not None and not context.is_fde_admin:
        params.update(space_permission=operation, space_role_ids=context.role_ids)
    return _space_statements(context.is_fde_admin, operation is not None, versioned), params


def document_access(
    user_id: int | None | SQLCoreOperations[int],
    dept_id: int | None | SQLCoreOperations[int | None],
    *,
    company_member: bool = True,
) -> ColumnElement[str]:
    personal = (
        select(UserGrant.access)
        .where(UserGrant.document_id == Document.id, UserGrant.user_id == user_id)
        .correlate_except(UserGrant)
        .scalar_subquery()
    )
    # 部门路径按完整节点匹配，避免将部门 2 误认为部门 12 的上级。
    inherited = (
        select(Department.id)
        .where(
            Department.id == dept_id,
            Department.workspace_id == Space.workspace_id,
            (literal(",") + Department.ancestors + literal(",")).like(
                literal("%,") + cast(DepartmentGrant.dept_id, String) + literal(",%")
            ),
        )
        .correlate_except(Department)
        .exists()
    )
    department = (
        select(DepartmentGrant.dept_id)
        .where(
            DepartmentGrant.document_id == Document.id,
            or_(
                DepartmentGrant.dept_id == dept_id,
                and_(DepartmentGrant.include_children, inherited),
            ),
        )
        .correlate_except(DepartmentGrant)
        .exists()
    )
    return case(
        (Document.scope_type == Scope.UNSET, Access.DENY.value),
        (personal.is_not(None), personal),
        # FDE 管理账号并非企业成员。显式指定个人才可阅读企业原件。
        (and_(Document.scope_type == Scope.COMPANY, literal(company_member)), Access.READ.value),
        (
            and_(Document.scope_type.in_((Scope.DEPT, Scope.COMBINED)), department),
            Access.READ.value,
        ),
        else_=Access.DENY.value,
    )


def current_department(context: PermissionContext) -> ColumnElement[int | None]:
    return _department_for(context.workspace_id, context.user_id)


def _department_for(
    workspace_id: int | None | SQLCoreOperations[int | None],
    user_id: int | None | SQLCoreOperations[int],
) -> ColumnElement[int | None]:
    return (
        select(User.dept_id)
        .where(User.id == user_id, User.workspace_id == workspace_id)
        .scalar_subquery()
    )


def _readable_documents(
    workspace_id: int | SQLCoreOperations[int | None],
    user_id: int | SQLCoreOperations[int],
    is_fde_admin: bool,
    operation: ColumnElement[bool],
) -> Select[tuple[Document]]:
    company_member = (
        select(User.id)
        .where(
            User.id == user_id,
            User.workspace_id == workspace_id,
            ~User.must_change_password,
        )
        .exists()
    )
    return (
        select(Document)
        .join(Space, Space.id == Document.space_id)
        .where(
            _space_membership_condition(workspace_id, user_id, is_fde_admin),
            Document.deleted_at.is_(None),
            true() if is_fde_admin else company_member,
            operation,
            document_access(
                user_id, _department_for(workspace_id, user_id), company_member=not is_fde_admin,
            ) == Access.READ,
        )
    )


def readable_documents(context: PermissionContext) -> Select[tuple[Document]]:
    if context.workspace_id is None or context.user_id is None:
        return select(Document).join(Space, Space.id == Document.space_id).where(false())
    return _readable_documents(
        context.workspace_id, context.user_id, context.is_fde_admin,
        current_operation_condition(context, READ),
    )


def readable_document_ids(context: PermissionContext, space_id: int | InstrumentedAttribute[int],
) -> Select[tuple[int]]:
    """按当前身份返回可读资料 ID 查询，供检索在相关性计算和分页之前组合。"""
    return readable_documents(context).with_only_columns(Document.id).where(Space.id == space_id)


def readable_history_document_ids(context: PermissionContext, space_id: int | InstrumentedAttribute[int],
) -> Select[tuple[int]]:
    """按当前授权回读正式历史，并保留从生效状态换出的旧原件。"""
    return readable_document_ids(context, space_id).where(
        Document.version.is_not(None),
        or_(
            Document.status == Status.ACTIVE,
            and_(
                Document.status == Status.DEPRECATED,
                Document.superseded_by_id.is_not(None),
                Document.superseded_from_status == Status.ACTIVE,
            ),
        ),
    )


def formal_document_condition() -> ColumnElement[bool]:
    """叠加在可读条件上，索引消费方仍须判断内容是否已处理及适用。"""
    return and_(
        Document.version.is_not(None), Document.status == Status.ACTIVE,
        Document.deleted_at.is_(None), Document.superseded_by_id.is_(None),
    )


@cache
def _formal_reader_query(
    is_fde_admin: bool, versioned: bool, checks_session: bool,
) -> Select[tuple[int]]:
    workspace = bindparam("qa_workspace")
    user = bindparam("qa_actor")
    return (
        _readable_documents(
            workspace, user, is_fde_admin,
            operation_condition(
                workspace, user, is_fde_admin=is_fde_admin,
                version=bindparam("qa_auth_version") if versioned else None,
                role_ids=bindparam("qa_roles", expanding=True),
                permission=READ,
            ),
        )
        .with_only_columns(Document.id)
        .where(
            Space.id == bindparam("qa_space"),
            formal_document_condition(),
            web_session_not_revoked(bindparam("qa_session")) if checks_session else true(),
        )
    )


_NO_FORMAL_READERS = select(Document.id).where(false())


def formal_reader_query(
    context: PermissionContext, space_id: int,
) -> tuple[Select[tuple[int]], dict[str, object]]:
    """复用授权语句结构。调用方每次绑定当前参数，由数据库实时核验。"""
    if context.workspace_id is None or context.user_id is None or not has_operation(context, READ):
        return _NO_FORMAL_READERS, {}
    versioned = context.credential_type != "mcp" and context.web_auth_version is not None
    checks_session = context.credential_type == "web" and context.web_session_id is not None
    return _formal_reader_query(context.is_fde_admin, versioned, checks_session), {
        "qa_workspace": context.workspace_id,
        "qa_actor": context.user_id,
        "qa_space": space_id,
        "qa_auth_version": context.web_auth_version,
        "qa_roles": context.role_ids,
        "qa_session": context.web_session_id,
    }
