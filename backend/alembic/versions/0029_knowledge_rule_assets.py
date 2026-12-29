"""规则、指导书、激活历史与本单特批。"""

import sqlalchemy as sa

from alembic import op

revision = "0029_knowledge_rule_assets"
down_revision = "0028_otc_commitments_and_claims"
branch_labels = None
depends_on = None

_TABLES = ("rule_asset", "rule_asset_version", "rule_asset_event", "rule_order_exception")


def identity() -> sa.Column:
    return sa.Column("id", sa.Integer(), primary_key=True)


def link(name: str, target: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey(f"{target}.id"), nullable=nullable)


def string(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.String(), nullable=nullable)


def stamp(name: str = "created_at", *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def number(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.Integer(), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "rule_asset", identity(), link("workspace_id", "sys_workspace"),
        string("kind"), string("object_type"), string("source"), string("title"), string("summary"),
        string("status"), number("version"), number("active_version", nullable=True),
        stamp(), stamp("updated_at"), stamp("activated_at", nullable=True),
    )
    op.create_index("ix_rule_asset_page", "rule_asset", ["workspace_id", "kind", "updated_at", "id"])
    op.create_index("ix_rule_asset_status", "rule_asset", ["workspace_id", "kind", "status", "updated_at", "id"])
    op.create_index("ix_rule_asset_pending", "rule_asset", ["workspace_id", "status", "updated_at", "id"])
    op.create_index(
        "ix_rule_asset_evaluate", "rule_asset", ["workspace_id", "kind", "object_type", "source", "active_version"],
    )
    op.create_table(
        "rule_asset_version", identity(), link("asset_id", "rule_asset"), link("workspace_id", "sys_workspace"),
        string("kind"), number("version"), string("title"), string("summary"),
        sa.Column("content", sa.JSON(), nullable=False), link("actor_id", "sys_user"), stamp(),
        sa.UniqueConstraint("asset_id", "version"),
    )
    op.create_index(
        "ix_rule_version_space_page", "rule_asset_version", ["workspace_id", "kind", "created_at", "id"],
    )
    op.create_index("ix_rule_version_asset_page", "rule_asset_version", ["asset_id", "created_at", "id"])
    op.create_table(
        "rule_asset_event", identity(), link("asset_id", "rule_asset"), link("workspace_id", "sys_workspace"),
        string("kind"), number("version"), string("title"), string("action"), string("status"),
        string("reason", nullable=True), link("actor_id", "sys_user"), stamp(),
    )
    op.create_index("ix_rule_event_asset_page", "rule_asset_event", ["asset_id", "created_at", "id"])
    op.create_index("ix_rule_event_version", "rule_asset_event", ["asset_id", "action", "version"])
    op.create_index("ix_rule_event_effective", "rule_asset_event", ["asset_id", "action", "created_at", "id"])
    op.create_index("ix_rule_event_space_page", "rule_asset_event", ["workspace_id", "kind", "created_at", "id"])
    op.create_index("ix_rule_event_space_status", "rule_asset_event", ["workspace_id", "status", "created_at", "id"])
    op.create_table(
        "rule_order_exception", identity(), link("workspace_id", "sys_workspace"),
        number("proposal_id"), string("risk"), string("object_id"), string("fact_version"),
        sa.Column("expires_on", sa.Date(), nullable=False), string("reason", nullable=True),
        link("actor_id", "sys_user"), stamp(), link("proposed_asset_id", "rule_asset", nullable=True),
        stamp("revoked_at", nullable=True), link("revoked_by", "sys_user", nullable=True),
        sa.UniqueConstraint("workspace_id", "proposal_id"),
    )
    op.create_index(
        "ix_rule_exception_evaluate", "rule_order_exception", ["workspace_id", "risk", "object_id", "expires_on"],
    )
    op.create_index("ix_rule_exception_page", "rule_order_exception", ["workspace_id", "created_at", "id"])
    op.create_index(
        "ix_rule_exception_risk_page", "rule_order_exception", ["workspace_id", "risk", "created_at", "id"],
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.exec_driver_sql(f"LOCK TABLE {', '.join(_TABLES)} IN ACCESS EXCLUSIVE MODE")
    for table in _TABLES:
        if db.scalar(sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)) is not None:
            raise RuntimeError("数据库中已有规则、指导书或特批记录，降级会丢失业务数据。")
    for table in reversed(_TABLES):
        op.drop_table(table)
