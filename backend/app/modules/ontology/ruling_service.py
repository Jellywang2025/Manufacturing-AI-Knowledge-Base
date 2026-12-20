import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence

from fastapi import HTTPException, Request
from sqlalchemy import Select, case, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.policy import (
    PermissionContext,
    active_department_condition,
    active_user_condition,
    require_current_web_session,
)
from app.modules.ontology.ruling_models import RulingCard, RulingVersion
from app.modules.ontology.ruling_schemas import (
    DEFINITIONS,
    CardDetails,
    CardInput,
    CardSummary,
    Comparison,
    Owner,
    Provenance,
)
from app.modules.ontology.ruling_sources import (
    active_mapping,
    calculate_delivery,
    delivery_sources,
    ruling_warehouse,
)
from app.modules.system.models import (
    AuditLog,
    DataScope,
    Department,
    Role,
    RolePermission,
    User,
    UserRole,
    Workspace,
)
from app.modules.system.service import audit, lock_organization

READ = "ontology:ruling:read"
CREATE = "ontology:ruling:create"
CONFIRM = "ontology:ruling:confirm"
PERMISSIONS = {
    READ: "查看指标口径裁决及历史结果",
    CREATE: "创建口径裁决卡及生成历史结果",
    CONFIRM: "确认指标计算方法和生效日期",
}


def _workspace_members(workspace_id: int, *permissions: str) -> Select[tuple[User]]:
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


def eligible_owners(db: Session, workspace_id: int, user_id: int | None = None) -> Sequence[User]:
    query = _workspace_members(workspace_id, READ, CONFIRM)
    if user_id is not None:
        query = query.where(User.id == user_id)
    return db.scalars(query.order_by(User.username, User.id)).all()


def ensure_current_access(
    db: Session,
    context: PermissionContext,
    permission: str,
    *,
    lock_actor: bool = False,
    authorize: Callable[[], PermissionContext] | None = None,
) -> User:
    if lock_actor:
        actor = (
            db.get(User, context.user_id, populate_existing=True, with_for_update={"read": True})
            if context.user_id is not None else None
        )
        require_current_web_session(context, actor)
    if authorize is not None:
        context = authorize()
    # 锁等待结束后再用新语句读取权限与范围，避免沿用等待之前的语句快照。
    query = (
        select(User).where(User.is_fde_admin.is_(True))
        if context.is_fde_admin
        else _workspace_members(context.selected_workspace(), *dict.fromkeys((READ, permission)))
    )
    query = query.where(
        User.id == context.user_id, User.must_change_password.is_(False)
    ).execution_options(populate_existing=True)
    user = db.scalar(query)
    if user is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    require_current_web_session(context, user)
    return user


def lock_sqlite(
    db: Session,
    model: type[Workspace] | type[RulingCard],
    criteria: tuple[ColumnElement[bool], ...],
) -> None:
    # SQLite 的 SELECT FOR UPDATE 无效。先取得写锁，然后读取最新业务记录。
    try:
        db.execute(update(model).where(*criteria).values(id=model.id))
    except OperationalError as error:
        code = getattr(error.orig, "sqlite_errorcode", None)
        if isinstance(code, int) and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise HTTPException(409, "有其他操作正在保存，请重试") from None
        raise


def lock_workspace(db: Session, workspace_id: int) -> None:
    criterion = Workspace.id == workspace_id
    if db.get_bind().dialect.name == "sqlite":
        lock_sqlite(db, Workspace, (criterion,))
    else:
        # 裁决互斥，但允许组织审计的工作空间外键取得键共享锁。
        db.execute(select(Workspace.id).where(criterion).with_for_update(key_share=True))


def card_summary(card: RulingCard) -> CardSummary:
    return CardSummary(
        id=card.id,
        name=card.name,
        owner=Owner(user_id=card.owner_user_id, username=card.owner_name),
    )


def card_details(card: RulingCard) -> CardDetails:
    return CardDetails(
        **card_summary(card).model_dump(),
        provenance=Provenance.model_validate(card.provenance),
        comparison=[Comparison.model_validate(item) for item in card.comparison],
    )


def stage_card(
    form: CardInput,
    request: Request,
    db: Session,
    context: PermissionContext,
    *,
    authorize: Callable[[], PermissionContext],
) -> CardDetails:
    workspace_id = context.selected_workspace()
    positions = sorted(form.positions, key=lambda position: position.method)
    department_ids = {position.department_id for position in positions}
    if {position.method for position in positions} != DEFINITIONS.keys() or len(
        department_ids
    ) != 2:
        raise HTTPException(422, "请选择两个不同部门，分别登记发货与签收主张")
    fingerprint = hashlib.sha256(
        json.dumps(
            form.model_copy(update={"positions": positions}).model_dump(), sort_keys=True
        ).encode("utf-8")
    ).hexdigest()
    if context.credential_type != "web" or context.data_scope != DataScope.ALL:
        raise HTTPException(403, "指标口径裁决需要全公司数据权限")
    lock_workspace(db, workspace_id)
    actor = ensure_current_access(db, context, CREATE, authorize=authorize)
    existing = db.scalar(
        select(RulingCard).where(
            RulingCard.workspace_id == workspace_id,
            RulingCard.request_fingerprint == fingerprint,
        )
    )
    if existing is not None:
        ensure_current_access(db, context, CREATE, authorize=authorize)
        return card_details(existing)

    owners = eligible_owners(db, workspace_id, form.owner_user_id)
    if not owners:
        raise HTTPException(422, "请选择本企业具备确认权限的数据所有者")
    mapping = active_mapping(db, workspace_id)
    if mapping is None or mapping.id != form.mapping_version_id:
        raise HTTPException(409, "生效映射已变化，请重新选择落仓来源")
    with ruling_warehouse(request, db, workspace_id) as warehouse:
        source = next(delivery_sources(warehouse, mapping, form.batch_id), None)
        if source is None:
            raise HTTPException(422, "所选批次不属于生效映射或缺少裁决所需的字段")
        totals = calculate_delivery(warehouse, source)
        provenance = Provenance(
            **source.option(mapping.id).model_dump(), raw_doc_nos=totals.raw_doc_nos
        )
    # 计算结束后再与组织变更串行，按当前部门状态和名称保存主张快照。
    lock_organization(db, workspace_id)
    departments = {
        dept.id: dept.name
        for dept in db.scalars(
            eligible_departments(workspace_id)
            .where(Department.id.in_(department_ids))
            .execution_options(populate_existing=True)
        )
    }
    if departments.keys() != department_ids:
        raise HTTPException(422, "请选择本企业的主张部门")
    comparison = [
        Comparison(
            department_name=departments[position.department_id],
            method=position.method,
            definition=DEFINITIONS[position.method],
            value=totals.values[position.method],
        ).model_dump(mode="json")
        for position in form.positions
    ]
    ensure_current_access(db, context, CREATE, authorize=authorize)
    # 创建者和所有者与批量撤权使用同一账号顺序，外键检查无需补锁低 ID 账号。
    db.scalars(
        select(User.id)
        .where(
            User.id.in_({actor.id, form.owner_user_id}),
            or_(User.id == actor.id, User.workspace_id == workspace_id),
        )
        .order_by(User.id)
        .with_for_update(read=True)
    ).all()
    ensure_current_access(db, context, CREATE, authorize=authorize)
    owners = eligible_owners(db, workspace_id, form.owner_user_id)
    if not owners:
        raise HTTPException(422, "请选择本企业具备确认权限的数据所有者")
    card = RulingCard(
        workspace_id=workspace_id,
        name=form.name,
        owner_user_id=owners[0].id,
        owner_name=owners[0].username,
        mapping_version_id=mapping.id,
        batch_id=form.batch_id,
        request_fingerprint=fingerprint,
        provenance=provenance.model_dump(mode="json"),
        comparison=comparison,
    )
    db.add(card)
    db.flush()
    audit(
        db,
        context.user_id,
        workspace_id,
        "ontology.ruling.create",
        card.id,
        after={"status": "PENDING"},
    )
    with db.no_autoflush:
        authorize()
    return card_details(card)


def ruling_history_fields(workspace_id: int):
    created_at = (
        select(AuditLog.created_at)
        .where(
            AuditLog.workspace_id == workspace_id,
            AuditLog.action == "ontology.ruling.create",
            AuditLog.resource_id == RulingCard.id,
        )
        .order_by(AuditLog.id)
        .limit(1)
        .scalar_subquery()
    )
    confirmed = select(RulingVersion.id).where(RulingVersion.card_id == RulingCard.id).exists()
    return created_at, case((confirmed, "confirmed"), else_="pending")
