from asyncio import Lock
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from sqlite3 import Connection as SQLiteConnection
from typing import Annotated

from alembic.config import Config
from fastapi import Depends, Request
from fastapi.concurrency import contextmanager_in_threadpool
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import QueuePool

from alembic import command
from app.core.config import DatabaseSettings


class Base(DeclarativeBase):
    pass


def make_engine(settings: DatabaseSettings) -> Engine:
    url = make_url(settings.database_url.get_secret_value())
    if url.drivername in {"postgresql", "postgres"}:
        url = url.set(drivername="postgresql+psycopg")
    if url.get_backend_name() == "sqlite":
        # 本地 SQLite 的请求与识别队列共用一个连接，避免读事务同时升级为写事务。
        engine = create_engine(
            url,
            connect_args={"check_same_thread": False},
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            hide_parameters=True,
        )
    else:
        engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
    if engine.dialect.name == "sqlite":
        # sqlite3 默认不为 DDL 开启事务，需要显式启用现代事务模式和外键。
        @event.listens_for(engine, "connect")
        def configure_sqlite(connection: SQLiteConnection, _record: object) -> None:
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.close()
            connection.autocommit = False

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def migrate(engine: Engine) -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    # 应用已经导入 app，避免 Alembic 在每次启动时重复添加模块搜索路径。
    config.set_main_option("prepend_sys_path", "")
    with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(73572001)")
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


@asynccontextmanager
async def db_session(request: Request) -> AsyncIterator[Session]:
    factory: sessionmaker[Session] = request.app.state.session_factory
    sqlite_lock: Lock | None = request.app.state.sqlite_session_lock
    # 在事件循环等待 SQLite 会话，避免取连接的请求占满处理当前事务所需的线程。
    lock = sqlite_lock if sqlite_lock is not None else nullcontext()
    async with lock, contextmanager_in_threadpool(factory()) as db:
        yield db


async def get_db(request: Request) -> AsyncIterator[Session]:
    async with db_session(request) as db:
        yield db


Database = Annotated[Session, Depends(get_db)]
