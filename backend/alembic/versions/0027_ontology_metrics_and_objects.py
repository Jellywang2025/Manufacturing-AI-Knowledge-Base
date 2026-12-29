"""新增版本化本体对象、单对象补录与声明式指标裁决。"""

import sqlalchemy as sa

from alembic import op

revision = "0027_ontology_metrics_and_objects"
down_revision = "0026_history_panorama_indexes"
branch_labels = None
depends_on = None

_TABLES = (
    "ontology_object",
    "ontology_object_version",
    "ontology_form_entry",
    "ontology_metric_spec",
    "ontology_metric_card",
    "ontology_metric_version",
    "ontology_metric_snapshot",
)


def upgrade() -> None:
    # 存量交付裁决与已发布快照留在原表，使用原公共接口读取。
    op.create_table(
        "ontology_object",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("department_id", sa.Integer(), sa.ForeignKey("sys_dept.id")),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "code"),
        sa.CheckConstraint("version >= 1"),
    )
    op.create_index("ix_ontology_object_workspace_active", "ontology_object", ["workspace_id", "active", "id"])
    op.create_table(
        "ontology_object_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("object_id", sa.Integer(), sa.ForeignKey("ontology_object.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("object_id", "version"),
        sa.CheckConstraint("version >= 1"),
    )
    op.create_table(
        "ontology_form_entry",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("object_id", sa.Integer(), nullable=False),
        sa.Column("object_version", sa.Integer(), nullable=False),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ("object_id", "object_version"), ("ontology_object_version.object_id", "ontology_object_version.version"),
        ),
    )
    op.create_index("ix_ontology_form_entry_history", "ontology_form_entry", ["object_id", "created_at", "id"])
    op.create_table(
        "ontology_metric_spec",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "code", "version"),
        sa.UniqueConstraint("workspace_id", "id"),
        sa.CheckConstraint("version >= 1"),
    )
    op.create_table(
        "ontology_metric_card",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("spec_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("mapping_version_id", sa.Integer(), sa.ForeignKey("ontology_mapping_version.id")),
        sa.Column("batch_id", sa.Integer(), sa.ForeignKey("ingestion_batch.id")),
        sa.Column("positions", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ("workspace_id", "spec_id"), ("ontology_metric_spec.workspace_id", "ontology_metric_spec.id"),
        ),
        sa.CheckConstraint("batch_id IS NULL OR mapping_version_id IS NOT NULL"),
    )
    op.create_index(
        "ix_ontology_metric_card_workspace_active", "ontology_metric_card", ["workspace_id", "active", "id"],
    )
    op.create_table(
        "ontology_metric_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("card_id", sa.Integer(), sa.ForeignKey("ontology_metric_card.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("candidate", sa.String(64), nullable=False),
        sa.Column("previous_candidate", sa.String(64)),
        sa.Column("effective_on", sa.Date(), nullable=False),
        sa.Column("confirmed_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("confirmed_by_name", sa.String(80), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("card_id", "id"),
        sa.UniqueConstraint("card_id", "version"),
        sa.CheckConstraint("version >= 1"),
    )
    op.create_index(
        "ix_ontology_metric_version_effective", "ontology_metric_version", ["card_id", "effective_on", "version"],
    )
    op.create_table(
        "ontology_metric_snapshot",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("card_id", sa.Integer(), nullable=False),
        sa.Column("version_id", sa.Integer(), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("result_key", sa.String(40), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ("card_id", "version_id"), ("ontology_metric_version.card_id", "ontology_metric_version.id"),
        ),
        sa.UniqueConstraint("card_id", "business_date", "result_key"),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.exec_driver_sql(f"LOCK TABLE {', '.join(_TABLES)} IN ACCESS EXCLUSIVE MODE")
    for table in _TABLES:
        if db.scalar(sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)) is not None:
            raise RuntimeError("数据库中已有本体对象或指标历史，降级会丢失业务记录。")
    for table in reversed(_TABLES):
        op.drop_table(table)
