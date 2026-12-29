from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import ColumnElement, false, or_
from sqlalchemy.orm import Session

from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    require_fresh_web_authority,
    require_web_permission,
)
from app.modules.otc.models import BankReceipt
from app.modules.system.models import DataScope
from app.web_authority import Bearer, current_web_authority

COMMITMENT_READ = "otc:commitment:read"
COMMITMENT_WRITE = "otc:commitment:write"
CLAIM_READ = "otc:claim:read"
CLAIM_WRITE = "otc:claim:write"
OTC_PERMISSIONS = {
    COMMITMENT_READ: "查看对外交付承诺、分段进度与历史",
    COMMITMENT_WRITE: "登记对外交付承诺、协商改期与分段进度",
    CLAIM_READ: "查看银行流水及第三方代付认领历史",
    CLAIM_WRITE: "登记银行流水与第三方代付拆单认领",
}

CommitmentRead = Annotated[PermissionContext, Depends(require_web_permission(COMMITMENT_READ))]
CommitmentWrite = Annotated[PermissionContext, Depends(require_web_permission(COMMITMENT_WRITE))]
ClaimRead = Annotated[PermissionContext, Depends(require_web_permission(CLAIM_READ))]
ClaimWrite = Annotated[PermissionContext, Depends(require_web_permission(CLAIM_WRITE))]


def receipt_scope(context: PermissionContext, permission: str) -> tuple[ColumnElement[bool], ...]:
    scope = (
        BankReceipt.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, permission),
    )
    if context.data_scope == DataScope.ALL:
        return scope
    allowed: list[ColumnElement[bool]] = [BankReceipt.department_id.in_(context.allowed_dept_ids)]
    if context.include_self:
        allowed.append(BankReceipt.owner_id == context.user_id)
    return (*scope, or_(false(), *allowed))


def authorize_write(
    db: Session, request: Request, credentials: Bearer, initial: PermissionContext, permission: str,
) -> PermissionContext:
    # 在业务行锁等待之后才锁定操作者，撤权和注销可以在等待期间正常生效。
    require_fresh_web_authority(db, initial, permission)
    context = current_web_authority(request, db, initial, credentials)
    if not context.allows(permission):
        raise HTTPException(403, "当前账号缺少操作权限")
    return context
