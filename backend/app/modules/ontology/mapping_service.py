from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.policy import PermissionContext, get_permission_context, require_current_web_session
from app.modules.ontology.mapping_models import (
    CONTRACT_HISTORY,
    ContractVersionHistory,
    MappingVersion,
)
from app.modules.ontology.mapping_schemas import Draft
from app.modules.ontology.mapping_sources import Warehouse, open_warehouse
from app.modules.ontology.mapping_validation import validate_mapping
from app.modules.ontology.ruling_sources import active_mapping
from app.modules.system.models import DataScope, User, Workspace
from app.modules.system.service import audit

READ = "ontology:mapping:read"
ACTIVATE = "ontology:mapping:activate"
PERMISSIONS = {
    READ: "查看对象与表映射及校验落仓数据",
    ACTIVATE: "保存并生效对象与表映射",
}


def require_mapping_workspace(context: PermissionContext) -> PermissionContext:
    # 配置包含全厂数据结构，校验会读取原始台账。原始层没有部门归属，限全公司数据权限。
    if context.data_scope != DataScope.ALL:
        raise HTTPException(403, "对象与表映射需要全公司数据权限")
    context.selected_workspace()
    return context


@contextmanager
def mapping_warehouse(
    request: Request, db: Session, context: PermissionContext
) -> Iterator[Warehouse]:
    try:
        with open_warehouse(
            db,
            request.app.state.storage_provider,
            context.selected_workspace(),
        ) as warehouse:
            yield warehouse
    except (SQLAlchemyError, OSError, ValueError):
        raise HTTPException(503, "暂时无法读取工作空间的落仓数据，请稍后重试") from None


def contract_handoff(
    warehouse: Warehouse, previous: MappingVersion | None
) -> ContractVersionHistory:
    if previous is None:
        return ContractVersionHistory()
    draft = Draft.model_validate(previous.public_draft)
    sources = {
        binding.source.table_name
        for binding in draft.bindings
        if binding.object == "contracts" and binding.kind == "main"
    }
    batch_ids = {
        batch_id
        for table_name in sources
        if (table := warehouse.tables.get(table_name)) is not None
        for batch_id in table.batches
    }
    return ContractVersionHistory(
        previous_version_id=previous.id, completed_batch_ids=sorted(batch_ids)
    )


def _authorized_mapping(
    request: Request,
    db: Session,
    workspace_id: int,
    credentials: HTTPAuthorizationCredentials | None,
) -> PermissionContext:
    context = require_mapping_workspace(get_permission_context(request, db, credentials))
    if context.credential_type != "web" or context.selected_workspace() != workspace_id:
        raise HTTPException(403, "当前账号缺少操作权限")
    if not context.allows(READ) or not context.allows(ACTIVATE):
        raise HTTPException(403, "当前账号缺少操作权限")
    return context


def activate_mapping(
    draft: Draft,
    request: Request,
    db: Session,
    context: PermissionContext,
    credentials: HTTPAuthorizationCredentials | None,
    *,
    expected_version: int | None = None,
) -> MappingVersion:
    workspace_id = context.selected_workspace()
    # 同一空间串行生效，等待中可能撤权，取得锁后重新解析现有身份。
    db.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    context = _authorized_mapping(request, db, workspace_id, credentials)
    assert context.user_id is not None
    previous = active_mapping(db, workspace_id)
    if expected_version is not None and expected_version != (previous.id if previous else 0):
        raise HTTPException(409, "生效映射已更新，请重新提交映射草案")
    with mapping_warehouse(request, db, context) as warehouse:
        checked = validate_mapping(warehouse, draft)
        history = contract_handoff(warehouse, previous)
    if not checked.valid:
        raise HTTPException(422, f"映射校验未通过。{checked.issues[0].message}")
    actor = db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
    require_current_web_session(context, actor)
    context = _authorized_mapping(request, db, workspace_id, credentials)
    return publish_validated_mapping(db, context, draft, checked.yaml, history, previous)


def publish_validated_mapping(
    db: Session,
    context: PermissionContext,
    draft: Draft,
    yaml_text: str,
    history: ContractVersionHistory,
    previous: MappingVersion | None,
) -> MappingVersion:
    workspace_id = context.selected_workspace()
    stored_draft = draft.model_dump(mode="json", exclude_unset=True)
    stored_draft[CONTRACT_HISTORY] = history.model_dump(mode="json")
    version = MappingVersion(
        workspace_id=workspace_id,
        created_by=context.user_id,
        draft=stored_draft,
        yaml=yaml_text,
    )
    db.add(version)
    db.flush()
    audit(
        db,
        context.user_id,
        workspace_id,
        "ontology.mapping.activate",
        version.id,
        before={"active": previous is not None, "version_id": previous.id if previous else None},
        after={"active": True, "version_id": version.id},
    )
    return version
