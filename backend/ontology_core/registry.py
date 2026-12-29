from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from ontology_core.schema import Template


class Capability(StrEnum):
    Reconcilable = "Reconcilable"
    Supplementable = "Supplementable"
    RulableMetric = "RulableMetric"
    EvidenceLinkable = "EvidenceLinkable"
    CommitmentTrackable = "CommitmentTrackable"


@dataclass(frozen=True)
class DomainPack:
    code: str
    version: str
    template: Template
    capabilities: Mapping[str, Collection[Capability]] = field(default_factory=dict)


class CapabilityRegistry:
    def __init__(self) -> None:
        self._packs: dict[tuple[str, str], dict[str, frozenset[Capability]]] = {}

    def register(self, pack: DomainPack) -> None:
        key = (pack.code, pack.version)
        if key in self._packs:
            raise ValueError("行业包版本已经登记")
        objects = {item.code for item in pack.template.objects}
        if pack.capabilities.keys() - objects:
            raise ValueError("能力登记引用了未定义的业务对象")
        self._packs[key] = {
            code: frozenset(pack.capabilities.get(code, ())) for code in objects
        }

    def for_object(self, pack: str, version: str, object_code: str) -> frozenset[Capability]:
        return self._packs[pack, version][object_code]
