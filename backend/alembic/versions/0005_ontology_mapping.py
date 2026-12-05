"""保存工作空间的对象与表映射生效快照。"""

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ontology_mapping_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("draft", sa.JSON(), nullable=False),
        sa.Column("yaml", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_ontology_mapping_version_workspace_id", "ontology_mapping_version", ["workspace_id"]
    )


def downgrade() -> None:
    op.drop_table("ontology_mapping_version")
