"""扩展 Office MIME 类型，记录文档换版、删除与页级 OCR 进度。"""

import sqlalchemy as sa

from alembic import op

revision = "0023_kb_office_lifecycle_and_ocr_progress"
down_revision = "0021_worker_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if down_revision == "0021_worker_queue":
            op.execute("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64)")
        op.alter_column("kb_document", "media_type", existing_type=sa.String(32), type_=sa.String(128))
        op.add_column("kb_document", sa.Column(
            "superseded_by_id", sa.Integer,
            sa.ForeignKey("kb_document.id", name="fk_kb_document_superseded_by_id"),
        ))
    else:
        # SQLite 不限制 VARCHAR 的字节数。保留原表，避免重建引发历史外键删除检查。
        op.execute(
            "ALTER TABLE kb_document ADD COLUMN superseded_by_id INTEGER REFERENCES kb_document(id)"
        )
    op.add_column("kb_document", sa.Column("deleted_at", sa.DateTime(timezone=True)))
    op.add_column("kb_document", sa.Column("superseded_from_status", sa.String(16)))
    for name in (
        "progress_attempt", "current_page", "total_pages", "critical_pending", "noncritical_released",
    ):
        op.add_column(
            "kb_recognition_job", sa.Column(name, sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.text(
        "SELECT 1 FROM kb_document WHERE deleted_at IS NOT NULL OR superseded_by_id IS NOT NULL "
        "OR length(media_type) > 32 OR media_type IN ('text/plain', 'text/markdown') LIMIT 1"
    )) is not None:
        raise RuntimeError("已有 Office 文档或生命周期记录，拒绝破坏性降级")
    for name in (
        "noncritical_released", "critical_pending", "total_pages", "current_page", "progress_attempt",
    ):
        op.drop_column("kb_recognition_job", name)
    op.drop_column("kb_document", "superseded_from_status")
    op.drop_column("kb_document", "deleted_at")
    op.drop_column("kb_document", "superseded_by_id")
    if connection.dialect.name == "postgresql":
        op.alter_column("kb_document", "media_type", existing_type=sa.String(128), type_=sa.String(32))
