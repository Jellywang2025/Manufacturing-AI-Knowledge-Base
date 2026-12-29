from collections.abc import Collection, Sequence

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.core.policy import active_department_condition, active_user_condition
from app.modules.system.models import DataScope, Department, Role, RolePermission, User, UserRole
from ontology_core.ports import DepartmentRef, OwnerRef


def workspace_members(workspace_id: int, *permissions: str) -> Select[tuple[User]]:
    roles = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.workspace_id == workspace_id, Role.is_active, Role.deleted_at.is_(None))
    )
    with_permissions = roles.join(RolePermission, RolePermission.role_id == Role.id)
    return select(User).where(
        User.workspace_id == workspace_id,
        User.is_fde_admin.is_(False),
        active_user_condition(),
        User.id.in_(roles.where(Role.data_scope == DataScope.ALL)),
        *(
            User.id.in_(with_permissions.where(RolePermission.permission_code == permission))
            for permission in permissions
        ),
    )


def eligible_departments(workspace_id: int) -> Select[tuple[Department]]:
    return select(Department).where(
        Department.workspace_id == workspace_id,
        active_department_condition(workspace_id, Department.id),
    )



class DirectoryAdapter:
    def __init__(self, db: Session, read_permission: str, confirm_permission: str):
        self._db = db
        self._read_permission = read_permission
        self._confirm_permission = confirm_permission

    def eligible_owners(self, workspace_id: int, user_id: int | None) -> Sequence[OwnerRef]:
        query = workspace_members(workspace_id, self._read_permission, self._confirm_permission)
        if user_id is not None:
            query = query.where(User.id == user_id)
        users = self._db.scalars(query.order_by(User.username, User.id))
        return [OwnerRef(user.id, user.username) for user in users]

    def eligible_departments(
        self, workspace_id: int, department_ids: Collection[int] | None,
    ) -> Sequence[DepartmentRef]:
        query = eligible_departments(workspace_id).execution_options(populate_existing=True)
        if department_ids is not None:
            query = query.where(Department.id.in_(department_ids))
        departments = self._db.scalars(query.order_by(Department.name, Department.id))
        return [DepartmentRef(dept.id, dept.name) for dept in departments]
