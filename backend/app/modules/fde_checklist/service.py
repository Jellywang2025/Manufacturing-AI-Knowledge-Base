import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from uuid import uuid4

from fastapi import HTTPException
from minio.error import MinioException
from pydantic import JsonValue
from sqlalchemy import Row, func, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from urllib3.exceptions import HTTPError

from app.infra.minio_client import StorageProvider
from app.modules.fde_checklist.models import (
    ArchiveAttachment,
    ArchiveNote,
    ChecklistItem,
    ItemStatus,
)
from app.modules.fde_checklist.schemas import (
    ArchiveView,
    AttachmentView,
    ChecklistView,
    ItemInput,
    ItemPatch,
    ItemView,
    NoteView,
    Progress,
    StageProgress,
    Summary,
)
from app.modules.fde_checklist.templates import OTC_TEMPLATE, STAGE_NAMES, Stage
from app.modules.system.models import User, Workspace, as_utc, utc_now
from app.modules.system.service import audit

ARCHIVE_NAMESPACE = "fde-archive"
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
OCTET_STREAM = "application/octet-stream"
STORAGE_ERRORS = (OSError, MinioException, HTTPError)
MEDIA_TYPE = re.compile(r"[a-zA-Z0-9!#$&^_.+-]+/[a-zA-Z0-9!#$&^_.+-]+")
logger = logging.getLogger(__name__)


def clone_otc_template(db: Session, workspace: Workspace) -> None:
    db.add_all(
        ChecklistItem(
            workspace_id=workspace.id,
            stage_code=entry.stage.value,
            title=entry.title,
            guide=entry.guide,
            tool_path=entry.tool.value,
            sort_order=order * 10,
        )
        for order, entry in enumerate(OTC_TEMPLATE, start=1)
    )


def progress_for(items: Iterable[ItemView]) -> Progress:
    total = completed = skipped = 0
    for item in items:
        total += 1
        completed += item.status == ItemStatus.COMPLETED
        skipped += item.status == ItemStatus.SKIPPED
    applicable = total - skipped
    progress = round(100 * completed / applicable) if applicable else (100 if total else 0)
    return Progress(total=total, completed=completed, skipped=skipped, progress=progress)


def attachment_filename(name: str) -> str:
    basename = re.split(r"[/\\]", name)[-1]
    cleaned = "".join(character for character in basename if character.isprintable()).strip()
    if not cleaned or cleaned in {".", ".."} or len(cleaned) > 255:
        raise HTTPException(422, "请提供不超过 255 个字符的附件名称")
    return cleaned


def attachment_media_type(value: str | None) -> str:
    if value and len(value) <= 127 and MEDIA_TYPE.fullmatch(value):
        return value.lower()
    return OCTET_STREAM


def item_audit(item: ChecklistItem) -> dict[str, JsonValue]:
    return {
        "stage_code": item.stage_code,
        "status": item.status,
        "completed_by": item.completed_by,
        "completed_at": as_utc(item.completed_at).isoformat() if item.completed_at else None,
        "sort_order": item.sort_order,
        "deletion_pending": item.deletion_pending,
    }


def note_audit(note: ArchiveNote) -> dict[str, JsonValue]:
    return {
        "item_id": note.item_id,
        "created_by": note.created_by,
        "created_at": as_utc(note.created_at).isoformat(),
        "updated_at": as_utc(note.updated_at).isoformat() if note.updated_at else None,
    }


def attachment_audit(attachment: ArchiveAttachment) -> dict[str, JsonValue]:
    return {
        "item_id": attachment.item_id,
        "size_bytes": attachment.size_bytes,
        "deletion_pending": attachment.deletion_pending,
    }


def lock_attachment_commit(db: Session, object_id: str) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(73572101, hashtext(:object_id))"),
            {"object_id": object_id},
        )


class WorkspaceChecklist:
    def __init__(
        self,
        db: Session,
        workspace_id: int,
        actor_id: int | None,
        storage: StorageProvider,
        *,
        commit_on_save: bool = True,
        authorize_write: Callable[[], object] | None = None,
    ):
        self.db = db
        self.workspace_id = workspace_id
        self.actor_id = actor_id
        self.storage = storage
        self.commit_on_save = commit_on_save
        self.authorize_write = authorize_write

    def _check_actor(self) -> None:
        if self.authorize_write is not None:
            self.authorize_write()

    def _find[T: (ChecklistItem, ArchiveNote, ArchiveAttachment)](
        self, model: type[T], resource_id: int, *, lock: bool = False
    ) -> T:
        statement = select(model).where(
            model.workspace_id == self.workspace_id, model.id == resource_id
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        record = self.db.scalar(statement)
        if record is None:
            raise HTTPException(404, "当前工作空间中找不到该记录")
        return record

    def writable_item(self, item_id: int) -> ChecklistItem:
        item = self._find(ChecklistItem, item_id, lock=True)
        if item.deletion_pending:
            raise HTTPException(409, "此核对项正在删除，请重试删除核对项")
        return item

    def _record(
        self,
        action: str,
        resource_id: int,
        *,
        before: Mapping[str, JsonValue] | None = None,
        after: Mapping[str, JsonValue] | None = None,
    ) -> None:
        audit(
            self.db,
            self.actor_id,
            self.workspace_id,
            f"fde.{action}",
            resource_id,
            before=before,
            after=after,
        )

    def _save(
        self,
        action: str,
        resource_id: int,
        *,
        before: Mapping[str, JsonValue] | None = None,
        after: Mapping[str, JsonValue] | None = None,
    ) -> None:
        self._check_actor()
        self._record(action, resource_id, before=before, after=after)
        if self.commit_on_save:
            self.db.commit()

    def _items(self, item_id: int | None = None) -> list[ItemView]:
        notes = (
            select(func.count(ArchiveNote.id))
            .where(
                ArchiveNote.workspace_id == self.workspace_id,
                ArchiveNote.item_id == ChecklistItem.id,
            )
            .scalar_subquery()
        )
        attachments = (
            select(func.count(ArchiveAttachment.id))
            .where(
                ArchiveAttachment.workspace_id == self.workspace_id,
                ArchiveAttachment.item_id == ChecklistItem.id,
            )
            .scalar_subquery()
        )
        statement = (
            select(ChecklistItem, User.username, notes, attachments)
            .outerjoin(User, ChecklistItem.completed_by == User.id)
            .where(ChecklistItem.workspace_id == self.workspace_id)
            .order_by(ChecklistItem.sort_order, ChecklistItem.id)
        )
        if item_id is not None:
            statement = statement.where(ChecklistItem.id == item_id)
        return [
            ItemView(
                id=item.id,
                workspace_id=item.workspace_id,
                stage_code=Stage(item.stage_code),
                stage_name=STAGE_NAMES[Stage(item.stage_code)],
                title=item.title,
                guide=item.guide,
                tool_path=item.tool_path,
                status=ItemStatus(item.status),
                completed_by=item.completed_by,
                completed_by_name=username,
                completed_at=as_utc(item.completed_at) if item.completed_at else None,
                sort_order=item.sort_order,
                note_count=note_count,
                attachment_count=attachment_count,
                deletion_pending=item.deletion_pending,
            )
            for item, username, note_count, attachment_count in self.db.execute(statement)
        ]

    def checklist(self) -> ChecklistView:
        items = self._items()
        stages = [
            StageProgress(
                stage_code=stage,
                stage_name=name,
                **progress_for(item for item in items if item.stage_code == stage).model_dump(),
            )
            for stage, name in STAGE_NAMES.items()
        ]
        return ChecklistView(
            items=items, summary=Summary(stages=stages, **progress_for(items).model_dump())
        )

    def item(self, item_id: int) -> ItemView:
        items = self._items(item_id)
        if not items:
            raise HTTPException(404, "当前工作空间中找不到该核对项")
        return items[0]

    def create_item(self, form: ItemInput) -> ItemView:
        item = ChecklistItem(workspace_id=self.workspace_id, **form.model_dump(mode="json"))
        self.db.add(item)
        self.db.flush()
        view = self.item(item.id)
        self._save("item.create", item.id, after=item_audit(item))
        return view

    def update_item(self, item_id: int, form: ItemPatch) -> ItemView:
        item = self.writable_item(item_id)
        before = item_audit(item)
        private_changes: list[JsonValue] = []
        status = form.status
        if status is not None and status.value != item.status:
            item.status = status.value
            item.completed_by = self.actor_id if status == ItemStatus.COMPLETED else None
            item.completed_at = utc_now() if status == ItemStatus.COMPLETED else None
        for name, value in form.model_dump(
            mode="json", exclude_unset=True, exclude={"status"}
        ).items():
            if getattr(item, name) != value:
                setattr(item, name, value)
                if name in {"title", "guide", "tool_path"}:
                    private_changes.append(name)
        self.db.flush()
        view = self.item(item.id)
        after = item_audit(item)
        if private_changes:
            after["changed_fields"] = private_changes
        if after != before:
            self._save("item.update", item.id, before=before, after=after)
        else:
            self._check_actor()
        return view

    def delete_item(self, item_id: int, *, allow_attachments: bool = True) -> None:
        item = self._find(ChecklistItem, item_id, lock=True)
        attachments = self._attachment_rows(item_id)
        if attachments and not allow_attachments:
            raise HTTPException(409, "此核对项含过程附件，请在网页核对并删除")
        if attachments:
            object_ids = [attachment.object_id for attachment, _, _ in attachments]
            self._check_actor()
            if not item.deletion_pending:
                # 保存清理状态后释放行锁，存储失败时保留可重试记录。
                before = item_audit(item)
                item.deletion_pending = True
                self._record("item.delete_pending", item.id, before=before, after=item_audit(item))
                self.db.commit()
            else:
                self.db.rollback()
            for object_id in object_ids:
                self._delete_object(object_id)
            item = self._find(ChecklistItem, item_id, lock=True)
            attachments = self._attachment_rows(item_id)
        for attachment, _, _ in attachments:
            self._record("attachment.delete", attachment.id, before=attachment_audit(attachment))
        for note in self.db.scalars(
            select(ArchiveNote).where(
                ArchiveNote.workspace_id == self.workspace_id, ArchiveNote.item_id == item_id
            )
        ):
            self._record("note.delete", note.id, before=note_audit(note))
        before = item_audit(item)
        self.db.delete(item)
        self._save("item.delete", item_id, before=before)

    def notes(self, item_id: int | None = None) -> list[NoteView]:
        statement = (
            select(ArchiveNote, ChecklistItem.title, User.username)
            .join(
                ChecklistItem,
                (ChecklistItem.workspace_id == ArchiveNote.workspace_id)
                & (ChecklistItem.id == ArchiveNote.item_id),
            )
            .outerjoin(User, ArchiveNote.created_by == User.id)
            .where(ArchiveNote.workspace_id == self.workspace_id)
            .order_by(ArchiveNote.created_at.desc(), ArchiveNote.id.desc())
        )
        if item_id is not None:
            self._find(ChecklistItem, item_id)
            statement = statement.where(ArchiveNote.item_id == item_id)
        return [
            self._note_view(note, title, username)
            for note, title, username in self.db.execute(statement)
        ]

    @staticmethod
    def _note_view(note: ArchiveNote, title: str, username: str | None) -> NoteView:
        return NoteView(
            id=note.id,
            workspace_id=note.workspace_id,
            item_id=note.item_id,
            item_title=title,
            content=note.content,
            created_by=note.created_by,
            author_name=username,
            created_at=as_utc(note.created_at),
            updated_at=as_utc(note.updated_at) if note.updated_at else None,
        )

    def create_note(self, item_id: int, content: str) -> NoteView:
        item = self.writable_item(item_id)
        note = ArchiveNote(
            workspace_id=self.workspace_id,
            item_id=item_id,
            content=content,
            created_by=self.actor_id,
        )
        self.db.add(note)
        self.db.flush()
        author = self.db.scalar(select(User.username).where(User.id == note.created_by))
        self._save("note.create", note.id, after=note_audit(note))
        return self._note_view(note, item.title, author)

    def update_note(self, note_id: int, content: str) -> NoteView:
        item = self.writable_item(self._find(ArchiveNote, note_id).item_id)
        note = self._find(ArchiveNote, note_id, lock=True)
        before = note_audit(note)
        changed = note.content != content
        if changed:
            note.content = content
            note.updated_at = utc_now()
        author = self.db.scalar(select(User.username).where(User.id == note.created_by))
        if changed:
            self._save(
                "note.update",
                note_id,
                before=before,
                after={**note_audit(note), "changed_fields": ["content"]},
            )
        else:
            self._check_actor()
        return self._note_view(note, item.title, author)

    def delete_note(self, note_id: int) -> None:
        self.writable_item(self._find(ArchiveNote, note_id).item_id)
        note = self._find(ArchiveNote, note_id, lock=True)
        before = note_audit(note)
        self.db.delete(note)
        self._save("note.delete", note_id, before=before)

    def _attachment_rows(
        self, item_id: int | None = None
    ) -> Sequence[Row[tuple[ArchiveAttachment, str, bool]]]:
        statement = (
            select(ArchiveAttachment, ChecklistItem.title, ChecklistItem.deletion_pending)
            .join(
                ChecklistItem,
                (ChecklistItem.workspace_id == ArchiveAttachment.workspace_id)
                & (ChecklistItem.id == ArchiveAttachment.item_id),
            )
            .where(ArchiveAttachment.workspace_id == self.workspace_id)
            .order_by(ArchiveAttachment.created_at.desc(), ArchiveAttachment.id.desc())
        )
        if item_id is not None:
            statement = statement.where(ArchiveAttachment.item_id == item_id)
        return self.db.execute(statement).all()

    def _attachment_view(
        self, attachment: ArchiveAttachment, title: str, item_deletion_pending: bool = False
    ) -> AttachmentView:
        return AttachmentView(
            id=attachment.id,
            workspace_id=attachment.workspace_id,
            item_id=attachment.item_id,
            item_title=title,
            filename=attachment.filename,
            content_type=attachment.content_type,
            size_bytes=attachment.size_bytes,
            storage_key=self.storage.object_key(
                ARCHIVE_NAMESPACE, self.workspace_id, attachment.object_id
            ),
            created_at=as_utc(attachment.created_at),
            deletion_pending=attachment.deletion_pending or item_deletion_pending,
        )

    def attachments(self, item_id: int | None = None) -> list[AttachmentView]:
        if item_id is not None:
            self._find(ChecklistItem, item_id)
        return [
            self._attachment_view(attachment, title, item_deletion_pending)
            for attachment, title, item_deletion_pending in self._attachment_rows(item_id)
        ]

    def archive(self) -> ArchiveView:
        return ArchiveView(notes=self.notes(), attachments=self.attachments())

    def upload(self, item_id: int, filename: str, content_type: str, data: bytes) -> AttachmentView:
        self.writable_item(item_id)
        self._check_actor()
        object_id = uuid4().hex
        self.db.rollback()
        commit_attempted = False
        try:
            self._storage_call(
                lambda: self.storage.put(
                    ARCHIVE_NAMESPACE, self.workspace_id, object_id, data, content_type=content_type
                )
            )
            lock_attachment_commit(self.db, object_id)
            item = self.writable_item(item_id)
            attachment = ArchiveAttachment(
                workspace_id=self.workspace_id,
                item_id=item_id,
                filename=filename,
                content_type=content_type,
                size_bytes=len(data),
                object_id=object_id,
                created_by=self.actor_id,
            )
            self.db.add(attachment)
            self.db.flush()
            self._check_actor()
            self._record("attachment.upload", attachment.id, after=attachment_audit(attachment))
            if self.commit_on_save:
                commit_attempted = True
                self.db.commit()
        except (HTTPException, SQLAlchemyError):
            if self._upload_confirmed_absent(object_id, commit_attempted):
                try:
                    self._delete_object(object_id)
                except HTTPException:
                    logger.warning(
                        "未提交的 FDE 附件未能完成清理",
                        extra={"workspace_id": self.workspace_id, "object_id": object_id},
                    )
            raise
        return self._attachment_view(attachment, item.title)

    def _upload_confirmed_absent(self, object_id: str, commit_attempted: bool) -> bool:
        try:
            bind = self.db.get_bind()
            self.db.rollback()
            if not commit_attempted:
                return True
            engine = bind.engine if isinstance(bind, Connection) else bind
            # 在独立事务等到原提交结束，再判断对象是否已有业务引用。
            with engine.connect() as connection:
                postgres = engine.dialect.name == "postgresql"
                if postgres:
                    connection = connection.execution_options(isolation_level="READ COMMITTED")
                with Session(connection) as probe:
                    if postgres:
                        probe.execute(text("SET LOCAL lock_timeout = '2s'"))
                    lock_attachment_commit(probe, object_id)
                    present = probe.scalar(
                        select(ArchiveAttachment.id).where(
                            ArchiveAttachment.workspace_id == self.workspace_id,
                            ArchiveAttachment.object_id == object_id,
                        )
                    )
            return present is None
        except SQLAlchemyError:
            logger.warning(
                "FDE 附件提交状态未能确认，保留对象以便复核",
                extra={"workspace_id": self.workspace_id, "object_id": object_id},
            )
            return False

    def locked_attachment(self, attachment_id: int) -> ArchiveAttachment:
        attachment = self._find(ArchiveAttachment, attachment_id)
        item = self._find(ChecklistItem, attachment.item_id, lock=True)
        attachment = self._find(ArchiveAttachment, attachment_id, lock=True)
        if item.deletion_pending or attachment.deletion_pending:
            raise HTTPException(404, "当前附件已移出可下载范围")
        return attachment

    def attachment_data(self, attachment: ArchiveAttachment) -> bytes:
        return self._storage_call(
            lambda: self.storage.get(ARCHIVE_NAMESPACE, self.workspace_id, attachment.object_id)
        )

    def download(self, attachment_id: int) -> tuple[ArchiveAttachment, bytes]:
        attachment = self.locked_attachment(attachment_id)
        object_id = attachment.object_id
        self._check_actor()
        self.db.rollback()
        data = self._storage_call(
            lambda: self.storage.get(ARCHIVE_NAMESPACE, self.workspace_id, object_id)
        )
        attachment = self.locked_attachment(attachment_id)
        self._save("attachment.download", attachment_id)
        return attachment, data

    def delete_attachment(self, attachment_id: int) -> None:
        item = self.writable_item(self._find(ArchiveAttachment, attachment_id).item_id)
        item_id = item.id
        attachment = self._find(ArchiveAttachment, attachment_id, lock=True)
        object_id = attachment.object_id
        self._check_actor()
        if not attachment.deletion_pending:
            before = attachment_audit(attachment)
            attachment.deletion_pending = True
            self._record(
                "attachment.delete_pending",
                attachment.id,
                before=before,
                after=attachment_audit(attachment),
            )
            self.db.commit()
        else:
            self.db.rollback()
        self._delete_object(object_id)
        self.writable_item(item_id)
        attachment = self._find(ArchiveAttachment, attachment_id, lock=True)
        before = attachment_audit(attachment)
        self.db.delete(attachment)
        self._save("attachment.delete", attachment_id, before=before)

    def _delete_object(self, object_id: str) -> None:
        self._storage_call(
            lambda: self.storage.delete(ARCHIVE_NAMESPACE, self.workspace_id, object_id)
        )

    @staticmethod
    def _storage_call[T](operation: Callable[[], T]) -> T:
        try:
            return operation()
        except FileNotFoundError:
            raise HTTPException(404, "找不到附件文件") from None
        except STORAGE_ERRORS:
            raise HTTPException(503, "暂时无法访问附件存储，请稍后重试") from None
