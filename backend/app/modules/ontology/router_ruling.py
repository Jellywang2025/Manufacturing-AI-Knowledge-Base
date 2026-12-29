from collections.abc import Sequence
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.pagination import Filters, ListPage
from app.core.policy import (
    PermissionContext,
    current_web_operation_condition,
    require_web_permission,
)
from app.infra.db import Database
from app.modules.ontology.access import (
    RULING_CONFIRM as CONFIRM,
)
from app.modules.ontology.access import (
    RULING_CREATE as CREATE,
)
from app.modules.ontology.access import (
    RULING_READ as READ,
)
from app.modules.ontology.access import (
    ensure_current_access,
    refuse_closed_confirmation,
)
from app.modules.ontology.catalog import mapping_view
from app.modules.ontology.facade import ontology_queries, read_landed_catalog
from app.modules.ontology.history_projection import ruling_history_fields
from app.modules.ontology.locks import lock_sqlite
from app.modules.ontology.mapping_models import MappingVersion
from app.modules.ontology.ruling_models import RulingCard, RulingSnapshot, RulingVersion
from app.modules.ontology.ruling_schemas import (
    CardDetails,
    CardInput,
    CardSummary,
    CreationOptions,
    DepartmentOption,
    MethodLog,
    Owner,
    SnapshotInput,
    SnapshotView,
    VersionInput,
    VersionView,
)
from app.modules.ontology.ruling_service import (
    card_details,
    card_summary,
    stage_card,
)
from app.modules.ontology.ruling_sources import (
    calculate_delivery,
    delivery_sources,
)
from app.modules.system.models import (
    DataScope,
)
from app.modules.system.service import audit
from app.web_authority import Bearer, current_web_authority
from otc_domain_pack.delivery import DEFINITIONS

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
    ensure_current_access(db, context, READ)
    response.headers["Cache-Control"] = "no-store"
    return context


Read = Annotated[PermissionContext, Depends(ruling_workspace)]


def _card(db: Session, context: Read, card_id: int, *, write: bool = False) -> RulingCard:
    criteria = (RulingCard.workspace_id == context.selected_workspace(), RulingCard.id == card_id)
    query = select(RulingCard).where(*criteria)
    if write:
        if db.get_bind().dialect.name == "sqlite":
            lock_sqlite(db, RulingCard, criteria)
        else:
            query = query.with_for_update()
    card = db.scalar(query)
    if card is None:
        raise HTTPException(404, "当前工作空间中找不到该裁决卡")
    return card


@router.get("")
def cards(
    db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
) -> list[CardSummary]:
    workspace_id = context.selected_workspace()
    created_at, status = ruling_history_fields(workspace_id)
    query = filters.apply(
        select(RulingCard).where(
            RulingCard.workspace_id == workspace_id,
            current_web_operation_condition(context, READ, all_company=True),
        ),
        at=created_at, status=status, actor=RulingCard.owner_user_id, text=(RulingCard.name,),
    )
    return [card_summary(card) for card in page.scalars(db, query, response, RulingCard.id.desc())]


@router.get("/creation-options")
def creation_options(
    request: Request, db: Database, context: Read, _create: Create
) -> CreationOptions:
    queries = ontology_queries(db, context)
    departments = queries.eligible_departments()
    mapping = queries.active_mapping()
    sources = []
    if mapping is not None:
        with read_landed_catalog(db, context) as warehouse:
            sources = [source.option(mapping.id) for source in delivery_sources(warehouse, mapping)]
    return CreationOptions(
        owners=[
            Owner(user_id=owner.id, username=owner.username)
            for owner in queries.eligible_owners()
        ],
        departments=[DepartmentOption.model_validate(dept) for dept in departments],
        sources=sources,
    )


@router.post("", status_code=201)
def create_card(
    form: CardInput, request: Request, db: Database, context: Read, _create: Create,
    credentials: Bearer,
) -> CardDetails:
    authorize = partial(current_web_authority, request, db, context, credentials)
    result = stage_card(form, request, db, context, authorize=authorize)
    db.commit()
    return result


@router.get("/{card_id}")
def read_card(card_id: ResourceId, db: Database, context: Read) -> CardDetails:
    return card_details(_card(db, context, card_id))


def _versions(card: RulingCard, db: Session) -> Sequence[RulingVersion]:
    return db.scalars(
        select(RulingVersion)
        .where(RulingVersion.card_id == card.id)
        .order_by(RulingVersion.effective_on.desc())
    ).all()


@router.get("/{card_id}/versions")
def versions(
    card_id: ResourceId, db: Database, context: Read, response: Response,
    filters: Filters, page: ListPage,
    version_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
) -> list[VersionView]:
    card = _card(db, context, card_id)
    query = select(RulingVersion).join(RulingCard).where(
        RulingVersion.card_id == card.id, RulingCard.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, READ, all_company=True),
    )
    if version_id is not None:
        query = query.where(RulingVersion.id == version_id)
    query = filters.apply(
        query, at=RulingVersion.confirmed_at, status=RulingVersion.method,
        actor=RulingVersion.confirmed_by, text=(RulingVersion.definition, RulingVersion.confirmed_by_name),
    )
    rows = page.scalars(db, query, response, RulingVersion.effective_on.desc())
    return [VersionView.model_validate(row) for row in rows]


@router.post("/{card_id}/versions", status_code=201)
def confirm_version(
    card_id: ResourceId, form: VersionInput, request: Request, db: Database, context: Read,
    _confirm: Confirm, credentials: Bearer,
) -> VersionView:
    authorize = partial(current_web_authority, request, db, context, credentials)
    card = _card(db, context, card_id, write=True)
    if context.user_id != card.owner_user_id:
        raise HTTPException(403, "仅指定的数据所有者可以确认")
    ensure_current_access(db, context, CONFIRM, authorize=authorize)
    history = _versions(card, db)
    if form.first_confirmation_only and history:
        ensure_current_access(db, context, CONFIRM, lock_actor=True, authorize=authorize)
        refuse_closed_confirmation(db, context, "ontology.ruling.confirm.denied", card.id,
                                   max(row.version for row in history))
    existing = next((row for row in history if row.effective_on == form.effective_on), None)
    if existing is not None:
        ensure_current_access(db, context, CONFIRM, authorize=authorize)
        if existing.method != form.method:
            raise HTTPException(409, "该生效日期已有其他口径，请选择不同日期")
        return VersionView.model_validate(existing)
    old = next((row for row in history if row.effective_on < form.effective_on), None)
    actor = ensure_current_access(db, context, CONFIRM, lock_actor=True, authorize=authorize)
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
    db.flush()
    audit(
        db, actor.id, card.workspace_id, "ontology.ruling.confirm", card.id,
        before={
            "version": old.version if old else None,
            "version_id": old.id if old else None,
            "effective_date": old.effective_on.isoformat() if old else None,
        },
        after={
            "version": version.version, "version_id": version.id,
            "effective_date": version.effective_on.isoformat(),
        },
    )
    with db.no_autoflush:
        authorize()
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
    credentials: Bearer,
) -> SnapshotView:
    if (form.mode == "recalculated") != (form.method is not None):
        raise HTTPException(422, "按日期发布时使用当日口径，主动重算时请选择已确认的方法")
    authorize = partial(current_web_authority, request, db, context, credentials)
    card = _card(db, context, card_id, write=True)
    ensure_current_access(db, context, CREATE, authorize=authorize)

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
            ensure_current_access(db, context, CREATE, authorize=authorize)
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
            ensure_current_access(db, context, CREATE, authorize=authorize)
            return SnapshotView.model_validate(prior)
        mapping = db.scalar(
            select(MappingVersion).where(
                MappingVersion.id == card.mapping_version_id,
                MappingVersion.workspace_id == card.workspace_id,
            )
        )
        if mapping is None:
            raise HTTPException(503, "暂时无法核对该卡的原映射")
        with read_landed_catalog(db, context) as warehouse:
            source = next(delivery_sources(warehouse, mapping_view(mapping), card.batch_id), None)
            if source is None:
                raise HTTPException(503, "暂时无法核对该卡的原批次")
            value = calculate_delivery(warehouse, source).values[version.method]
    else:
        comparison = next(
            item for item in card_details(card).comparison if item.method == version.method
        )
        value = comparison.value
    ensure_current_access(db, context, CREATE, lock_actor=True, authorize=authorize)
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
    audit(
        db, context.user_id, card.workspace_id, f"ontology.ruling.{form.mode}", card.id,
        after={
            "status": form.mode, "version": version.version, "version_id": version.id,
            "effective_date": version.effective_on.isoformat(),
        },
    )
    with db.no_autoflush:
        authorize()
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
