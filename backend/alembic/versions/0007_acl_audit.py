"""为文件权限日志增加部门授权对象，并留存 0006 无法展示的事件。"""

import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.sql.selectable import TableClause

from alembic import op

revision = "0007_acl_audit"
down_revision = "0006"
branch_labels = None
depends_on = None

DEPARTMENT_FK = "fk_kb_permission_log_subject_dept_id"
LOG_NAME = "kb_permission_log"
ARCHIVE_NAME = "kb_department_log_archive"
LOG_COLUMNS = (
    "id",
    "document_id",
    "actor_id",
    "subject_user_id",
    "field",
    "old_access",
    "new_access",
    "created_at",
    "subject_dept_id",
)
LOG = sa.table(LOG_NAME, *(sa.column(name) for name in LOG_COLUMNS))
ARCHIVE = sa.table(ARCHIVE_NAME, *(sa.column(name) for name in (*LOG_COLUMNS, "workspace_id")))
DOCUMENT = sa.table("kb_document", sa.column("id"), sa.column("space_id"))
SPACE = sa.table("kb_space", sa.column("id"), sa.column("workspace_id"))
DEPARTMENT = sa.table("sys_dept", sa.column("id"), sa.column("workspace_id"))
USER = sa.table("sys_user", sa.column("id"), sa.column("workspace_id"), sa.column("is_fde_admin"))
PERSONAL_FIELD = "personal:%"
NEW_EVENTS = sa.or_(LOG.c.field == "department", LOG.c.field.like(PERSONAL_FIELD))


def has_legacy_access(table: TableClause) -> sa.ColumnElement[bool]:
    return sa.and_(
        table.c.field.like(PERSONAL_FIELD),
        table.c.old_access.is_not(None),
        table.c.new_access.is_not(None),
    )


def lock_log() -> Connection:
    if op.get_context().as_sql:
        raise RuntimeError("文件权限日志迁移需要连接数据库，才能核对并保留历史记录。")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql("LOCK TABLE kb_permission_log IN ACCESS EXCLUSIVE MODE")
    return bind


def archive_new_events(bind: Connection) -> None:
    op.create_table(
        ARCHIVE_NAME,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("subject_user_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("field", sa.String(32), nullable=False),
        sa.Column("old_access", sa.String(16)),
        sa.Column("new_access", sa.String(16)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("subject_dept_id", sa.Integer(), sa.ForeignKey("sys_dept.id")),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.CheckConstraint(
            "(field = 'department' AND subject_dept_id IS NOT NULL) OR "
            "(field LIKE 'personal:%' AND subject_user_id IS NOT NULL AND subject_dept_id IS NULL)",
            name="ck_kb_permission_archive_subject",
        ),
    )
    source = (
        sa.select(*LOG.c, SPACE.c.workspace_id)
        .select_from(
            LOG.join(DOCUMENT, LOG.c.document_id == DOCUMENT.c.id).join(
                SPACE, DOCUMENT.c.space_id == SPACE.c.id
            )
        )
        .where(NEW_EVENTS)
    )
    bind.execute(ARCHIVE.insert().from_select((*LOG_COLUMNS, "workspace_id"), source))
    original_count = bind.scalar(sa.select(sa.func.count()).select_from(LOG).where(NEW_EVENTS))
    archived_count = bind.scalar(sa.select(sa.func.count()).select_from(ARCHIVE))
    if original_count != archived_count or bind.scalar(
        sa.select(source.except_(sa.select(ARCHIVE)).exists())
    ):
        raise RuntimeError("文件权限日志留存核对失败，原日志保持原样。")


def validate_archive(bind: Connection) -> None:
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql("LOCK TABLE kb_department_log_archive IN ACCESS EXCLUSIVE MODE")
    # 旧版可以读取同编号的实际权限记录，只有逐字段匹配时才允许恢复为完整事件。
    legacy_access = sa.and_(
        has_legacy_access(ARCHIVE),
        LOG.c.field == "access",
        *(
            LOG.c[name].is_not_distinct_from(ARCHIVE.c[name])
            for name in LOG_COLUMNS
            if name not in {"id", "field", "subject_dept_id"}
        ),
    )
    occupied = (
        sa.select(ARCHIVE.c.id)
        .select_from(ARCHIVE.join(LOG, ARCHIVE.c.id == LOG.c.id))
        .where(~legacy_access)
    )
    if (log_id := bind.scalar(occupied.limit(1))) is not None:
        raise RuntimeError(
            f"文件权限日志编号 {log_id} 已被占用，原日志与留存记录均保留。请核对冲突编号后重试。"
        )
    ownership = (
        sa.select(ARCHIVE.c.id)
        .select_from(
            ARCHIVE.outerjoin(DOCUMENT, ARCHIVE.c.document_id == DOCUMENT.c.id)
            .outerjoin(SPACE, DOCUMENT.c.space_id == SPACE.c.id)
            .outerjoin(DEPARTMENT, ARCHIVE.c.subject_dept_id == DEPARTMENT.c.id)
            .outerjoin(USER, ARCHIVE.c.subject_user_id == USER.c.id)
        )
        .where(
            sa.or_(
                SPACE.c.id.is_(None),
                SPACE.c.workspace_id != ARCHIVE.c.workspace_id,
                sa.and_(
                    ARCHIVE.c.field == "department",
                    sa.or_(
                        DEPARTMENT.c.id.is_(None),
                        DEPARTMENT.c.workspace_id != ARCHIVE.c.workspace_id,
                    ),
                ),
                sa.and_(
                    ARCHIVE.c.field.like(PERSONAL_FIELD),
                    sa.or_(
                        USER.c.id.is_(None),
                        sa.and_(
                            USER.c.is_fde_admin.is_not(True),
                            USER.c.workspace_id.is_distinct_from(ARCHIVE.c.workspace_id),
                        ),
                    ),
                ),
            )
        )
    )
    if bind.scalar(ownership.limit(1)) is not None:
        raise RuntimeError("文件权限日志的工作空间归属已变化，请核对文件与授权对象归属后重试。")


def upgrade() -> None:
    bind = lock_log()
    archived = sa.inspect(bind).has_table(ARCHIVE_NAME)
    if archived:
        validate_archive(bind)
    with op.batch_alter_table(LOG_NAME) as batch:
        batch.add_column(sa.Column("subject_dept_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(DEPARTMENT_FK, "sys_dept", ["subject_dept_id"], ["id"])
    if archived:
        source = sa.select(*(ARCHIVE.c[name] for name in LOG_COLUMNS))
        archived_field = sa.select(ARCHIVE.c.field).where(ARCHIVE.c.id == LOG.c.id)
        bind.execute(
            LOG.update()
            .where(LOG.c.id.in_(sa.select(ARCHIVE.c.id)))
            .values(field=archived_field.scalar_subquery())
        )
        existing = sa.select(LOG.c.id).where(LOG.c.id == ARCHIVE.c.id).exists()
        bind.execute(LOG.insert().from_select(LOG_COLUMNS, source.where(~existing)))
        restored = sa.select(LOG).where(LOG.c.id.in_(sa.select(ARCHIVE.c.id)))
        if bind.scalar(sa.select(source.except_(restored).exists())):
            raise RuntimeError("文件权限日志恢复核对失败，留存记录仍可用于重试。")
        op.drop_table(ARCHIVE_NAME)


def downgrade() -> None:
    bind = lock_log()
    if sa.inspect(bind).has_table(ARCHIVE_NAME):
        raise RuntimeError("发现尚未恢复的文件权限日志留存表，请核对留存记录后重试。")
    has_history = bind.scalar(sa.select(LOG.c.id).where(NEW_EVENTS).limit(1)) is not None
    if has_history:
        archive_new_events(bind)
    # SQLite 先把完整日志复制入自增表，再移走新版事件，旧版写入会沿用较高的编号。
    table_options = (
        {"sqlite_autoincrement": True} if has_history and bind.dialect.name == "sqlite" else {}
    )
    with op.batch_alter_table(LOG_NAME, table_kwargs=table_options) as batch:
        batch.drop_constraint(DEPARTMENT_FK, type_="foreignkey")
        batch.drop_column("subject_dept_id")
    if has_history:
        bind.execute(LOG.update().where(has_legacy_access(LOG)).values(field="access"))
        bind.execute(LOG.delete().where(NEW_EVENTS))
