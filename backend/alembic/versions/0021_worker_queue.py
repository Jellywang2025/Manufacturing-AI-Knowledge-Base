"""建立独立 Worker 租约队列。"""

from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision = "0021_worker_queue"
down_revision = "0020_merge_org_upload"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "worker_lane",
        sa.Column("workspace_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("last_claim", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "worker_task",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("available_at", sa.BigInteger, nullable=False),
        sa.Column("lease_until", sa.BigInteger),
        sa.Column("token", sa.String(32)),
        sa.Column("deadline", sa.BigInteger),
        sa.Column("error", sa.String(2048)),
        sa.Column("result", sa.JSON),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_worker_task_lane", "worker_task", ["workspace_id", "state", "available_at", "id"]
    )
    op.create_index("ix_worker_task_deadline", "worker_task", ["deadline"])
    op.create_table(
        "worker_timer",
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("interval_seconds", sa.Integer, nullable=False),
        sa.Column("next_run_at", sa.BigInteger, nullable=False),
        sa.Column("last_task_id", sa.Integer),
    )
    op.create_table(
        "worker_presence",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
        sa.Column("offline_ocr", sa.Boolean, nullable=False),
    )
    op.create_index("ix_worker_presence_expires_at", "worker_presence", ["expires_at"])
    op.create_table(
        "ingestion_datasource_schedule",
        sa.Column("datasource_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("workspace_id", sa.Integer, nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("sync_encrypted", sa.Text, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("interval_seconds", sa.Integer, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("next_run_at", sa.BigInteger),
        sa.Column("last_task_id", sa.Integer),
        sa.ForeignKeyConstraint(
            ["workspace_id", "datasource_id"],
            ["ingestion_datasource.workspace_id", "ingestion_datasource.id"],
        ),
    )
    op.create_index("ix_ingestion_schedule_due", "ingestion_datasource_schedule", ["next_run_at"])
    op.add_column("kb_recognition_job", sa.Column("worker_task_id", sa.Integer))
    connection = op.get_bind()
    pending = connection.execute(sa.text(
        "SELECT r.document_id, s.workspace_id FROM kb_recognition_job r "
        "JOIN kb_document d ON d.id = r.document_id JOIN kb_space s ON s.id = d.space_id "
        "WHERE r.status IN ('QUEUED', 'PROCESSING') ORDER BY r.document_id"
    )).all()
    lane = sa.table("worker_lane", sa.column("workspace_id"), sa.column("last_claim"))
    task = sa.table(
        "worker_task", sa.column("id"), sa.column("workspace_id"), sa.column("kind"),
        sa.column("payload", sa.JSON), sa.column("state"), sa.column("attempt"),
        sa.column("available_at"),
    )
    if pending:
        connection.execute(lane.insert(), [
            {"workspace_id": workspace, "last_claim": 0}
            for workspace in sorted({row.workspace_id for row in pending})
        ])
    now = int(datetime.now(UTC).timestamp() * 1000)
    for document, workspace in pending:
        task_id = connection.scalar(task.insert().values(
            workspace_id=workspace, kind="recognize", payload={"document_id": document},
            state="QUEUED", attempt=0, available_at=now,
        ).returning(task.c.id))
        connection.execute(sa.text(
            "UPDATE kb_recognition_job SET worker_task_id = :task, status = 'QUEUED' "
            "WHERE document_id = :document"
        ), {"task": task_id, "document": document})


def downgrade() -> None:
    for table in ("worker_task", "ingestion_datasource_schedule", "worker_timer"):
        if op.get_bind().scalar(sa.text(f"SELECT 1 FROM {table} LIMIT 1")) is not None:
            raise RuntimeError("Worker 队列或同步计划已有记录，拒绝破坏性降级")
    op.drop_table("ingestion_datasource_schedule")
    op.drop_table("worker_timer")
    op.drop_table("worker_presence")
    op.drop_column("kb_recognition_job", "worker_task_id")
    op.drop_table("worker_task")
    op.drop_table("worker_lane")
