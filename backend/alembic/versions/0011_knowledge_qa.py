"""知识问答证据、合同人工关联与实施附件转存回执。"""

import sqlalchemy as sa

from alembic import op
from app.infra.pgvector import Vector, vector_schema

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = None
    if op.get_context().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        schema = vector_schema(op.get_bind())
    op.create_table(
        "kb_qa_embedding",
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("vector", Vector(schema).with_variant(sa.Text(), "sqlite"), nullable=False),
    )
    op.create_table(
        "kb_qa_question",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("kb_space.id"), nullable=False),
        sa.Column("asked_by", sa.Integer(), sa.ForeignKey("sys_user.id"), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kb_qa_history", "kb_qa_question", ["space_id", "asked_by", "id"])
    op.create_table(
        "kb_qa_citation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("question_id", sa.Integer(), sa.ForeignKey("kb_qa_question.id"), nullable=False),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), nullable=False),
        sa.Column("evidence_id", sa.Integer(), sa.ForeignKey("kb_formal_evidence.id")),
        sa.Column("page_no", sa.Integer(), nullable=False),
        sa.Column("bbox", sa.JSON(), nullable=False),
        sa.Column("excerpt", sa.Text(), nullable=False),
    )
    op.create_index("ix_kb_qa_citation_question", "kb_qa_citation", ["question_id", "id"])
    op.create_table(
        "kb_contract_link",
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), primary_key=True),
        sa.Column("record_id", sa.String(720), nullable=False),
    )
    op.create_table(
        "kb_attachment_transfer",
        sa.Column("attachment_id", sa.Integer(), primary_key=True),
        sa.Column("space_id", sa.Integer(), sa.ForeignKey("kb_space.id"), primary_key=True),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), nullable=False),
        sa.Column("settings_digest", sa.String(64), nullable=False),
        sa.UniqueConstraint("document_id"),
    )


def downgrade() -> None:
    protected = ("kb_qa_citation", "kb_qa_question", "kb_contract_link", "kb_attachment_transfer")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
            raise RuntimeError("问答和业务原件降级必须使用 PostgreSQL 读已提交事务。")
        bind.exec_driver_sql(f"LOCK TABLE {', '.join(protected)} IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        bind.exec_driver_sql("UPDATE kb_qa_question SET answer = answer WHERE 0")
    if any(
        bind.scalar(sa.select(1).select_from(sa.table(name)).limit(1)) is not None
        for name in protected
    ):
        raise RuntimeError("数据库中已有问答、合同关联或转存记录，降级会丢失业务记录。")
    op.drop_table("kb_attachment_transfer")
    op.drop_table("kb_contract_link")
    op.drop_index("ix_kb_qa_citation_question", table_name="kb_qa_citation")
    op.drop_table("kb_qa_citation")
    op.drop_index("ix_kb_qa_history", table_name="kb_qa_question")
    op.drop_table("kb_qa_question")
    op.drop_table("kb_qa_embedding")
    # 向量扩展可能已供同库的其他业务使用。
