"""AC-01 独立内核的双端口契约。"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from ontology_core.facade import OntologyQueryFacade
from ontology_core.metrics import MetricCandidate, MetricSpec
from ontology_core.ports import DepartmentRef, EffectiveRuling, MappingView, OwnerRef
from ontology_core.registry import Capability, CapabilityRegistry, DomainPack
from ontology_core.schema import ObjectTemplate, Template


class MemoryCatalog:
    def active_mapping(self, workspace_id):
        return MappingView(9, workspace_id, 4, datetime(2026, 12, 29), {"bindings": []}, None)

    def open(self, workspace_id, source_tables):
        return nullcontext((workspace_id, source_tables))

    def prior_mappings(self, workspace_id, before_id):
        return [MappingView(before_id - 1, workspace_id, 4, datetime(2026, 12, 28), {}, None)]

    def effective_ruling(self, workspace_id, mapping_id, as_of):
        return EffectiveRuling(12, "normalized") if (workspace_id, mapping_id) == (7, 9) else None

    def lock_ruling_cards(self, workspace_id, mapping_id):
        raise AssertionError("纯查询不得取得裁决卡锁")

    def history_projection(self, workspace_id):
        return {7: (8, 9), 8: (4,)}[workspace_id]


class MemoryDirectory:
    def eligible_owners(self, workspace_id, user_id):
        owners = {7: OwnerRef(4, "planner"), 8: OwnerRef(5, "accountant")}
        owner = owners[workspace_id]
        return [owner] if user_id in (None, owner.id) else []

    def eligible_departments(self, workspace_id, department_ids):
        departments = {7: DepartmentRef(11, "计划"), 8: DepartmentRef(12, "财务")}
        dept = departments[workspace_id]
        return [dept] if department_ids is None or dept.id in department_ids else []


def test_workspace_data_and_identity_are_obtained_from_injected_ports():
    facade = OntologyQueryFacade(7, MemoryCatalog(), MemoryDirectory())

    mapping = facade.active_mapping()
    assert mapping is not None and mapping.id == 9
    assert [item.id for item in facade.mapping_timeline(mapping)] == [8, 9]
    assert facade.history_projection() == (8, 9)
    assert facade.effective_ruling(9, date(2026, 12, 29)) == EffectiveRuling(12, "normalized")
    assert facade.eligible_owners() == [OwnerRef(4, "planner")]
    assert facade.eligible_owners(5) == []
    assert facade.eligible_departments({11, 12}) == [DepartmentRef(11, "计划")]
    with facade.open_catalog(source_tables={"journal"}) as catalog:
        assert catalog == (7, {"journal"})
    other = OntologyQueryFacade(8, MemoryCatalog(), MemoryDirectory())
    with pytest.raises(ValueError, match="映射不属于当前工作空间"):
        other.mapping_timeline(mapping)


def test_capability_registry_supports_two_independent_pack_versions():
    registry = CapabilityRegistry()
    registry.register(DomainPack(
        "service", "1", Template(paths=[], objects=[ObjectTemplate(code="visit", name="服务单", fields=[])]),
        {"visit": {Capability.CommitmentTrackable}},
    ))
    registry.register(DomainPack(
        "facilities", "1", Template(paths=[], objects=[ObjectTemplate(code="meter", name="仪表", fields=[])]),
        {"meter": {Capability.EvidenceLinkable, Capability.RulableMetric}},
    ))
    assert registry.for_object("service", "1", "visit") == {Capability.CommitmentTrackable}
    assert registry.for_object("facilities", "1", "meter") == {
        Capability.EvidenceLinkable, Capability.RulableMetric,
    }


def test_metric_contract_preserves_algorithm_unit_dimensions_and_deduplication():
    spec = MetricSpec(
        code="net_fee", version=2, label="实收净额", object_code="invoice", unit="元",
        candidates=(MetricCandidate(code="net", label="实收扣退款", expression="net_received"),),
        dimensions=("currency",), tax_basis="tax_exclusive", deduplicate_by=("payment_number",),
        evidence_fields=("receipt_number",),
    )
    assert MetricSpec.model_validate_json(spec.model_dump_json()) == spec
    assert spec.model_dump()["deduplicate_by"] == ("payment_number",)
