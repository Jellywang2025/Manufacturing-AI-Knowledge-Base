from sqlalchemy.engine import Connection

from alembic import context
from app.core.config import DatabaseSettings
from app.infra.db import Base, make_engine
from app.modules.system import models  # noqa: F401

config = context.config


def run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata, transactional_ddl=True)
    with context.begin_transaction():
        context.run_migrations()


bound_connection = config.attributes.get("connection")
if context.is_offline_mode():
    settings = DatabaseSettings()  # pyright: ignore[reportCallIssue]
    context.configure(url=settings.database_url.get_secret_value(), target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
elif bound_connection is not None:
    run(bound_connection)
else:
    engine = make_engine(DatabaseSettings())  # pyright: ignore[reportCallIssue]
    try:
        with engine.begin() as connection:
            run(connection)
    finally:
        engine.dispose()
