"""建立 FDE 核对项及隔离过程档案"""

import sqlalchemy as sa

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fde_checklist_item",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("stage_code", sa.String(24), nullable=False),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("guide", sa.Text(), nullable=False),
        sa.Column("tool_path", sa.String(80)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("completed_by", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("deletion_pending", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("workspace_id", "id"),
        sqlite_autoincrement=True,
    )
    op.create_table(
        "fde_archive_note",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["workspace_id", "item_id"],
            ["fde_checklist_item.workspace_id", "fde_checklist_item.id"],
            ondelete="CASCADE",
        ),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_fde_archive_note_workspace_item", "fde_archive_note", ["workspace_id", "item_id"]
    )
    op.create_table(
        "fde_archive_attachment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(127), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("object_id", sa.String(32), nullable=False, unique=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deletion_pending", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id", "item_id"],
            ["fde_checklist_item.workspace_id", "fde_checklist_item.id"],
            ondelete="CASCADE",
        ),
        sqlite_autoincrement=True,
    )
    op.create_index(
        "ix_fde_archive_attachment_workspace_item",
        "fde_archive_attachment",
        ["workspace_id", "item_id"],
    )


def downgrade() -> None:
    op.drop_table("fde_archive_attachment")
    op.drop_table("fde_archive_note")
    op.drop_table("fde_checklist_item")
