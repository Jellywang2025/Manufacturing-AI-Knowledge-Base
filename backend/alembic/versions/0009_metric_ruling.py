"""登记指标口径裁决卡、不可变版本与历史结果。"""

import sqlalchemy as sa

from alembic import op

revision = "0009_metric_ruling"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ontology_ruling_card",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("owner_name", sa.String(80), nullable=False),
        sa.Column(
            "mapping_version_id",
            sa.Integer(),
            sa.ForeignKey("ontology_mapping_version.id"),
            nullable=False,
        ),
        sa.Column("batch_id", sa.Integer(), sa.ForeignKey("ingestion_batch.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("provenance", sa.JSON(), nullable=False),
        sa.Column("comparison", sa.JSON(), nullable=False),
        sa.UniqueConstraint("workspace_id", "request_fingerprint"),
    )
    op.create_table(
        "ontology_ruling_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "card_id", sa.Integer(), sa.ForeignKey("ontology_ruling_card.id"), nullable=False
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("method", sa.String(24), nullable=False),
        sa.Column("definition", sa.String(120), nullable=False),
        sa.Column("old_definition", sa.String(120)),
        sa.Column("effective_on", sa.Date(), nullable=False),
        sa.Column("confirmed_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("confirmed_by_name", sa.String(80), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("card_id", "id"),
        sa.UniqueConstraint("card_id", "version"),
        sa.UniqueConstraint("card_id", "effective_on"),
    )
    op.create_table(
        "ontology_ruling_snapshot",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("card_id", sa.Integer(), nullable=False),
        sa.Column("version_id", sa.Integer(), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("result_key", sa.String(32), nullable=False),
        sa.Column("method", sa.String(24), nullable=False),
        sa.Column("definition", sa.String(120), nullable=False),
        sa.Column("value", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ("card_id", "version_id"),
            ("ontology_ruling_version.card_id", "ontology_ruling_version.id"),
        ),
        sa.UniqueConstraint("card_id", "business_date", "result_key"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql("LOCK TABLE ontology_ruling_card IN ACCESS EXCLUSIVE MODE")
    if bind.scalar(sa.text("SELECT 1 FROM ontology_ruling_card LIMIT 1")) is not None:
        raise RuntimeError("数据库中已有口径裁决历史，降级会丢失业务记录。")
    op.drop_table("ontology_ruling_snapshot")
    op.drop_table("ontology_ruling_version")
    op.drop_table("ontology_ruling_card")
