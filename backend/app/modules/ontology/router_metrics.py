from collections.abc import Callable
from datetime import date
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import literal, select

from app.core.pagination import Filters, ListPage
from app.core.policy import PermissionContext, require_fde_admin, require_web_permission
from app.infra.db import Database
from app.modules.ontology.access import (
    RULING_CONFIRM,
    RULING_CREATE,
    RULING_READ,
    refuse_closed_confirmation,
)
from app.modules.ontology.facade import ontology_queries
from app.modules.ontology.metric_access import metric_definition_scope
from app.modules.ontology.metric_models import (
    MetricCard,
    MetricDefinition,
    MetricSnapshot,
    MetricVersion,
    snapshot_status,
)
from app.modules.ontology.metric_service import (
    CardEdit,
    ConfirmMetric,
    CreateMetricCard,
    SeriesInput,
    SnapshotRequest,
    available_specs,
    build_card,
    card_read_rows,
    card_view,
    company_context,
    compute_series,
    effective_version,
    get_metric,
    metric_cards,
    metric_status,
    read_card_view,
    save_spec,
    validate_spec_for_object,
    version_view,
    versions,
)
from app.modules.ontology.object_access import current_permission, fresh_write
from app.modules.system.models import as_utc
from app.modules.system.schemas import Id
from app.modules.system.service import audit
from app.web_authority import Bearer, current_web_authority
from ontology_core.metrics import MetricSpec
from ontology_core.objects import ObjectCode

router = APIRouter(prefix="/ontology/metrics", tags=["多指标口径裁决"])
ReadPermission = Annotated[PermissionContext, Depends(require_web_permission(RULING_READ))]
Create = Annotated[PermissionContext, Depends(require_web_permission(RULING_CREATE))]
Confirm = Annotated[PermissionContext, Depends(require_web_permission(RULING_CONFIRM))]
Fde = Annotated[PermissionContext, Depends(require_fde_admin)]


def _read(context: ReadPermission, response: Response) -> PermissionContext:
    response.headers["Cache-Control"] = "no-store"
    return company_context(context)


Read = Annotated[PermissionContext, Depends(_read)]


def _check_authority(authorize: Callable[[], PermissionContext], phase_permission: str) -> PermissionContext:
    current = company_context(current_permission(authorize, phase_permission))
    if not current.allows(RULING_READ):
        raise HTTPException(403, "当前账号缺少指标口径查看权限")
    return current


@router.get("/specs")
def specs(db: Database, context: Read) -> list[MetricSpec]:
    return list(available_specs(db, context).values())


@router.get("/specs/{spec_id}")
def spec_details(spec_id: Id, db: Database, context: Read) -> dict[str, object]:
    definition = db.scalar(select(MetricDefinition).where(
        metric_definition_scope(context), MetricDefinition.id == spec_id,
    ))
    if definition is None:
        raise HTTPException(404, "当前工作空间内找不到该指标声明版本")
    return {**MetricSpec.model_validate(definition.definition).model_dump(mode="json"), "id": definition.id}


@router.post("/specs", status_code=201)
def create_spec(
    spec: MetricSpec, request: Request, db: Database, context: Fde, credentials: Bearer,
) -> MetricSpec:
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = company_context(fresh_write(db, context, RULING_CREATE, authorize))
    existing = available_specs(db, current).get(spec.code)
    expected = 1 if existing is None else existing.version + 1
    if (existing is None or existing != spec) and spec.version != expected:
        raise HTTPException(409, f"该指标下一版本为 {expected}")
    if existing is not None and existing.object_code != spec.object_code:
        raise HTTPException(422, "已登记指标的所属对象不可变更")
    validate_spec_for_object(db, current, spec)
    save_spec(db, current, spec)
    _check_authority(authorize, RULING_CREATE)
    db.commit()
    return spec


@router.get("/options")
def options(db: Database, context: Read, _create: Create) -> dict[str, object]:
    queries = ontology_queries(db, context)
    return {
        "owners": [{"id": row.id, "name": row.username} for row in queries.eligible_owners()],
        "departments": [{"id": row.id, "name": row.name} for row in queries.eligible_departments()],
    }


@router.get("")
def cards(db: Database, context: Read, response: Response, filters: Filters, page: ListPage) -> list[dict[str, object]]:
    query = filters.apply(
        card_read_rows(context), at=MetricCard.created_at, status=metric_status(),
        actor=MetricCard.owner_user_id, text=(MetricCard.name,),
    )
    return [card_view(card, MetricSpec.model_validate(spec.definition), latest, effective)
            for card, spec, latest, effective in page.rows(
        db, query, response, MetricCard.id.desc(), default_limit=20,
    )]


@router.post("", status_code=201)
def create_card(
    form: CreateMetricCard, request: Request, db: Database, context: Read, _create: Create, credentials: Bearer,
) -> dict[str, object]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = company_context(fresh_write(db, context, RULING_CREATE, authorize))
    _check_authority(lambda: current, RULING_CREATE)
    card, spec = build_card(db, current, form)
    result = card_view(card, spec)
    _check_authority(authorize, RULING_CREATE)
    db.commit()
    return result


@router.get("/series-options")
def series_options(db: Database, context: Read, response: Response, filters: Filters, page: ListPage) -> list[dict[str, object]]:
    signed = select(MetricVersion.id).where(MetricVersion.card_id == MetricCard.id).exists()
    query = filters.apply(
        metric_cards(context).where(MetricCard.active, signed), at=MetricCard.created_at,
        status=literal("confirmed"), actor=MetricCard.owner_user_id,
        text=(MetricCard.name, MetricDefinition.definition["label"].as_string()),
    )
    return [{"id": card.id, "name": card.name, "unit": MetricSpec.model_validate(spec.definition).unit}
            for card, spec in page.rows(db, query, response, MetricCard.id.desc(), default_limit=20)]


def _check_dates(start_on: date, end_on: date) -> None:
    if not 0 <= (end_on - start_on).days <= 365:
        raise HTTPException(422, "查询日期范围须在 366 天以内")


@router.post("/series")
def series(
    form: SeriesInput, db: Database, context: Read, request: Request, credentials: Bearer,
) -> list[dict[str, object]]:
    _check_dates(form.start_on, form.end_on)
    if len(set(form.card_ids)) != len(form.card_ids):
        raise HTTPException(422, "请选择不同的指标裁决卡")
    cards_ = [get_metric(db, context, card_id) for card_id in form.card_ids]
    if len({spec.unit for _, spec in cards_}) != 1:
        raise HTTPException(422, "同屏对比须使用同一计量单位的指标")
    result = []
    for card, spec in cards_:
        if not card.active:
            raise HTTPException(409, "该指标已停用，请从历史查询已保留的结果")
        version = effective_version(db, context, card, form.as_of or form.end_on)
        if version is None:
            raise HTTPException(409, "查询截至日没有已生效口径")
        result.append(compute_series(db, context, card, spec, version.candidate, form.start_on, form.end_on, version))
    final = _check_authority(partial(current_web_authority, request, db, context, credentials), RULING_READ)
    for card_id in form.card_ids:
        get_metric(db, final, card_id)
    return result


@router.get("/{card_id}")
def detail(card_id: Id, db: Database, context: Read) -> dict[str, object]:
    return read_card_view(db, context, card_id)


@router.put("/{card_id}")
def edit_card(
    card_id: Id, form: CardEdit, request: Request, db: Database, context: Read, _create: Create,
    credentials: Bearer,
) -> dict[str, object]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = company_context(fresh_write(db, context, RULING_CREATE, authorize))
    card, _ = get_metric(db, current, card_id)
    before = {"name": card.name, "active": card.active}
    card.name, card.active = form.name, form.active
    audit(db, current.user_id, card.workspace_id, "ontology.metric.edit", card.id, before=before, after=form.model_dump())
    result = read_card_view(db, current, card_id)
    _check_authority(authorize, RULING_CREATE)
    db.commit()
    return result


@router.get("/{card_id}/versions")
def list_versions(
    card_id: Id, db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
    version_id: Id | None = None,
) -> list[dict[str, object]]:
    card, spec = get_metric(db, context, card_id)
    statement = versions(context, card)
    query = filters.apply(
        statement, at=MetricVersion.confirmed_at, status=MetricVersion.candidate, actor=MetricVersion.confirmed_by,
        text=(MetricVersion.candidate, MetricVersion.confirmed_by_name),
    )
    if version_id is not None:
        query = query.where(MetricVersion.id == version_id)
    return [version_view(row, spec) for row in page.scalars(db, query, response, MetricVersion.version.desc(), default_limit=20)]


@router.post("/{card_id}/versions", status_code=201)
def confirm(
    card_id: Id, form: ConfirmMetric, request: Request, db: Database, context: Read, _confirm: Confirm,
    credentials: Bearer,
) -> dict[str, object]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = company_context(fresh_write(db, context, RULING_CONFIRM, authorize))
    card, spec = get_metric(db, current, card_id)
    owner = ontology_queries(db, current).eligible_owners(card.owner_user_id)
    if current.user_id != card.owner_user_id or not owner:
        raise HTTPException(403, "仅指定且仍具备签字权限的数据所有者可以确认")
    if not card.active:
        raise HTTPException(409, "停用指标不可签发新版本")
    if form.candidate not in {position["candidate"] for position in card.positions}:
        raise HTTPException(422, "请选择本卡已登记的候选口径")
    latest = db.scalar(versions(current, card).order_by(MetricVersion.version.desc()).limit(1))
    if form.first_confirmation_only and latest is not None:
        refuse_closed_confirmation(db, current, "ontology.metric.confirm.denied", card.id, latest.version)
    if latest and latest.version == form.expected_version + 1 and (
        latest.candidate, latest.effective_on,
    ) == (form.candidate, form.effective_on):
        return version_view(latest, spec)
    latest_number = latest.version if latest else 0
    if latest_number != form.expected_version:
        raise HTTPException(409, "已有新的口径版本，请刷新后确认")
    previous = effective_version(db, current, card, form.effective_on)
    version = MetricVersion(
        card_id=card.id, version=latest_number + 1, candidate=form.candidate,
        previous_candidate=previous.candidate if previous else None, effective_on=form.effective_on,
        confirmed_by=owner[0].id, confirmed_by_name=owner[0].username,
    )
    db.add(version)
    db.flush()
    audit(db, current.user_id, card.workspace_id, "ontology.metric.confirm", card.id,
          after={"version_id": version.id, "version": version.version, "effective_on": form.effective_on.isoformat()})
    _check_authority(authorize, RULING_CONFIRM)
    db.commit()
    return version_view(version, spec)


@router.get("/{card_id}/preview")
def preview(
    card_id: Id, candidate: ObjectCode, start_on: date, end_on: date, db: Database, context: Read,
    request: Request, credentials: Bearer,
) -> dict[str, object]:
    _check_dates(start_on, end_on)
    card, spec = get_metric(db, context, card_id)
    if not card.active:
        raise HTTPException(409, "该指标已停用，请从历史查询已保留的结果")
    result = compute_series(db, context, card, spec, candidate, start_on, end_on, None)
    final = _check_authority(partial(current_web_authority, request, db, context, credentials), RULING_READ)
    get_metric(db, final, card_id)
    return result


def _snapshot_view(row: MetricSnapshot) -> dict[str, object]:
    return {"id": row.id, "version_id": row.version_id, "business_date": row.business_date,
            "mode": "published" if row.result_key == "published" else "recalculated",
            "result": row.result, "actor_id": row.actor_id, "created_at": as_utc(row.created_at)}


@router.get("/{card_id}/snapshots")
def snapshots(
    card_id: Id, db: Database, context: Read, response: Response, filters: Filters, page: ListPage,
    snapshot_id: Id | None = None,
) -> list[dict[str, object]]:
    card, _ = get_metric(db, context, card_id)
    statement = select(MetricSnapshot).join(MetricCard, MetricCard.id == MetricSnapshot.card_id).join(MetricDefinition).where(
        MetricSnapshot.card_id == card.id, metric_definition_scope(context),
    )
    query = filters.apply(
        statement, at=MetricSnapshot.created_at, status=snapshot_status(),
        actor=MetricSnapshot.actor_id, text=(literal(card.name),),
    )
    if snapshot_id is not None:
        query = query.where(MetricSnapshot.id == snapshot_id)
    return [_snapshot_view(row) for row in page.scalars(db, query, response, MetricSnapshot.id.desc(), default_limit=20)]


@router.post("/{card_id}/snapshots", status_code=201)
def snapshot(
    card_id: Id, form: SnapshotRequest, request: Request, db: Database, context: Read, _create: Create,
    credentials: Bearer,
) -> dict[str, object]:
    authorize = partial(current_web_authority, request, db, context, credentials)
    current = company_context(fresh_write(db, context, RULING_CREATE, authorize))
    card, spec = get_metric(db, current, card_id)
    key = "published" if form.version_id is None else f"recalculated:{form.version_id}"
    prior = db.scalar(select(MetricSnapshot).where(
        MetricSnapshot.card_id == card.id, MetricSnapshot.business_date == form.business_date,
        MetricSnapshot.result_key == key,
    ))
    if prior is not None:
        return _snapshot_view(prior)
    if not card.active:
        raise HTTPException(409, "停用指标不可生成新的历史结果")
    version = effective_version(db, current, card, form.business_date) if form.version_id is None else db.scalar(
        versions(current, card).where(MetricVersion.id == form.version_id),
    )
    if version is None:
        raise HTTPException(409, "该指标没有适用的已确认版本")
    result = compute_series(
        db, current, card, spec, version.candidate, form.business_date.replace(day=1), form.business_date, version,
    )
    row = MetricSnapshot(
        card_id=card.id, version_id=version.id, business_date=form.business_date, result_key=key,
        result=result, actor_id=current.user_id,
    )
    db.add(row)
    db.flush()
    audit(db, current.user_id, card.workspace_id, "ontology.metric.snapshot", row.id,
          after={"card_id": card.id, "version_id": version.id,
                 "mode": "published" if form.version_id is None else "recalculated"})
    _check_authority(authorize, RULING_CREATE)
    db.commit()
    return _snapshot_view(row)
