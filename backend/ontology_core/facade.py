from collections.abc import Collection, Sequence
from contextlib import AbstractContextManager
from datetime import date

from ontology_core.ports import (
    DataCatalogPort,
    DepartmentRef,
    EffectiveRuling,
    IdentityDirectoryPort,
    MappingView,
    OwnerRef,
)


class OntologyQueryFacade[Catalog, MethodCode: str, History]:
    """每个实例绑定一个已授权工作空间，端口共享调用方的事务。"""

    def __init__(
        self, workspace_id: int, catalog: DataCatalogPort[Catalog, MethodCode, History],
        directory: IdentityDirectoryPort,
    ) -> None:
        self._workspace_id = workspace_id
        self._catalog = catalog
        self._directory = directory

    def active_mapping(self) -> MappingView | None:
        return self._catalog.active_mapping(self._workspace_id)

    def mapping_timeline(self, current: MappingView) -> list[MappingView]:
        if current.workspace_id != self._workspace_id:
            raise ValueError("映射不属于当前工作空间")
        return [*self._catalog.prior_mappings(self._workspace_id, current.id), current]

    def open_catalog(
        self, *, source_tables: Collection[str] | None = None,
    ) -> AbstractContextManager[Catalog]:
        return self._catalog.open(self._workspace_id, source_tables)

    def effective_ruling(self, mapping_id: int, as_of: date) -> EffectiveRuling[MethodCode] | None:
        return self._catalog.effective_ruling(self._workspace_id, mapping_id, as_of)

    def lock_ruling_cards(self, mapping_id: int) -> None:
        self._catalog.lock_ruling_cards(self._workspace_id, mapping_id)

    def history_projection(self) -> History:
        return self._catalog.history_projection(self._workspace_id)

    def eligible_owners(self, user_id: int | None = None) -> Sequence[OwnerRef]:
        return self._directory.eligible_owners(self._workspace_id, user_id)

    def eligible_departments(
        self, department_ids: Collection[int] | None = None,
    ) -> Sequence[DepartmentRef]:
        return self._directory.eligible_departments(self._workspace_id, department_ids)
