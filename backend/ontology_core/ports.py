from collections.abc import Collection, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from pydantic import BaseModel, Field

from ontology_core.schema import SourceRef


class MappingHandoff(BaseModel):
    previous_version_id: int | None = None
    completed_batch_ids: list[int] = Field(default_factory=list)


@dataclass(frozen=True)
class MappingView:
    id: int
    workspace_id: int
    created_by: int
    created_at: datetime
    public_draft: dict[str, object]
    contract_history: MappingHandoff | None


@dataclass(frozen=True)
class EffectiveRuling[MethodCode: str]:
    id: int
    method: MethodCode


@dataclass(frozen=True)
class OwnerRef:
    id: int
    username: str


@dataclass(frozen=True)
class DepartmentRef:
    id: int
    name: str


class BoundSources(Protocol):
    """映射校验所需的列和事实读取。宿主管理批次和行的存储。"""

    def columns(self, source: SourceRef) -> set[str]: ...

    def rows(self, source: SourceRef, columns: Sequence[str]) -> Iterator[tuple[object, ...]]: ...


class DataCatalogPort[Catalog, MethodCode: str, History](Protocol):
    def active_mapping(self, workspace_id: int) -> MappingView | None: ...

    def prior_mappings(self, workspace_id: int, before_id: int) -> Sequence[MappingView]: ...

    def effective_ruling(
        self, workspace_id: int, mapping_id: int, as_of: date,
    ) -> EffectiveRuling[MethodCode] | None: ...

    def lock_ruling_cards(self, workspace_id: int, mapping_id: int) -> None: ...

    def history_projection(self, workspace_id: int) -> History: ...

    def open(
        self, workspace_id: int, source_tables: Collection[str] | None,
    ) -> AbstractContextManager[Catalog]: ...


class IdentityDirectoryPort(Protocol):
    def eligible_owners(self, workspace_id: int, user_id: int | None) -> Sequence[OwnerRef]: ...

    def eligible_departments(
        self, workspace_id: int, department_ids: Collection[int] | None,
    ) -> Sequence[DepartmentRef]: ...
