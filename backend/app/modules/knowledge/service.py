from collections.abc import Sequence
from datetime import timedelta
from hashlib import sha256
from logging import getLogger
from uuid import uuid4

from fastapi import HTTPException
from minio.error import MinioException
from sqlalchemy import Select, delete, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased
from urllib3.exceptions import HTTPError

from app.core.policy import PermissionContext, active_user_condition, require_fresh_web_authority
from app.infra.minio_client import StorageProvider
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
    UserGrant,
)
from app.modules.knowledge.permissions import (
    DOWNLOAD,
    MANAGE,
    READ,
    UPLOAD,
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
        context.user_id, context.dept_id, company_member=not context.is_fde_admin
    )
    query = (
        select(Document, access.label("access"))
        .join(Space, Space.id == Document.space_id)
        .where(
            space_condition(context),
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
        view.status = Status(document.status)
        view.version = document.version
        view.allow_download = document.allow_download
        view.excluded_from_formal_qa = not document.version or document.status != Status.ACTIVE
    return view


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


def reclaim_upload(
    db: Session, storage: StorageProvider, workspace_id: int, pending: PendingUpload
) -> None:
    # 调用方持有空间行锁，确保旧上传事务已经提交或回滚。
    if db.scalar(select(Document.id).where(Document.object_key == pending.object_key)) is None:
        try:
            storage.delete(NAMESPACE, workspace_id, pending.object_key)
        except STORAGE_FAILURES:
            logger.error("资料原件暂无法回收，保留待处理记录")
            return
    db.delete(pending)


def reserve_upload(db: Session, storage: StorageProvider, space: Space) -> str:
    # 限量重试早先因数据库或存储故障未完成的回收。
    cutoff = utc_now() - timedelta(minutes=10)
    stale = list(
        db.scalars(
            select(PendingUpload)
            .where(PendingUpload.space_id == space.id, PendingUpload.created_at < cutoff)
            .order_by(PendingUpload.created_at)
            .limit(10)
        )
    )
    for pending in stale:
        reclaim_upload(db, storage, space.workspace_id, pending)
    object_key = uuid4().hex
    db.add(PendingUpload(space_id=space.id, object_key=object_key))
    db.commit()
    return object_key


def recover_upload(
    db: Session, storage: StorageProvider, workspace_id: int, space_id: int, object_key: str
) -> None:
    try:
        db.rollback()
        # 新事务先等原上传事务结束，再读取最终状态。提交结果不明时保留回收记录。
        db.scalar(select(Space.id).where(Space.id == space_id).with_for_update())
        pending = db.get(PendingUpload, object_key, populate_existing=True)
        if pending is not None:
            reclaim_upload(db, storage, workspace_id, pending)
        db.commit()
    except SQLAlchemyError:
        logger.error("资料上传失败，数据库稍后可重试原件回收")


def upload_document(
    db: Session,
    context: PermissionContext,
    space_id: int,
    form: UploadInput,
    storage: StorageProvider,
    filename: str,
    media_type: str,
    data: bytes,
) -> int:
    # 在写入对象前复核空间成员，上传操作本身不授予阅读权。
    space = space_for(db, context, space_id, lock=True, operation=UPLOAD)
    verify_targets(db, context, form)
    workspace_id = space.workspace_id
    object_key = reserve_upload(db, storage, space)
    try:
        space = space_for(db, context, space_id, lock=True, operation=UPLOAD)
        document_id = write_upload(
            db, context, space, form, storage, object_key, filename, media_type, data
        )
        space_for(db, context, space_id, operation=UPLOAD)
        db.commit()
    except (SQLAlchemyError, HTTPException, *STORAGE_FAILURES):
        recover_upload(db, storage, workspace_id, space_id, object_key)
        raise
    return document_id


def write_upload(
    db: Session,
    context: PermissionContext,
    space: Space,
    form: UploadInput,
    storage: StorageProvider,
    object_key: str,
    filename: str,
    media_type: str,
    data: bytes,
) -> int:
    pending = db.get(PendingUpload, object_key)
    if pending is None:
        raise HTTPException(409, "文件上传已过期，请重试")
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
    db.add(RecognitionJob(document_id=document.id))
    audit(db, context.user_id, space.workspace_id, "knowledge.document.upload", document.id)
    db.flush()
    storage.put(NAMESPACE, space.workspace_id, object_key, data, content_type=media_type)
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
    db.commit()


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
