"""资料逐页识别、人工复核和正式证据修订。"""

import sqlalchemy as sa

from alembic import op

revision = "0009_scan_review"
down_revision = "0008"
branch_labels = None
depends_on = None


def document_key(*, primary_key: bool = False) -> sa.Column[int]:
    return sa.Column(
        "document_id",
        sa.Integer(),
        sa.ForeignKey("kb_document.id"),
        nullable=False,
        primary_key=primary_key,
    )


def upgrade() -> None:
    op.create_table(
        "kb_recognition_job",
        document_key(primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("force_ocr", sa.Boolean(), nullable=False),
        sa.Column("pages", sa.JSON(), nullable=False),
        sa.Column("error", sa.String(240)),
    )
    op.create_index("ix_kb_recognition_queue", "kb_recognition_job", ["status", "document_id"])
    op.create_table(
        "kb_formal_evidence",
        sa.Column("id", sa.Integer(), primary_key=True),
        document_key(),
        sa.Column("field", sa.String(120), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_kb_formal_evidence_document_field", "kb_formal_evidence", ["document_id", "field"]
    )
    op.create_table(
        "kb_review_fact",
        sa.Column("id", sa.Integer(), primary_key=True),
        document_key(),
        sa.Column("field", sa.String(120), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("manual", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("current_evidence_id", sa.Integer(), sa.ForeignKey("kb_formal_evidence.id")),
        sa.UniqueConstraint("document_id", "field"),
    )
    op.create_table(
        "kb_calibration_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        document_key(),
        sa.Column("operation_id", sa.String(36), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("field", sa.String(120), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_kb_calibration_log_document_id", "kb_calibration_log", ["document_id", "id"]
    )


def downgrade() -> None:
    op.drop_table("kb_calibration_log")
    op.drop_table("kb_review_fact")
    op.drop_table("kb_formal_evidence")
    op.drop_table("kb_recognition_job")
