"""办公平台组织、白名单身份、原卡投递与历史评测。"""

import sqlalchemy as sa

from alembic import op

revision = "0031_im_identity_and_replay"
down_revision = "0030_harness_outbox"
branch_labels = None
depends_on = None

_TABLES = (
    "im_config",
    "im_department",
    "im_employee",
    "im_history",
    "im_card",
    "im_denied_click",
    "im_oauth_state",
    "im_receipt",
    "im_form_grant",
)


def upgrade() -> None:
    op.create_table(
        "im_config",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("tenant_id", sa.String(length=120), nullable=False),
        sa.Column("app_id", sa.String(length=120), nullable=False),
        sa.Column("redirect_uri", sa.String(length=400), nullable=False),
        sa.Column("secrets", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("directory_revision", sa.Integer(), nullable=False),
        sa.Column("template_id", sa.String(length=120), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sync_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "provider"),
    )
    op.create_table(
        "im_department",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("directory_revision", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=False),
        sa.Column("parent_id", sa.String(length=128), nullable=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("available", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["im_config.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("config_id", "directory_revision", "external_id"),
    )
    op.create_table(
        "im_employee",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("directory_revision", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("department_ids", sa.JSON(), nullable=False),
        sa.Column("available", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("dept_id", sa.Integer(), nullable=True),
        sa.Column("role_ids", sa.JSON(), nullable=False),
        sa.Column("data_scope", sa.String(length=24), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["im_config.id"],
        ),
        sa.ForeignKeyConstraint(
            ["dept_id"],
            ["sys_dept.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["sys_user.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("config_id", "directory_revision", "external_id"),
        sa.UniqueConstraint("config_id", "directory_revision", "user_id"),
    )
    op.create_index(op.f("ix_im_employee_user_id"), "im_employee", ["user_id"], unique=False)
    op.create_table(
        "im_history",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=True),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["im_config.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_im_history_workspace_time",
        "im_history",
        ["workspace_id", "created_at", "id"],
        unique=False,
    )
    op.create_table(
        "im_card",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("config_revision", sa.Integer(), nullable=False),
        sa.Column("employee_id", sa.Integer(), nullable=False),
        sa.Column("binding_revision", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("proposal_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("fact_version", sa.String(length=120), nullable=False),
        sa.Column("actions", sa.JSON(), nullable=False),
        sa.Column("reference", sa.String(length=160), nullable=False),
        sa.Column("handle", sa.String(length=64), nullable=False),
        sa.Column("remote_id", sa.String(length=160), nullable=True),
        sa.Column("replaces_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("send_claim", sa.String(length=36), nullable=True),
        sa.Column("claim_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("send_credential", sa.Text(), nullable=True),
        sa.Column("credential_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("form_code_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["replaces_id"], ["im_card.id"]),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["im_config.id"],
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["im_employee.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["sys_user.id"],
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["sys_workspace.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("config_id", "proposal_id", "user_id", "version"),
        sa.UniqueConstraint("config_id", "remote_id"),
        sa.UniqueConstraint("handle"),
    )
    op.create_index(
        "ix_im_card_workspace_status", "im_card", ["workspace_id", "status", "id"], unique=False
    )
    op.create_table(
        "im_denied_click",
        sa.Column("card_id", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(["card_id"], ["im_card.id"]),
        sa.PrimaryKeyConstraint("card_id", "request_key"),
    )
    op.create_table(
        "im_oauth_state",
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("browser_digest", sa.String(length=64), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("card_id", sa.Integer(), nullable=True),
        sa.Column("purpose", sa.String(length=16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["card_id"],
            ["im_card.id"],
        ),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["im_config.id"],
        ),
        sa.PrimaryKeyConstraint("digest"),
    )
    op.create_index(
        op.f("ix_im_oauth_state_expires_at"), "im_oauth_state", ["expires_at"], unique=False
    )
    op.create_table(
        "im_receipt",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("config_id", sa.Integer(), nullable=False),
        sa.Column("card_id", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(length=128), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("credential", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reopen_action", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["card_id"],
            ["im_card.id"],
        ),
        sa.ForeignKeyConstraint(
            ["config_id"],
            ["im_config.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("card_id"),
        sa.UniqueConstraint("config_id", "request_key"),
    )
    op.create_table(
        "im_form_grant",
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("card_id", sa.Integer(), nullable=False),
        sa.Column("auth_version", sa.Integer(), nullable=False),
        sa.Column("binding_revision", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("receipt_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["card_id"],
            ["im_card.id"],
        ),
        sa.ForeignKeyConstraint(
            ["receipt_id"],
            ["im_receipt.id"],
        ),
        sa.PrimaryKeyConstraint("digest"),
    )
    op.create_index(op.f("ix_im_form_grant_card_id"), "im_form_grant", ["card_id"], unique=False)
    op.create_index(
        op.f("ix_im_form_grant_expires_at"), "im_form_grant", ["expires_at"], unique=False
    )
    # ### end Alembic commands ###


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.exec_driver_sql(f"LOCK TABLE {', '.join(_TABLES)} IN ACCESS EXCLUSIVE MODE")
    for table in _TABLES:
        if db.scalar(sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)) is not None:
            raise RuntimeError("数据库中已有办公平台身份、投递或历史记录，降级会丢失数据。")
    for table in reversed(_TABLES):
        op.drop_table(table)
