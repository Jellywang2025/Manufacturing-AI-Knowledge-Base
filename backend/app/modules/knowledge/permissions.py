from sqlalchemy import Select, String, and_, case, cast, false, literal, or_, select
from sqlalchemy.sql.elements import ColumnElement, SQLCoreOperations

from app.core.policy import PermissionContext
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
from app.modules.system.models import Department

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


def readable_document_ids(context: PermissionContext, space_id: int) -> Select[tuple[int]]:
    """按当前身份返回可读资料 ID 查询，供检索在相关性计算和分页之前组合。"""
    query = select(Document.id).join(Space, Space.id == Document.space_id)
    if not context.allows(READ):
        return query.where(false())
    return query.where(
        Space.id == space_id,
        space_condition(context),
        document_access(context.user_id, context.dept_id, company_member=not context.is_fde_admin)
        == Access.READ,
    )


def formal_document_condition() -> ColumnElement[bool]:
    """叠加在可读条件上，索引消费方仍须判断内容是否已处理及适用。"""
    return and_(Document.version.is_not(None), Document.status == Status.ACTIVE)
