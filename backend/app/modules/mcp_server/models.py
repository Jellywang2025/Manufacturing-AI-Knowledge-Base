from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base


class Publication(Base):
    __tablename__ = "mcp_enterprise_publication"

    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), primary_key=True)
    enabled: Mapped[bool]
    confirmed_warnings: Mapped[str | None] = mapped_column(String(64))
