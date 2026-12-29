from datetime import datetime
from typing import Literal

from sqlalchemy import JSON, DateTime, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.system.models import utc_now
from ontology_core.ports import MappingHandoff

CONTRACT_HISTORY = "_contract_history"


class ContractVersionHistory(MappingHandoff):
    rule: Literal["projection_v1"] = "projection_v1"


class MappingVersion(Base):
    __tablename__ = "ontology_mapping_version"

    id: Mapped[int] = mapped_column(primary_key=True)
    workspace_id: Mapped[int] = mapped_column(ForeignKey("sys_workspace.id"), index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("sys_user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    draft: Mapped[dict[str, object]] = mapped_column(JSON)
    yaml: Mapped[str] = mapped_column(Text)

    @property
    def public_draft(self) -> dict[str, object]:
        return {key: value for key, value in self.draft.items() if key != CONTRACT_HISTORY}

    @property
    def contract_history(self) -> ContractVersionHistory | None:
        history = self.draft.get(CONTRACT_HISTORY)
        return ContractVersionHistory.model_validate(history) if history is not None else None
