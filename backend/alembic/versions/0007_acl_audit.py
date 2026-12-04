"""为文件权限日志增加部门授权对象。"""

import sqlalchemy as sa

from alembic import op

revision = "0007_acl_audit"
down_revision = "0006"
branch_labels = None
depends_on = None

DEPARTMENT_FK = "fk_kb_permission_log_subject_dept_id"


def upgrade() -> None:
    with op.batch_alter_table("kb_permission_log") as batch:
        batch.add_column(sa.Column("subject_dept_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(DEPARTMENT_FK, "sys_dept", ["subject_dept_id"], ["id"])


def downgrade() -> None:
    # 旧版日志界面无法解释部门配置事件，只移除本次新增的事件类型。
    op.execute(sa.text("DELETE FROM kb_permission_log WHERE field = 'department'"))
    with op.batch_alter_table("kb_permission_log") as batch:
        batch.drop_constraint(DEPARTMENT_FK, type_="foreignkey")
        batch.drop_column("subject_dept_id")
