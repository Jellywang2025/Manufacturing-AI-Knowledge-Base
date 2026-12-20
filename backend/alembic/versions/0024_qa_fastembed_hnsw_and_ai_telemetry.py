"""异步问答索引、问答会话、模型观测及精确 Web 登出。"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import TSVECTOR

from alembic import op
from app.infra.pgvector import extension_schema, quoted_schema, vector_schema

revision = "0024_qa_fastembed_hnsw_and_ai_telemetry"
down_revision = "0023_kb_office_lifecycle_and_ocr_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    postgres = connection.dialect.name == "postgresql"
    op.add_column("kb_qa_embedding", sa.Column("terms", sa.Text()))
    op.add_column("kb_qa_embedding", sa.Column("sources", sa.JSON()))
    if postgres:
        op.add_column(
            "kb_qa_embedding",
            sa.Column(
                "terms_fts", TSVECTOR(), sa.Computed("to_tsvector('simple', terms)", persisted=True)
            ),
        )
        vector = quoted_schema(vector_schema(connection))
        op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        trgm = quoted_schema(extension_schema(connection, "pg_trgm"))
        op.execute(
            f"CREATE INDEX ix_kb_qa_hnsw_512 ON kb_qa_embedding USING hnsw "
            f"((CAST(vector AS {vector}.vector(512))) {vector}.vector_cosine_ops) "
            "WHERE dimensions = 512"
        )
        op.create_index("ix_kb_qa_fts", "kb_qa_embedding", ["terms_fts"], postgresql_using="gin")
        op.execute(
            f"CREATE INDEX ix_kb_qa_trgm ON kb_qa_embedding USING gin (terms {trgm}.gin_trgm_ops)"
        )
    op.create_table(
        "kb_qa_indexed_document",
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), primary_key=True),
        sa.Column("recognition_id", sa.Integer(), nullable=False),
        sa.Column("document_version", sa.String(120), nullable=False),
        sa.Column("fact_revision", sa.BigInteger(), nullable=False),
        sa.Column("model_revision", sa.String(64), nullable=False),
    )
    if postgres:
        op.add_column("kb_qa_question", sa.Column("parent_question_id", sa.Integer()))
        op.create_foreign_key(
            "fk_kb_qa_question_parent",
            "kb_qa_question",
            "kb_qa_question",
            ["parent_question_id"],
            ["id"],
        )
    else:
        op.execute(
            "ALTER TABLE kb_qa_question ADD COLUMN parent_question_id INTEGER REFERENCES kb_qa_question(id)"
        )
    op.create_table(
        "kb_qa_question_basis",
        sa.Column(
            "question_id", sa.Integer(), sa.ForeignKey("kb_qa_question.id"), primary_key=True
        ),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("kb_document.id"), primary_key=True),
        sa.Column("recognition_id", sa.Integer(), nullable=False),
        sa.Column("document_version", sa.String(120), nullable=False),
        sa.Column("fact_revision", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "sys_web_session_revocation",
        sa.Column("identifier", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_sys_web_session_revocation_expires_at", "sys_web_session_revocation", ["expires_at"]
    )
    op.create_table(
        "ai_model_invocation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("model_name", sa.String(160), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("usage", sa.JSON()),
        sa.Column("error_code", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    bind = op.get_bind()
    retained = ("kb_qa_question_basis", "sys_web_session_revocation", "ai_model_invocation")
    if bind.dialect.name == "postgresql":
        op.execute(f"LOCK TABLE {', '.join(retained)} IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        op.execute("UPDATE kb_qa_question SET answer = answer WHERE 0")
    if any(bind.scalar(sa.select(1).select_from(sa.table(name)).limit(1)) for name in retained):
        raise RuntimeError("问答授权依据、会话撤销与模型观测已有记录，不能降级丢失状态。")
    for table in retained:
        op.drop_table(table)
    if bind.dialect.name == "postgresql":
        op.drop_constraint("fk_kb_qa_question_parent", "kb_qa_question", type_="foreignkey")
    op.drop_column("kb_qa_question", "parent_question_id")
    op.drop_table("kb_qa_indexed_document")
    if bind.dialect.name == "postgresql":
        for index in ("ix_kb_qa_trgm", "ix_kb_qa_fts", "ix_kb_qa_hnsw_512"):
            op.drop_index(index, table_name="kb_qa_embedding")
        op.drop_column("kb_qa_embedding", "terms_fts")
    op.drop_column("kb_qa_embedding", "terms")
    op.drop_column("kb_qa_embedding", "sources")
