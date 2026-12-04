"""创建企业资料空间、原件记录、显式授权和权限日志。"""

import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "kb_space",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("sys_workspace.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.UniqueConstraint("workspace_id", "name"),
    )
    op.create_table(
        "kb_space_member",
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("kb_space.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), primary_key=True),
    )
    op.create_index("ix_kb_space_member_user_id", "kb_space_member", ["user_id"])
    op.create_table(
        "kb_document",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("kb_space.id"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("object_key", sa.String(80), nullable=False, unique=True),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("uploaded_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.String(120)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("scope_type", sa.String(16), nullable=False),
        sa.Column("allow_download", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_kb_document_space_id", "kb_document", ["space_id"])
    op.create_table(
        "kb_pending_upload",
        sa.Column("object_key", sa.String(80), primary_key=True),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("kb_space.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_kb_pending_upload_space_time", "kb_pending_upload", ["space_id", "created_at"]
    )
    op.create_table(
        "kb_document_acl",
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id"), primary_key=True),
        sa.Column("access", sa.String(16), nullable=False),
    )
    op.create_table(
        "kb_document_department",
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), primary_key=True),
        sa.Column("dept_id", sa.Integer(), sa.ForeignKey("sys_dept.id"), primary_key=True),
        sa.Column("include_children", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "kb_permission_log",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("subject_user_id", sa.Integer(), sa.ForeignKey("sys_user.id")),
        sa.Column("field", sa.String(32), nullable=False),
        sa.Column("old_access", sa.String(16)),
        sa.Column("new_access", sa.String(16)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_kb_permission_log_document_id_id", "kb_permission_log", ["document_id", "id"]
    )


def downgrade() -> None:
    op.drop_table("kb_permission_log")
    op.drop_table("kb_document_department")
    op.drop_table("kb_document_acl")
    op.drop_table("kb_pending_upload")
    op.drop_table("kb_document")
    op.drop_table("kb_space_member")
    op.drop_table("kb_space")
