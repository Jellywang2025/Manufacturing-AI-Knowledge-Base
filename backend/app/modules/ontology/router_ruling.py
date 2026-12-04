import hashlib
import json
import sqlite3
from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from sqlalchemy import Select, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.policy import PermissionContext, require_web_permission
from app.infra.db import Database
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.ruling_models import RulingCard, RulingSnapshot, RulingVersion
from app.modules.ontology.ruling_schemas import (
    DEFINITIONS,
    CardDetails,
    CardInput,
    CardSummary,
    Comparison,
    CreationOptions,
    DepartmentOption,
    MethodLog,
    Owner,
    Provenance,
    SnapshotInput,
    SnapshotView,
    VersionInput,
    VersionView,
)
from app.modules.ontology.ruling_sources import (
    active_mapping,
    calculate_delivery,
    delivery_sources,
    ruling_warehouse,
)
from app.modules.system.models import (
    DataScope,
    Department,
    Role,
    RolePermission,
    User,
    UserRole,
    Workspace,
)
from app.modules.system.service import audit

READ = "ontology:ruling:read"
CREATE = "ontology:ruling:create"
CONFIRM = "ontology:ruling:confirm"
PERMISSIONS = {
    READ: "查看指标口径裁决及历史结果",
    CREATE: "创建口径裁决卡及生成历史结果",
    CONFIRM: "确认指标计算方法和生效日期",
}

ReadPermission = Annotated[PermissionContext, Depends(require_web_permission(READ))]
Create = Annotated[PermissionContext, Depends(require_web_permission(CREATE))]
Confirm = Annotated[PermissionContext, Depends(require_web_permission(CONFIRM))]
ResourceId = Annotated[int, Path(gt=0, le=2_147_483_647)]
router = APIRouter(prefix="/ontology/rulings", tags=["指标口径裁决"])


def ruling_workspace(
    context: ReadPermission, response: Response, db: Database
) -> PermissionContext:
    # 原始落仓层没有部门归属，沿用对象与表映射的全公司数据权限约束。
    if context.data_scope != DataScope.ALL:
        raise HTTPException(403, "指标口径裁决需要全公司数据权限")
    context.selected_workspace()
    _ensure_current_access(db, context, READ)
    response.headers["Cache-Control"] = "no-store"
    return context


Read = Annotated[PermissionContext, Depends(ruling_workspace)]


def _workspace_members(workspace_id: int, *permissions: str) -> Select[tuple[User]]:
    roles = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.workspace_id == workspace_id)
    )
    with_permissions = roles.join(RolePermission, RolePermission.role_id == Role.id)
    return select(User).where(
        User.workspace_id == workspace_id,
        User.is_fde_admin.is_(False),
        User.id.in_(roles.where(Role.data_scope == DataScope.ALL)),
        *(
            User.id.in_(with_permissions.where(RolePermission.permission_code == permission))
            for permission in permissions
        ),
    )


def _eligible_owners(db: Session, workspace_id: int, user_id: int | None = None) -> Sequence[User]:
    query = _workspace_members(workspace_id, READ, CONFIRM)
    if user_id is not None:
        query = query.where(User.id == user_id)
    return db.scalars(query.order_by(User.username, User.id)).all()


def _ensure_current_access(db: Session, context: PermissionContext, permission: str) -> User:
    # 同一查询复核操作权限与数据范围，写入等待锁后再次核对。
    query = (
        select(User).where(User.is_fde_admin.is_(True))
        if context.is_fde_admin
        else _workspace_members(context.selected_workspace(), *dict.fromkeys((READ, permission)))
    )
    user = db.scalar(query.where(User.id == context.user_id, User.must_change_password.is_(False)))
    if user is None:
        raise HTTPException(403, "当前账号缺少操作权限")
    return user


def _lock_sqlite(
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


def _lock_workspace(db: Session, workspace_id: int) -> None:
    criterion = Workspace.id == workspace_id
    if db.get_bind().dialect.name == "sqlite":
        _lock_sqlite(db, Workspace, (criterion,))
    else:
        db.execute(select(Workspace.id).where(criterion).with_for_update())


def _card(db: Session, context: Read, card_id: int, *, write: bool = False) -> RulingCard:
    criteria = (RulingCard.workspace_id == context.selected_workspace(), RulingCard.id == card_id)
    query = select(RulingCard).where(*criteria)
    if write:
        if db.get_bind().dialect.name == "sqlite":
            _lock_sqlite(db, RulingCard, criteria)
        else:
            query = query.with_for_update()
    card = db.scalar(query)
    if card is None:
        raise HTTPException(404, "当前工作空间中找不到该裁决卡")
    return card


def _summary(card: RulingCard) -> CardSummary:
    return CardSummary(
        id=card.id,
        name=card.name,
        owner=Owner(user_id=card.owner_user_id, username=card.owner_name),
    )


def _details(card: RulingCard) -> CardDetails:
    return CardDetails(
        **_summary(card).model_dump(),
        provenance=Provenance.model_validate(card.provenance),
        comparison=[Comparison.model_validate(item) for item in card.comparison],
    )


@router.get("")
def cards(db: Database, context: Read) -> list[CardSummary]:
    return [
        _summary(card)
        for card in db.scalars(
            select(RulingCard)
            .where(RulingCard.workspace_id == context.selected_workspace())
            .order_by(RulingCard.id.desc())
        )
    ]


@router.get("/creation-options")
def creation_options(
    request: Request, db: Database, context: Read, _create: Create
) -> CreationOptions:
    workspace_id = context.selected_workspace()
    departments = db.scalars(
        select(Department)
        .where(Department.workspace_id == workspace_id)
        .order_by(Department.name, Department.id)
    )
    mapping = active_mapping(db, workspace_id)
    sources = []
    if mapping is not None:
        with ruling_warehouse(request, db, workspace_id) as warehouse:
            sources = [source.option(mapping.id) for source in delivery_sources(warehouse, mapping)]
    return CreationOptions(
        owners=[
            Owner(user_id=owner.id, username=owner.username)
            for owner in _eligible_owners(db, workspace_id)
        ],
        departments=[DepartmentOption.model_validate(dept) for dept in departments],
        sources=sources,
    )


@router.post("", status_code=201)
def create_card(
    form: CardInput, request: Request, db: Database, context: Read, _create: Create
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
    _lock_workspace(db, workspace_id)
    _ensure_current_access(db, context, CREATE)
    existing = db.scalar(
        select(RulingCard).where(
            RulingCard.workspace_id == workspace_id,
            RulingCard.request_fingerprint == fingerprint,
        )
    )
    if existing is not None:
        return _details(existing)

    owners = _eligible_owners(db, workspace_id, form.owner_user_id)
    if not owners:
        raise HTTPException(422, "请选择本企业具备确认权限的数据所有者")
    departments = {
        dept.id: dept.name
        for dept in db.scalars(
            select(Department).where(
                Department.workspace_id == workspace_id,
                Department.id.in_(department_ids),
            )
        )
    }
    if departments.keys() != department_ids:
        raise HTTPException(422, "请选择本企业的主张部门")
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
    comparison = [
        Comparison(
            department_name=departments[position.department_id],
            method=position.method,
            definition=DEFINITIONS[position.method],
            value=totals.values[position.method],
        ).model_dump(mode="json")
        for position in form.positions
    ]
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
    audit(db, context.user_id, workspace_id, "ontology.ruling.create", card.id)
    db.commit()
    return _details(card)


@router.get("/{card_id}")
def read_card(card_id: ResourceId, db: Database, context: Read) -> CardDetails:
    return _details(_card(db, context, card_id))


def _versions(card: RulingCard, db: Session) -> Sequence[RulingVersion]:
    return db.scalars(
        select(RulingVersion)
        .where(RulingVersion.card_id == card.id)
        .order_by(RulingVersion.effective_on.desc())
    ).all()


@router.get("/{card_id}/versions")
def versions(card_id: ResourceId, db: Database, context: Read) -> list[VersionView]:
    return [VersionView.model_validate(row) for row in _versions(_card(db, context, card_id), db)]


@router.post("/{card_id}/versions", status_code=201)
def confirm_version(
    card_id: ResourceId, form: VersionInput, db: Database, context: Read, _confirm: Confirm
) -> VersionView:
    card = _card(db, context, card_id, write=True)
    if context.user_id != card.owner_user_id:
        raise HTTPException(403, "仅指定的数据所有者可以确认")
    actor = _ensure_current_access(db, context, CONFIRM)
    history = _versions(card, db)
    existing = next((row for row in history if row.effective_on == form.effective_on), None)
    if existing is not None:
        if existing.method != form.method:
            raise HTTPException(409, "该生效日期已有其他口径，请选择不同日期")
        return VersionView.model_validate(existing)
    old = next((row for row in history if row.effective_on < form.effective_on), None)
    version = RulingVersion(
        card_id=card.id,
        version=max((row.version for row in history), default=0) + 1,
        method=form.method,
        definition=DEFINITIONS[form.method],
        old_definition=old.definition if old else None,
        effective_on=form.effective_on,
        confirmed_by=actor.id,
        confirmed_by_name=actor.username,
    )
    db.add(version)
    audit(db, actor.id, card.workspace_id, "ontology.ruling.confirm", card.id)
    db.commit()
    return VersionView.model_validate(version)


@router.get("/{card_id}/snapshots")
def snapshots(card_id: ResourceId, db: Database, context: Read) -> list[SnapshotView]:
    card = _card(db, context, card_id)
    return [
        SnapshotView.model_validate(row)
        for row in db.scalars(
            select(RulingSnapshot)
            .where(RulingSnapshot.card_id == card.id)
            .order_by(RulingSnapshot.business_date.desc(), RulingSnapshot.id.desc())
        )
    ]


@router.post("/{card_id}/snapshots", status_code=201)
def create_snapshot(
    card_id: ResourceId,
    form: SnapshotInput,
    request: Request,
    db: Database,
    context: Read,
    _create: Create,
) -> SnapshotView:
    if (form.mode == "recalculated") != (form.method is not None):
        raise HTTPException(422, "按日期发布时使用当日口径，主动重算时请选择已确认的方法")
    card = _card(db, context, card_id, write=True)
    _ensure_current_access(db, context, CREATE)

    def existing_result(result_key: str) -> RulingSnapshot | None:
        return db.scalar(
            select(RulingSnapshot).where(
                RulingSnapshot.card_id == card.id,
                RulingSnapshot.business_date == form.business_date,
                RulingSnapshot.result_key == result_key,
            )
        )

    if form.mode == "published":
        original = existing_result("published")
        if original is not None:
            return SnapshotView.model_validate(original)
    history = _versions(card, db)
    version = next(
        (
            row
            for row in history
            if (
                row.method == form.method
                if form.mode == "recalculated"
                else row.effective_on <= form.business_date
            )
        ),
        None,
    )
    if version is None:
        raise HTTPException(409, "该结果没有适用的已确认口径")
    result_key = "published" if form.mode == "published" else f"recalculated:{version.id}"
    if form.mode == "recalculated":
        prior = existing_result(result_key)
        if prior is not None:
            return SnapshotView.model_validate(prior)
        mapping = db.scalar(
            select(MappingVersion).where(
                MappingVersion.id == card.mapping_version_id,
                MappingVersion.workspace_id == card.workspace_id,
            )
        )
        if mapping is None:
            raise HTTPException(503, "暂时无法核对该卡的原映射")
        with ruling_warehouse(request, db, card.workspace_id) as warehouse:
            source = next(delivery_sources(warehouse, mapping, card.batch_id), None)
            if source is None:
                raise HTTPException(503, "暂时无法核对该卡的原批次")
            value = calculate_delivery(warehouse, source).values[version.method]
    else:
        comparison = next(
            item for item in _details(card).comparison if item.method == version.method
        )
        value = comparison.value
    result = RulingSnapshot(
        card_id=card.id,
        version_id=version.id,
        business_date=form.business_date,
        mode=form.mode,
        result_key=result_key,
        method=version.method,
        definition=version.definition,
        value=str(value),
    )
    db.add(result)
    audit(db, context.user_id, card.workspace_id, f"ontology.ruling.{form.mode}", card.id)
    db.commit()
    return SnapshotView.model_validate(result)


@router.get("/{card_id}/audit-logs")
def audit_logs(card_id: ResourceId, db: Database, context: Read) -> list[MethodLog]:
    history = _versions(_card(db, context, card_id), db)
    return [
        MethodLog(
            old_value=row.old_definition,
            new_value=row.definition,
            effective_on=row.effective_on,
            confirmed_by=row.confirmed_by,
            confirmed_by_name=row.confirmed_by_name,
            confirmed_at=row.confirmed_at,
        )
        for row in sorted(history, key=lambda item: item.version, reverse=True)
    ]
