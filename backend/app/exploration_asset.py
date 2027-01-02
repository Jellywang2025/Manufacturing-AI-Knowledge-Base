"""查证资产与共享指导书之间的持久关联。读写两侧共用同一个表映射。"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Select,
    String,
    UniqueConstraint,
    and_,
    func,
    or_,
    select,
)
from sqlalchemy.orm import Mapped, Session, column_property, declared_attr, mapped_column

from app.infra.db import Base
from app.modules.knowledge.qa_index import source_versions
from app.modules.knowledge.qa_models import ContractLink
from app.spec07_ports import JsonObject


class DocumentPurpose(Base):
    __tablename__ = "exploration_document_purpose"

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"), unique=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    purpose: Mapped[str] = mapped_column(String(12))
    document_version: Mapped[str] = mapped_column(String(120))
    recognition_id: Mapped[int]
    fact_revision: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExplorationSource(Base):
    """另存时的依据，不随用途登记和原件更新而改写。"""
    __tablename__ = "exploration_source"
    __table_args__ = (UniqueConstraint("asset_id", "document_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("exploration_asset.id"))
    document_id: Mapped[int] = mapped_column(ForeignKey("kb_document.id"))
    purpose_id: Mapped[int] = mapped_column(ForeignKey("exploration_document_purpose.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    document_version: Mapped[str] = mapped_column(String(120))
    recognition_id: Mapped[int]
    fact_revision: Mapped[int] = mapped_column(BigInteger)


def general_documents() -> Select[tuple[DocumentPurpose]]:
    versions = source_versions().subquery()
    current = versions.c
    return (
        select(DocumentPurpose)
        .join(versions, current.document_id == DocumentPurpose.document_id)
        .outerjoin(ContractLink, ContractLink.document_id == DocumentPurpose.document_id)
        .where(
            DocumentPurpose.purpose == "general", ContractLink.document_id.is_(None),
            current.workspace_id == DocumentPurpose.workspace_id,
            current.document_version == DocumentPurpose.document_version,
            current.recognition_id == DocumentPurpose.recognition_id,
            current.fact_revision == DocumentPurpose.fact_revision,
        )
    )


def general_proofs(db: Session, workspace: int, documents: set[int]) -> dict[int, tuple[int, int]]:
    if not documents:
        return {}
    query = general_documents().where(
        DocumentPurpose.workspace_id == workspace, DocumentPurpose.document_id.in_(documents),
    ).execution_options(populate_existing=True)
    return {item.document_id: (item.id, item.actor_id) for item in db.scalars(query)}


class ExplorationAsset(Base):
    __tablename__ = "exploration_asset"
    __table_args__ = (
        Index("ix_exploration_asset_page", "workspace_id", "actor_id", "updated_at", "id"),
        Index("ix_exploration_asset_status", "workspace_id", "actor_id", "status", "updated_at", "id"),
        Index("ix_exploration_monitor_due", "kind", "status", "next_run_at", "id"),
        Index("ix_exploration_monitor_origin", "originating_session_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    guide_id: Mapped[int | None] = mapped_column(ForeignKey("rule_asset.id"))
    kind: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    version: Mapped[int]
    path: Mapped[JsonObject] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_status: Mapped[str | None] = mapped_column(String(16))
    originating_session_id: Mapped[str | None] = mapped_column(String(64))
    save_key: Mapped[str | None] = mapped_column(String(64), unique=True)

    @declared_attr
    def deferred(cls) -> Mapped[bool]:
        return cls._deferred_projection()

    @classmethod
    def _deferred_projection(cls) -> Mapped[bool]:
        # Route 最多六步。兼顾早期未留来源的文档路径，原生指导书不经过此映射。
        documents = or_(*(func.coalesce(cls.path[("route", "tools", i)].as_string(), "") == "documents"
                          for i in range(6)))
        current = general_documents().subquery()
        source = ExplorationSource
        verified = (
            select(func.count(source.id)).join(current, and_(
                current.c.id == source.purpose_id, current.c.document_id == source.document_id,
                current.c.actor_id == source.actor_id,
                current.c.document_version == source.document_version,
                current.c.recognition_id == source.recognition_id,
                current.c.fact_revision == source.fact_revision,
            )).where(source.asset_id == cls.id, current.c.workspace_id == cls.workspace_id)
            .correlate_except(source, current).scalar_subquery()
        )
        count = func.coalesce(cls.path["source_count"].as_integer(), 0)
        return column_property(or_(
            cls.path["confirmation"].as_string().is_not(None),
            and_(documents, or_(count <= 0, verified != count)),
        ))
