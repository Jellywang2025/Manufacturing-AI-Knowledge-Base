from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from hashlib import sha256
from logging import getLogger
from uuid import uuid4

from fastapi import HTTPException
from minio.error import MinioException
from sqlalchemy import Select, and_, delete, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased
from urllib3.exceptions import HTTPError

from app.core.policy import (
    PermissionContext,
    active_user_condition,
    require_current_web_session,
    require_fresh_web_authority,
)
from app.infra.minio_client import StorageProvider
from app.infra.worker_queue import enqueue
from app.modules.knowledge.models import (
    Access,
    DepartmentGrant,
    Document,
    PendingUpload,
    PermissionLog,
    Scope,
    Space,
    SpaceMember,
    Status,
    UploadState,
    UserGrant,
)
from app.modules.knowledge.permissions import (
    DOWNLOAD,
    MANAGE,
    READ,
    UPLOAD,
    current_department,
    current_operation_condition,
    document_access,
    readable_document_ids,
    readable_documents,
    space_condition,
)
from app.modules.knowledge.review_models import RecognitionJob
from app.modules.knowledge.schemas import (
    AccessInput,
    DepartmentGrantInput,
    DocumentView,
    MembershipView,
    PermissionLogView,
    PersonalAccess,
    SpaceInput,
    UploadInput,
    UserGrantInput,
)
from app.modules.system.models import (
    Department,
    Role,
    RolePermission,
    User,
    UserRole,
    as_utc,
    utc_now,
)
from app.modules.system.service import audit

NAMESPACE = "enterprise-docs"
NO_STORE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
logger = getLogger(__name__)
STORAGE_FAILURES = (OSError, MinioException, HTTPError)
PERSONAL_LOG_PREFIX = "personal:"
UPLOAD_LEASE = timedelta(minutes=10)
RECLAIM_RETRY = timedelta(minutes=2)


def unavailable() -> HTTPException:
    return HTTPException(404, "资料不存在或无权访问", headers=NO_STORE)


def space_for(
    db: Session,
    context: PermissionContext,
    space_id: int,
    *,
    lock: bool = False,
    operation: str | None = None,
) -> Space:
    query = (
        select(Space)
        .where(space_condition(context), Space.id == space_id)
        .execution_options(populate_existing=True)
    )
    if operation is not None:
        query = query.where(current_operation_condition(context, operation))
    space = db.scalar(query.with_for_update() if lock else query)
    if space is None or (lock and db.scalar(query) is None):
        raise HTTPException(404, "资料空间不存在或无权访问", headers=NO_STORE)
    return space


def actor_id(context: PermissionContext) -> int:
    if context.user_id is None:
        raise HTTPException(403, "此操作需要使用工作台账号登录", headers=NO_STORE)
    return context.user_id


def preview_identity(db: Session, context: PermissionContext) -> tuple[int, str, str | None]:
    viewer = actor_id(context)
    row = db.execute(select(User.username, User.display_name).where(User.id == viewer)).one_or_none()
    if row is None:
        raise unavailable()
    return viewer, row.username, row.display_name


def space_membership(db: Session, space: Space) -> MembershipView:
    members = list(
        db.scalars(
            select(SpaceMember.user_id)
            .where(SpaceMember.space_id == space.id)
            .order_by(SpaceMember.user_id)
        )
    )
    selection = SpaceInput(name=space.name, member_ids=members)
    return MembershipView(
        name=space.name,
        member_ids=members,
        revision=sha256(selection.model_dump_json().encode()).hexdigest(),
    )


def save_space(
    db: Session, context: PermissionContext, form: SpaceInput, space: Space | None = None
) -> Space:
    workspace_id = context.selected_workspace()
    members = set(form.member_ids)
    if not context.is_fde_admin:
        members.add(actor_id(context))
    snapshot = space_membership(db, space) if space is not None else None
    # 成员外键与权限日志会引用这些员工，和批量撤权使用相同的用户 ID 锁顺序。
    related = members | (set(snapshot.member_ids) if snapshot is not None else set())
    accounts = select(User.id).where(User.workspace_id == workspace_id, User.id.in_(related))
    require_fresh_web_authority(db, context, MANAGE, related_users=accounts)
    if space is not None:
        space_for(db, context, space.id, operation=MANAGE)
    actual = set(
        db.scalars(select(User.id).where(User.workspace_id == workspace_id, User.id.in_(members)))
    )
    if actual != members:
        raise HTTPException(422, "空间成员必须是本企业的账号")
    action = "knowledge.space.update" if space else "knowledge.space.create"
    previous_membership = None
    changed_readers: set[int] = set()
    before: dict[tuple[int, int], str] = {}
    if space is None:
        space = Space(workspace_id=workspace_id, name=form.name)
        db.add(space)
        db.flush()
    else:
        assert snapshot is not None
        previous_membership = {"name": snapshot.name, "member_ids": sorted(snapshot.member_ids)}
        if form.revision is not None and form.revision != snapshot.revision:
            raise HTTPException(409, "空间成员已更新，请关闭后重新打开空间设置", headers=NO_STORE)
        changed_readers = read_eligible_user_ids(
            db, workspace_id, members.symmetric_difference(snapshot.member_ids)
        )
        before = member_access(db, space.id, user_ids=changed_readers)
        space.name = form.name
        db.execute(delete(SpaceMember).where(SpaceMember.space_id == space.id))
    db.add_all(SpaceMember(space_id=space.id, user_id=user_id) for user_id in sorted(members))
    if changed_readers:
        db.flush()
        db.add_all(
            access_logs(
                actor_id(context), before, member_access(db, space.id, user_ids=changed_readers)
            )
        )
    audit(
        db,
        context.user_id,
        workspace_id,
        action,
        space.id,
        before=previous_membership,
        after={"name": space.name, "member_ids": [member for member in sorted(members)]},
    )
    db.commit()
    return space


def document_query(context: PermissionContext) -> Select[tuple[Document, str]]:
    access = document_access(
        context.user_id, current_department(context), company_member=not context.is_fde_admin
    )
    query = (
        select(Document, access.label("access"))
        .join(Space, Space.id == Document.space_id)
        .where(
            space_condition(context),
            Document.deleted_at.is_(None),
            current_operation_condition(context, MANAGE if context.is_fde_admin else READ),
        )
        .execution_options(populate_existing=True)
    )
    if not context.is_fde_admin:
        query = query.where(access.in_((Access.READ, Access.DISCOVER)))
    return query


def find_document(
    db: Session,
    context: PermissionContext,
    document_id: int,
    *,
    lock: bool = False,
    operation: str | None = None,
) -> tuple[Document, str]:
    query = document_query(context).where(Document.id == document_id)
    if operation is not None:
        query = query.where(current_operation_condition(context, operation))
    if lock:
        query = query.with_for_update(of=Document)
    row = db.execute(query).one_or_none()
    if row is None:
        raise unavailable()
    document, access = row
    return document, access


def editable_document(
    db: Session, context: PermissionContext, document_id: int, *, lock: bool = False
) -> Document:
    document, access = find_document(db, context, document_id, lock=lock, operation=MANAGE)
    if not context.is_fde_admin and access != Access.READ:
        raise unavailable()
    return document


def document_view(document: Document, access: str, context: PermissionContext) -> DocumentView:
    can_read = context.allows(READ) and access == Access.READ
    can_manage = context.is_fde_admin or (can_read and context.allows(MANAGE))
    view = DocumentView(
        id=document.id,
        filename=document.filename,
        can_read=can_read,
        can_download=can_read and document.allow_download and context.allows(DOWNLOAD),
    )
    if can_read or can_manage:
        view.can_manage = can_manage
        view.space_id = document.space_id
    if can_read:
        view.media_type = document.media_type
        view.status = Status(document.status)
        view.version = document.version
        view.allow_download = document.allow_download
        view.excluded_from_formal_qa = (
            not document.version or document.status != Status.ACTIVE
            or document.superseded_by_id is not None
        )
    return view


def lifecycle_document(
    db: Session, context: PermissionContext, document_id: int,
    authorize: Callable[[], PermissionContext],
) -> Document:
    current = authorize()
    document = editable_document(db, current, document_id)
    space_for(db, current, document.space_id, lock=True, operation=MANAGE)
    require_fresh_web_authority(db, context, MANAGE)
    current = authorize()
    return editable_document(db, current, document_id, lock=True)


def require_latest(document: Document) -> None:
    if document.superseded_by_id is not None:
        raise HTTPException(409, "资料已有新版本，请打开新版本后重试", headers=NO_STORE)


def change_lifecycle(
    db: Session, context: PermissionContext, document_id: int, *,
    status: Status | None, authorize: Callable[[], PermissionContext],
) -> None:
    document = lifecycle_document(db, context, document_id, authorize)
    before = {"status": document.status, "deleted_at": None}
    if status is None:
        document.deleted_at = utc_now()
        action = "knowledge.document.delete"
        enqueue_document_index(db, document, context.selected_workspace(), invalidate=True)
    else:
        require_latest(document)
        if document.status == status:
            return
        document.status = status
        action = "knowledge.document.status"
        enqueue_document_index(
            db, document, context.selected_workspace(), invalidate=status != Status.ACTIVE,
        )
    audit(
        db, context.user_id, context.workspace_id, action, document_id, before=before,
        after={
            "status": document.status,
            "deleted_at": document.deleted_at.isoformat() if document.deleted_at else None,
        },
    )
    db.commit()


def enqueue_document_index(
    db: Session, document: Document, workspace_id: int, *, invalidate: bool = False,
) -> None:
    if not invalidate and (
        document.status != Status.ACTIVE or not document.version
        or document.deleted_at is not None or document.superseded_by_id is not None
    ):
        return
    job = db.get(RecognitionJob, document.id)
    # 旧 READY 记录可能没有识别任务 ID。失效仍按文档投递，供消费者淘汰旧缓存。
    if job and (invalidate or (job.status == "READY" and job.worker_task_id is not None)):
        enqueue(db, workspace_id, "index_recognition", {
            "document_id": document.id, "recognition_id": job.worker_task_id,
        })


def verify_targets(db: Session, context: PermissionContext, form: AccessInput) -> None:
    workspace_id = context.selected_workspace()
    users = {grant.user_id for grant in form.user_grants}
    if context.is_fde_admin:
        users.discard(actor_id(context))
    actual = set(
        db.scalars(select(User.id).where(User.workspace_id == workspace_id, User.id.in_(users)))
    )
    if actual != users:
        raise HTTPException(422, "个人授权对象必须是本企业的账号")
    depts = {grant.dept_id for grant in form.department_grants}
    actual = set(
        db.scalars(
            select(Department.id).where(
                Department.workspace_id == workspace_id, Department.id.in_(depts)
            )
        )
    )
    if actual != depts:
        raise HTTPException(422, "部门授权对象必须属于本企业")


def save_grants(db: Session, document: Document, form: AccessInput) -> None:
    document.scope_type = form.scope_type
    if form.allow_download is not None:
        document.allow_download = form.allow_download
    db.add_all(
        UserGrant(document_id=document.id, user_id=grant.user_id, access=grant.access)
        for grant in form.user_grants
    )
    db.add_all(
        DepartmentGrant(
            document_id=document.id, dept_id=grant.dept_id, include_children=grant.include_children
        )
        for grant in form.department_grants
    )


def _pending(
    db: Session, space_id: int, object_key: str, *, skip_locked: bool = False,
) -> PendingUpload | None:
    pending = db.get(
        PendingUpload, object_key, populate_existing=True,
        with_for_update={"skip_locked": skip_locked},
    )
    return pending if pending is not None and pending.space_id == space_id else None


def _upload_time(db: Session) -> datetime:
    if db.get_bind().dialect.name == "postgresql":
        return db.execute(select(func.clock_timestamp())).scalar_one()
    return utc_now()


def _expired(pending: PendingUpload, now: datetime) -> bool:
    if pending.expires_at is None:
        return as_utc(pending.created_at) + UPLOAD_LEASE <= now
    return as_utc(pending.expires_at) <= now


def start_upload(db: Session, space_id: int, object_key: str) -> None:
    pending = _pending(db, space_id, object_key)
    now = _upload_time(db)
    if pending is None or pending.state != UploadState.RESERVED or _expired(pending, now):
        raise HTTPException(409, "文件上传已过期，请重试", headers=NO_STORE)
    pending.state = UploadState.WRITING
    pending.expires_at = now + UPLOAD_LEASE
    pending.writer_settled = False


def reclaim_upload(
    db: Session, storage: StorageProvider, workspace_id: int, space_id: int, object_key: str,
    *, writer_settled: bool | None = None,
) -> None:
    token = uuid4().hex
    with db.begin():
        # 常规回收跳过繁忙的预留。已知写入结束时等短事务释放行锁，以持久保存该确认。
        pending = _pending(db, space_id, object_key, skip_locked=writer_settled is not True)
        if pending is None:
            return
        now = _upload_time(db)
        if writer_settled is None and not _expired(pending, now):
            return
        if db.scalar(select(Document.id).where(Document.object_key == object_key)) is not None:
            db.delete(pending)
            return
        if writer_settled:
            pending.writer_settled = True
        pending.state = UploadState.RECLAIMING
        pending.reclaim_token = token
        pending.expires_at = now + RECLAIM_RETRY

    storage.delete(NAMESPACE, workspace_id, object_key)

    with db.begin():
        pending = _pending(db, space_id, object_key)
        if pending is not None and pending.reclaim_token == token:
            if pending.writer_settled:
                db.delete(pending)
            else:
                # 写入结果仍不明，保留登记，防止延迟写入在本次删除之后才出现。
                pending.expires_at = _upload_time(db) + RECLAIM_RETRY


def reserve_upload(db: Session, storage: StorageProvider, space: Space) -> str:
    workspace_id, space_id = space.workspace_id, space.id
    now = _upload_time(db)
    stale = list(
        db.scalars(
            select(PendingUpload.object_key)
            .where(
                PendingUpload.space_id == space_id,
                or_(
                    PendingUpload.expires_at <= now,
                    and_(
                        PendingUpload.expires_at.is_(None),
                        PendingUpload.created_at <= now - UPLOAD_LEASE,
                    ),
                ),
            )
            .order_by(func.coalesce(PendingUpload.expires_at, PendingUpload.created_at))
            .limit(10)
        )
    )
    object_key = uuid4().hex
    db.add(PendingUpload(space_id=space_id, object_key=object_key, expires_at=now + UPLOAD_LEASE))
    db.commit()
    # 空间和源附件加锁的登记事务已结束，可以限量重试早先未完成的回收。
    for key in stale:
        recover_upload(db, storage, workspace_id, space_id, key)
    return object_key


def recover_upload(
    db: Session, storage: StorageProvider, workspace_id: int, space_id: int, object_key: str,
    *, writer_settled: bool | None = None,
) -> None:
    try:
        db.rollback()
        reclaim_upload(db, storage, workspace_id, space_id, object_key, writer_settled=writer_settled)
    except (SQLAlchemyError, *STORAGE_FAILURES):
        logger.warning("资料原件保留待回收记录")


def upload_target(
    db: Session, context: PermissionContext, space_id: int, form: UploadInput,
    *, authorize: Callable[[], PermissionContext],
) -> Space:
    actor = actor_id(context)

    def check_session() -> PermissionContext:
        user = db.get(User, actor, populate_existing=True)
        require_current_web_session(context, user)
        return authorize()

    current = check_session()
    try:
        space_for(db, current, space_id, operation=UPLOAD)
        # 成员和授权变更也先锁资料空间，再锁账号。等待空间时不能占用账号行锁。
        space = space_for(db, current, space_id, lock=True)
        current = check_session()
        space_for(db, current, space_id, operation=UPLOAD)
    except HTTPException:
        check_session()
        raise

    grants = {grant.user_id for grant in form.user_grants}
    # 与组织批量撤权同序锁账号，涵盖稍后外键需要的个人授权目标。
    users = {
        user.id: user
        for user in db.scalars(
            select(User)
            .where(
                or_(
                    User.id == actor,
                    and_(User.workspace_id == context.selected_workspace(), User.id.in_(grants)),
                )
            )
            .order_by(User.id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    }
    require_current_web_session(context, users.get(actor))
    current = authorize()
    if not grants <= users.keys():
        raise HTTPException(422, "个人授权对象必须是本企业的账号")
    space_for(db, current, space_id, operation=UPLOAD)
    verify_targets(db, current, form)
    return space


def upload_document(
    db: Session,
    context: PermissionContext,
    space_id: int,
    form: UploadInput,
    storage: StorageProvider,
    filename: str,
    media_type: str,
    data: bytes,
    *,
    authorize: Callable[[], PermissionContext],
    replace_id: int | None = None,
) -> int:
    if replace_id is not None:
        source = editable_document(db, authorize(), replace_id)
        require_latest(source)
        if not form.version or form.version == source.version:
            raise HTTPException(422, "换版必须填写不同的新版本号", headers=NO_STORE)
        if form.model_fields_set - {"status", "version"}:
            raise HTTPException(422, "换版沿用原授权，授权变更请单独办理", headers=NO_STORE)
        acl = read_acl(db, source)
        form = UploadInput.model_validate(
            acl.model_dump() | {"version": form.version, "status": form.status}
        )
    space = upload_target(db, context, space_id, form, authorize=authorize)
    workspace_id = space.workspace_id
    object_key = reserve_upload(db, storage, space)
    writer_settled = True
    try:
        with db.begin():
            upload_target(db, context, space_id, form, authorize=authorize)
            start_upload(db, space_id, object_key)
            authorize()
        writer_settled = False
        storage.put(NAMESPACE, workspace_id, object_key, data, content_type=media_type)
        writer_settled = True
        space = upload_target(db, context, space_id, form, authorize=authorize)
        source = None
        if replace_id is not None:
            source = editable_document(db, authorize(), replace_id, lock=True)
            require_latest(source)
            if source.space_id != space.id or read_acl(db, source).revision != form.revision:
                raise HTTPException(409, "资料授权已变更，请重新发起换版", headers=NO_STORE)
        document_id = stage_upload(db, context, space, form, object_key, filename, media_type)
        if source is not None:
            previous_status = source.status
            source.superseded_from_status = previous_status
            source.status, source.superseded_by_id = Status.DEPRECATED, document_id
            enqueue_document_index(db, source, workspace_id, invalidate=True)
            audit(
                db, context.user_id, workspace_id, "knowledge.document.replace", source.id,
                before={"status": previous_status},
                after={"status": source.status, "superseded_by_id": document_id},
            )
        current = authorize()
        space_for(db, current, space_id, operation=UPLOAD)
        verify_targets(db, current, form)
        if source is not None:
            editable_document(db, current, source.id)
        authorize()
        db.commit()
    except Exception:
        recover_upload(db, storage, workspace_id, space_id, object_key, writer_settled=writer_settled)
        raise
    return document_id


def stage_upload(
    db: Session,
    context: PermissionContext,
    space: Space,
    form: UploadInput,
    object_key: str,
    filename: str,
    media_type: str,
) -> int:
    pending = _pending(db, space.id, object_key)
    if pending is None or pending.state != UploadState.WRITING or _expired(pending, _upload_time(db)):
        raise HTTPException(409, "文件上传已过期，请重试", headers=NO_STORE)
    verify_targets(db, context, form)
    document = Document(
        space_id=space.id,
        filename=filename,
        object_key=object_key,
        media_type=media_type,
        uploaded_by=actor_id(context),
        version=form.version,
        status=form.status,
        scope_type=form.scope_type,
        allow_download=form.allow_download is True,
    )
    db.add(document)
    db.flush()
    save_grants(db, document, form)
    task_id = enqueue(db, space.workspace_id, "recognize", {"document_id": document.id})
    db.add(RecognitionJob(document_id=document.id, worker_task_id=task_id))
    audit(
        db, context.user_id, space.workspace_id, "knowledge.document.upload", document.id,
        after={
            "space_id": space.id,
            "scope_type": document.scope_type,
            "allow_download": document.allow_download,
        },
    )
    db.flush()
    db.delete(pending)
    return document.id


def read_acl(db: Session, document: Document) -> AccessInput:
    user_grants = db.scalars(
        select(UserGrant).where(UserGrant.document_id == document.id).order_by(UserGrant.user_id)
    )
    groups = db.scalars(
        select(DepartmentGrant)
        .where(DepartmentGrant.document_id == document.id)
        .order_by(DepartmentGrant.dept_id)
    )
    acl = AccessInput(
        scope_type=Scope(document.scope_type),
        user_grants=[
            UserGrantInput(user_id=row.user_id, access=Access(row.access)) for row in user_grants
        ],
        department_grants=[
            DepartmentGrantInput(dept_id=row.dept_id, include_children=row.include_children)
            for row in groups
        ],
        allow_download=document.allow_download,
    )
    return acl.model_copy(update={"revision": sha256(acl.model_dump_json().encode()).hexdigest()})


def read_eligible_user_ids(
    db: Session, workspace_id: int, candidates: set[int] | Select[tuple[int]]
) -> set[int]:
    # 保存前固定岗位资格，避免把其他事务的岗位变更归入本次授权日志。
    return set(
        db.scalars(
            select(UserRole.user_id)
            .join(Role, Role.id == UserRole.role_id)
            .join(RolePermission, RolePermission.role_id == Role.id)
            .join(User, User.id == UserRole.user_id)
            .where(
                UserRole.user_id.in_(candidates),
                Role.workspace_id == workspace_id,
                Role.is_active,
                Role.deleted_at.is_(None),
                RolePermission.permission_code == READ,
                User.workspace_id == workspace_id,
                ~User.is_fde_admin,
                active_user_condition(),
            )
        )
    )


def member_access(
    db: Session,
    space_id: int,
    *,
    document_id: int | None = None,
    user_ids: set[int],
) -> dict[tuple[int, int], str]:
    if not user_ids:
        return {}
    access = document_access(User.id, User.dept_id)
    query = (
        select(Document.id, User.id, access)
        .select_from(Document)
        .join(Space, Space.id == Document.space_id)
        .join(SpaceMember, SpaceMember.space_id == Space.id)
        .join(User, (User.id == SpaceMember.user_id) & (User.workspace_id == Space.workspace_id))
        .where(Space.id == space_id, User.id.in_(user_ids))
    )
    if document_id is not None:
        query = query.where(Document.id == document_id)
    return {(doc_id, user_id): value for doc_id, user_id, value in db.execute(query)}


def access_logs(
    actor: int,
    before: dict[tuple[int, int], str],
    after: dict[tuple[int, int], str],
    *,
    personal_changes: dict[tuple[int, int], tuple[PersonalAccess, PersonalAccess]] | None = None,
) -> list[PermissionLog]:
    personal_changes = personal_changes or {}
    changes = []
    for key in sorted(before.keys() | after.keys() | personal_changes.keys()):
        old, new = before.get(key, Access.DENY), after.get(key, Access.DENY)
        personal = personal_changes.get(key)
        if old != new or personal is not None:
            # 同一个人的配置与实际权限共用一条记录。旧值和新值两列保留实际权限语义。
            field = PERSONAL_LOG_PREFIX + ":".join(personal) if personal else "access"
            changes.append(
                PermissionLog(
                    document_id=key[0],
                    actor_id=actor,
                    subject_user_id=key[1],
                    field=field,
                    old_access=old if old != new else None,
                    new_access=new if old != new else None,
                )
            )
    return changes


def department_grant_logs(
    actor: int, document_id: int, old: AccessInput, new: AccessInput
) -> list[PermissionLog]:
    before = {grant.dept_id: grant.include_children for grant in old.department_grants}
    after = {grant.dept_id: grant.include_children for grant in new.department_grants}
    states = {None: "UNGRANTED", False: "DEPT_ONLY", True: "DEPT_AND_CHILD"}
    return [
        PermissionLog(
            document_id=document_id,
            actor_id=actor,
            subject_dept_id=dept_id,
            field="department",
            old_access=states[before.get(dept_id)],
            new_access=states[after.get(dept_id)],
        )
        for dept_id in sorted(before.keys() | after.keys())
        if before.get(dept_id) != after.get(dept_id)
    ]


def update_acl(
    db: Session, context: PermissionContext, document: Document, form: AccessInput
) -> None:
    old = read_acl(db, document)
    space_members = select(SpaceMember.user_id).where(SpaceMember.space_id == document.space_id)
    old_grantees = {grant.user_id for grant in old.user_grants}
    grantees = old_grantees | {grant.user_id for grant in form.user_grants}
    affected = select(User.id).where(
        or_(
            (User.workspace_id == context.selected_workspace())
            & or_(User.id.in_(grantees), User.id.in_(space_members)),
            User.is_fde_admin & User.workspace_id.is_(None) & User.id.in_(old_grantees),
        )
    )
    require_fresh_web_authority(db, context, MANAGE, related_users=affected)
    editable_document(db, context, document.id)
    verify_targets(db, context, form)
    if form.revision is not None and form.revision != old.revision:
        raise HTTPException(409, "文件授权已更新，请关闭后重新打开授权设置", headers=NO_STORE)
    readers = read_eligible_user_ids(db, context.selected_workspace(), space_members)
    before = member_access(db, document.space_id, document_id=document.id, user_ids=readers)
    db.execute(delete(UserGrant).where(UserGrant.document_id == document.id))
    db.execute(delete(DepartmentGrant).where(DepartmentGrant.document_id == document.id))
    save_grants(db, document, form)
    db.flush()
    after = member_access(db, document.space_id, document_id=document.id, user_ids=readers)
    # FDE 的原件权限同样来自明确个人授权，但 FDE 账号不在企业空间成员表。
    old_personal = {grant.user_id: grant.access for grant in old.user_grants}
    new_personal = {grant.user_id: grant.access for grant in form.user_grants}
    fde_ids = db.scalars(
        select(User.id).where(
            User.is_fde_admin, User.id.in_(old_personal.keys() | new_personal.keys())
        )
    )
    for user_id in fde_ids:
        before[document.id, user_id] = old_personal.get(user_id, Access.DENY)
        after[document.id, user_id] = new_personal.get(user_id, Access.DENY)
    actor = actor_id(context)
    personal_changes: dict[tuple[int, int], tuple[PersonalAccess, PersonalAccess]] = {
        (document.id, user_id): (
            old_personal.get(user_id, "UNSET"),
            new_personal.get(user_id, "UNSET"),
        )
        for user_id in old_personal.keys() | new_personal.keys()
        if old_personal.get(user_id) != new_personal.get(user_id)
    }
    changes = access_logs(actor, before, after, personal_changes=personal_changes)
    changes.extend(department_grant_logs(actor, document.id, old, form))
    if old.scope_type != document.scope_type:
        changes.append(
            PermissionLog(
                document_id=document.id,
                actor_id=actor,
                field="scope",
                old_access=old.scope_type,
                new_access=document.scope_type,
            )
        )
    if old.allow_download != document.allow_download:
        changes.append(
            PermissionLog(
                document_id=document.id,
                actor_id=actor,
                field="download",
                old_access="ALLOW" if old.allow_download else "BLOCK",
                new_access="ALLOW" if document.allow_download else "BLOCK",
            )
        )
    db.add_all(changes)
    audit(
        db,
        context.user_id,
        context.workspace_id,
        "knowledge.document.acl",
        document.id,
        before=old.model_dump(mode="json"),
        after=read_acl(db, document).model_dump(mode="json"),
    )
    if any(level == Access.READ and before.get(key) != Access.READ for key, level in after.items()):
        enqueue_document_index(db, document, context.selected_workspace())


def permission_logs(
    db: Session, context: PermissionContext, document: Document
) -> Sequence[PermissionLogView]:
    actor, subject, department = aliased(User), aliased(User), aliased(Department)
    query = (
        select(PermissionLog, actor.username, subject.username, department.name)
        .join(actor, actor.id == PermissionLog.actor_id)
        .outerjoin(subject, subject.id == PermissionLog.subject_user_id)
        .outerjoin(department, department.id == PermissionLog.subject_dept_id)
        .where(PermissionLog.document_id == document.id)
        .order_by(PermissionLog.id.desc())
    )
    if context.is_fde_admin:
        query = query.where(current_operation_condition(context, MANAGE))
    else:
        query = query.where(
            PermissionLog.document_id.in_(readable_document_ids(context, document.space_id))
        )
    views = []
    for log, name, subject_name, department_name in db.execute(query):
        field = log.field
        old_personal: PersonalAccess | None = None
        new_personal: PersonalAccess | None = None
        if field.startswith(PERSONAL_LOG_PREFIX):
            previous, current = field.removeprefix(PERSONAL_LOG_PREFIX).split(":")
            old_personal = "UNSET" if previous == "UNSET" else Access(previous)
            new_personal = "UNSET" if current == "UNSET" else Access(current)
            field = "personal" if log.old_access is None else "access"
        views.append(
            PermissionLogView(
                id=log.id,
                actor_id=log.actor_id,
                actor_name=name,
                subject_user_id=log.subject_user_id,
                subject_dept_id=log.subject_dept_id,
                subject_name=department_name if log.subject_dept_id is not None else subject_name,
                field=field,
                old_access=log.old_access,
                new_access=log.new_access,
                old_personal_access=old_personal,
                new_personal_access=new_personal,
                created_at=as_utc(log.created_at),
            )
        )
    return views


def readable_document(
    db: Session, context: PermissionContext, document_id: int, *, download: bool = False
) -> Document:
    query = readable_documents(context).where(Document.id == document_id)
    if download:
        query = query.where(Document.allow_download, current_operation_condition(context, DOWNLOAD))
    document = db.scalar(query.execution_options(populate_existing=True))
    if document is None:
        raise unavailable()
    return document


def log_document(db: Session, context: PermissionContext, document_id: int) -> Document:
    if context.is_fde_admin:
        document, _ = find_document(db, context, document_id)
        return document
    return readable_document(db, context, document_id)
