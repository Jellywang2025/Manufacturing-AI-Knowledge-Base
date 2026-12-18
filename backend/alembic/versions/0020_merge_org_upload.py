"""汇合组织生命周期、资料上传预留与原件归档登记的数据库迁移。"""

revision = "0020_merge_org_upload"
down_revision = ("0018_org_lifecycle", "0019_fde_archive_attempt")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
