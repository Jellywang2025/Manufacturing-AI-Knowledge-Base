from sqlalchemy import Select, String, and_, case, cast, false, literal, or_, select, true
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations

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


def space_condition(context: PermissionContext) -> ColumnElement[bool]:
    if context.workspace_id is None or context.user_id is None:
        return false()
    selected = Space.workspace_id == context.workspace_id
    if context.is_fde_admin:
        return selected
    return and_(
        selected,
        select(SpaceMember.user_id)
        .where(SpaceMember.space_id == Space.id, SpaceMember.user_id == context.user_id)
        .exists(),
    )


def current_operation_condition(context: PermissionContext, permission: str) -> ColumnElement[bool]:
    """复查当前操作权限。请求建立后提交的岗位降权应在最终数据查询时生效。"""
    if context.user_id is None or context.workspace_id is None or not context.allows(permission):
        return false()
    user = select(User.id).where(User.id == context.user_id, active_user_condition())
    if context.credential_type in {"web", "fde_mcp"}:
        if context.web_auth_version is None:
            return false()
        user = user.where(User.auth_version == context.web_auth_version)
    if context.is_fde_admin:
        return user.where(User.is_fde_admin).exists()
    user = user.where(User.workspace_id == context.workspace_id, ~User.is_fde_admin)
    granted = (
        select(RolePermission.role_id)
        .join(Role, Role.id == RolePermission.role_id)
        .where(
            Role.workspace_id == context.workspace_id,
            Role.is_active,
            Role.deleted_at.is_(None),
            Role.id.in_(context.role_ids),
            RolePermission.permission_code == permission,
        )
    )
    granted = granted.join(UserRole, UserRole.role_id == Role.id).where(
        UserRole.user_id == context.user_id
    )
    return and_(user.exists(), granted.exists())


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


def readable_document_ids(context: PermissionContext, space_id: int) -> Select[tuple[int]]:
    """按当前身份返回可读资料 ID 查询，供检索在相关性计算和分页之前组合。"""
    return readable_documents(context).with_only_columns(Document.id).where(Space.id == space_id)


def readable_history_document_ids(context: PermissionContext, space_id: int) -> Select[tuple[int]]:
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
