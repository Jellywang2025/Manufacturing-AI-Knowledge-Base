from collections.abc import Sequence
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import Select, delete, select
from sqlalchemy.orm import Session, aliased

from app.core.policy import PermissionContext
from app.infra.minio_client import StorageProvider
from app.modules.knowledge.models import (
    Access,
    DepartmentGrant,
    Document,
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
    document_access,
    space_condition,
)
from app.modules.knowledge.schemas import (
    AccessInput,
    DepartmentGrantInput,
    DocumentView,
    PermissionLogView,
    SpaceInput,
    UploadInput,
    UserGrantInput,
)
from app.modules.system.models import Department, User, as_utc
from app.modules.system.service import audit

NAMESPACE = "enterprise-docs"
NO_STORE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def unavailable() -> HTTPException:
    return HTTPException(404, "资料不存在或无权访问", headers=NO_STORE)


def space_for(
    db: Session, context: PermissionContext, space_id: int, *, lock: bool = False
) -> Space:
    query = select(Space).where(space_condition(context), Space.id == space_id)
    space = db.scalar(query.with_for_update() if lock else query)
    if space is None or (lock and db.scalar(query) is None):
        raise HTTPException(404, "资料空间不存在或无权访问", headers=NO_STORE)
    return space


def actor_id(context: PermissionContext) -> int:
    if context.user_id is None:
        raise HTTPException(403, "此操作需要使用工作台账号登录", headers=NO_STORE)
    return context.user_id


def save_space(
    db: Session, context: PermissionContext, form: SpaceInput, space: Space | None = None
) -> Space:
    workspace_id = context.selected_workspace()
    members = set(form.member_ids)
    if not context.is_fde_admin:
        members.add(actor_id(context))
    actual = set(
        db.scalars(select(User.id).where(User.workspace_id == workspace_id, User.id.in_(members)))
    )
    if actual != members:
        raise HTTPException(422, "空间成员必须是本企业的账号")
    action = "knowledge.space.update" if space else "knowledge.space.create"
    if space is None:
        space = Space(workspace_id=workspace_id, name=form.name)
        db.add(space)
        db.flush()
    else:
        space.name = form.name
        db.execute(delete(SpaceMember).where(SpaceMember.space_id == space.id))
    db.add_all(SpaceMember(space_id=space.id, user_id=user_id) for user_id in sorted(members))
    audit(db, context.user_id, workspace_id, action, space.id)
    db.commit()
    return space


def document_query(context: PermissionContext) -> Select[tuple[Document, str]]:
    access = document_access(
        context.user_id, context.dept_id, company_member=not context.is_fde_admin
    )
    query = (
        select(Document, access.label("access"))
        .join(Space, Space.id == Document.space_id)
        .where(space_condition(context))
        .execution_options(populate_existing=True)
    )
    if not context.allows(MANAGE):
        query = query.where(access.in_((Access.READ, Access.DISCOVER)))
    return query


def find_document(
    db: Session, context: PermissionContext, document_id: int, *, lock: bool = False
) -> tuple[Document, str]:
    query = document_query(context).where(Document.id == document_id)
    if lock:
        query = query.with_for_update(of=Document)
    row = db.execute(query).one_or_none()
    if row is None:
        raise unavailable()
    document, access = row
    return document, access


def document_view(document: Document, access: str, context: PermissionContext) -> DocumentView:
    can_read = context.allows(READ) and access == Access.READ
    can_manage = context.allows(MANAGE)
    view = DocumentView(
        id=document.id,
        filename=document.filename,
        can_read=can_read,
        can_download=can_read and document.allow_download and context.allows(DOWNLOAD),
    )
    if can_read or can_manage:
        view.can_manage = can_manage
        view.space_id = document.space_id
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
    space = space_for(db, context, space_id, lock=True)
    verify_targets(db, context, form)
    document = Document(
        space_id=space.id,
        filename=filename,
        object_key=uuid4().hex,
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
    audit(db, context.user_id, space.workspace_id, "knowledge.document.upload", document.id)
    # 先提交数据库写入准备，再写独立对象键。存储失败会使整条记录回滚。
    db.flush()
    storage.put(NAMESPACE, space.workspace_id, document.object_key, data, content_type=media_type)
    db.commit()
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
    return AccessInput(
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


def member_access(db: Session, document: Document) -> dict[int, str]:
    access = document_access(User.id, User.dept_id)
    members = db.execute(
        select(User.id, access)
        .select_from(Document)
        .join(Space, Space.id == Document.space_id)
        .join(SpaceMember, SpaceMember.space_id == Space.id)
        .join(User, (User.id == SpaceMember.user_id) & (User.workspace_id == Space.workspace_id))
        .where(Document.id == document.id)
    )
    return {user_id: value for user_id, value in members}


def update_acl(
    db: Session, context: PermissionContext, document: Document, form: AccessInput
) -> None:
    verify_targets(db, context, form)
    old = read_acl(db, document)
    before = member_access(db, document)
    db.execute(delete(UserGrant).where(UserGrant.document_id == document.id))
    db.execute(delete(DepartmentGrant).where(DepartmentGrant.document_id == document.id))
    save_grants(db, document, form)
    db.flush()
    after = member_access(db, document)
    changes = [
        PermissionLog(
            document_id=document.id,
            actor_id=actor_id(context),
            subject_user_id=user_id,
            field="access",
            old_access=before[user_id],
            new_access=value,
        )
        for user_id, value in sorted(after.items())
        if before[user_id] != value
    ]
    if old.scope_type != document.scope_type:
        changes.append(
            PermissionLog(
                document_id=document.id,
                actor_id=actor_id(context),
                field="scope",
                old_access=old.scope_type,
                new_access=document.scope_type,
            )
        )
    if old.allow_download != document.allow_download:
        changes.append(
            PermissionLog(
                document_id=document.id,
                actor_id=actor_id(context),
                field="download",
                old_access="ALLOW" if old.allow_download else "BLOCK",
                new_access="ALLOW" if document.allow_download else "BLOCK",
            )
        )
    db.add_all(changes)
    audit(db, context.user_id, context.workspace_id, "knowledge.document.acl", document.id)
    db.commit()


def permission_logs(db: Session, document: Document) -> Sequence[PermissionLogView]:
    actor, subject = aliased(User), aliased(User)
    records = db.execute(
        select(PermissionLog, actor.username, subject.username)
        .join(actor, actor.id == PermissionLog.actor_id)
        .outerjoin(subject, subject.id == PermissionLog.subject_user_id)
        .where(PermissionLog.document_id == document.id)
        .order_by(PermissionLog.id.desc())
    )
    return [
        PermissionLogView(
            id=log.id,
            actor_id=log.actor_id,
            actor_name=name,
            subject_user_id=log.subject_user_id,
            subject_name=subject_name,
            field=log.field,
            old_access=log.old_access,
            new_access=log.new_access,
            created_at=as_utc(log.created_at),
        )
        for log, name, subject_name in records
    ]
