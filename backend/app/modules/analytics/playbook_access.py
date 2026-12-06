from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, _build_context, require_current_web_session
from app.modules.knowledge.qa_material import lock_readers
from app.modules.system.models import DataScope, McpToken, User


class ScopeEnvelope(BaseModel):
    all_company: bool
    department_ids: frozenset[int]
    owner_id: int | None

    @classmethod
    def from_context(cls, context: PermissionContext) -> "ScopeEnvelope":
        return cls(
            all_company=context.data_scope == DataScope.ALL,
            department_ids=context.allowed_dept_ids,
            owner_id=context.user_id if context.include_self else None,
        )

    def covers(self, origin: "ScopeEnvelope") -> bool:
        return self.all_company or (
            not origin.all_company
            and origin.department_ids <= self.department_ids
            and (origin.owner_id is None or origin.owner_id == self.owner_id)
        )


def verify_scope(db: Session, context: PermissionContext) -> PermissionContext:
    """使用统一鉴权重新核对范围。岗位配置行锁持续至业务事务结束。"""
    workspace = context.selected_workspace()
    actor = context.user_id
    lock_readers(db, workspace, {actor} if actor is not None else set())
    db.expire_all()
    user = db.get(User, actor) if actor is not None else None
    require_current_web_session(context, user)
    if actor is not None and (
        user is None
        or user.must_change_password
        or (not user.is_fde_admin and user.workspace_id != workspace)
        or (context.credential_type == "mcp" and user.is_fde_admin)
    ):
        raise HTTPException(403, "当前账号的工作空间权限已变化，请重新进入")
    binding = None
    if context.credential_type == "mcp":
        # 令牌已由调用入口认证。只复用核心解析器检查原绑定类别，不签发或扩权。
        if user is None and len(context.role_ids) != 1:
            raise HTTPException(403, "当前令牌的岗位权限已变化")
        binding = McpToken(bound_role_id=context.role_ids[0] if user is None else None)
    elif user is None:
        raise HTTPException(403, "请使用工作台账号")
    latest = _build_context(db, workspace, user, binding)
    if context.is_fde_admin != latest.is_fde_admin or not ScopeEnvelope.from_context(latest).covers(
        ScopeEnvelope.from_context(context)
    ):
        raise HTTPException(403, "当前账号的经营数据范围已变化，请重新运行")
    return latest
