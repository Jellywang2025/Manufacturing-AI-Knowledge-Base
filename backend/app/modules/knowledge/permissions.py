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
from sqlalchemy.sql.elements import BindParameter, ColumnElement, SQLCoreOperations

from app.core.policy import PermissionContext, active_user_condition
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
from app.modules.system.models import Department, Role, RolePermission, User, UserRole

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


_ACTIVE_OPERATION_USER = active_user_condition()


def _has_operation(context: PermissionContext, permission: str) -> bool:
    return context.allows(permission) and (
        context.credential_type == "mcp" or context.web_auth_version is not None
    )


def _operation_condition(
    workspace_id: int | SQLCoreOperations[int | None],
    user_id: int | SQLCoreOperations[int],
    *,
    is_fde_admin: bool,
    version: int | SQLCoreOperations[int] | None,
    role_ids: tuple[int, ...] | BindParameter[tuple[int, ...]],
    permission: str | SQLCoreOperations[str],
) -> ColumnElement[bool]:
    user = select(User.id).where(User.id == user_id, _ACTIVE_OPERATION_USER)
    if version is not None:
        user = user.where(User.auth_version == version)
    if is_fde_admin:
        return user.where(User.is_fde_admin).exists()
    user = user.where(User.workspace_id == workspace_id, ~User.is_fde_admin)
    granted = (
        select(RolePermission.role_id)
        .join(Role, Role.id == RolePermission.role_id)
        .join(UserRole, UserRole.role_id == Role.id)
        .where(
            Role.workspace_id == workspace_id,
            Role.is_active,
            Role.deleted_at.is_(None),
            Role.id.in_(role_ids),
            RolePermission.permission_code == permission,
            UserRole.user_id == user_id,
        )
    )
    return and_(user.exists(), granted.exists())


def current_operation_condition(context: PermissionContext, permission: str) -> ColumnElement[bool]:
    """复查当前操作权限。请求建立后提交的岗位降权应在最终数据查询时生效。"""
    if context.user_id is None or context.workspace_id is None or not _has_operation(context, permission):
        return false()
    return _operation_condition(
        context.workspace_id,
        context.user_id,
        is_fde_admin=context.is_fde_admin,
        version=context.web_auth_version if context.credential_type != "mcp" else None,
        role_ids=context.role_ids,
        permission=permission,
    )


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
        query = query.where(_operation_condition(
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
        or (operation is not None and not _has_operation(context, operation))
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
    return (
        select(User.dept_id)
        .where(User.id == context.user_id, User.workspace_id == context.workspace_id)
        .scalar_subquery()
    )


def readable_documents(context: PermissionContext) -> Select[tuple[Document]]:
    company_member = (
        select(User.id)
        .where(
            User.id == context.user_id,
            User.workspace_id == context.workspace_id,
            ~User.must_change_password,
        )
        .exists()
    )
    return (
        select(Document)
        .join(Space, Space.id == Document.space_id)
        .where(
            space_condition(context),
            Document.deleted_at.is_(None),
            true() if context.is_fde_admin else company_member,
            current_operation_condition(context, READ),
            document_access(
                context.user_id, current_department(context), company_member=not context.is_fde_admin,
            ) == Access.READ,
        )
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
