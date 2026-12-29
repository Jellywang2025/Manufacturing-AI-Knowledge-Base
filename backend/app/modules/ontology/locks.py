import sqlite3

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.modules.ontology.ruling_models import RulingCard
from app.modules.system.models import Workspace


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
