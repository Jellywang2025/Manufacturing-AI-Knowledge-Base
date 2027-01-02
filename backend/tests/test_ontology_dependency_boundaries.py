"""AC-01 生产代码的独立子包、公开符号和双层依赖图。"""

import ast
from pathlib import Path

import pytest

from tests.ontology_dependency_guard import inspect_dependencies


@pytest.mark.parametrize(
    ("module", "text", "violation"),
    [
        ("app.modules.analytics.query", "from ..ontology.facade import ontology_queries as query", None),
        ("app.modules.analytics.query", "from ontology_core.ports import MappingView as Mapping", None),
        ("app.modules.analytics.query", "from ..ontology.facade import CatalogAdapter as catalog", "公开符号"),
        ("app.modules.analytics.query", "from ..ontology import facade as portal\nportal.DirectoryAdapter", "公开符号"),
        ("app.modules.analytics.query", "import app.modules.ontology.catalog as store", "公开符号"),
        ("app.modules.analytics.query", "from app import modules as m\nm.ontology.catalog", "公开符号"),
        ("app.modules.analytics.query", "from ..ontology.facade import *", "公开符号"),
        ("app.modules.analytics.query", "from importlib import import_module as load\nload('app.modules.ontology.catalog')", "公开符号"),
        ("ontology_core.workflow", "from app.modules.ingestion import models as ingestion", "反向依赖"),
        ("ontology_core.workflow", "from otc_domain_pack import mapping_templates as domain", "反向依赖"),
        ("ontology_core.workflow", "from app.infra import raw_warehouse", "反向依赖"),
        ("otc_domain_pack.workflow", "from app.modules.system import models", "反向依赖"),
        ("app.modules.otc.claims", "from otc_domain_pack.commitments import allocation_total", None),
        ("app.modules.otc.claims", "from otc_domain_pack.commitments import OrderLineReference", "公开符号"),
        ("app.modules.margin.sources", "from app.modules.ontology.facade import current_mapping_id", None),
        ("app.modules.external_actions.ledger_source", "from app.modules.ontology.catalog import mapping_view", "公开符号"),
        ("app.modules.exploration.orders", "from app.modules.ontology.mapping_models import MappingVersion", "公开符号"),
        ("app.modules.transfer_pack.local_review", "from app.modules.ontology.metric_models import MetricCard", "公开符号"),
        ("app.modules.transfer_pack.configuration", "from app.modules.ontology.object_models import BusinessObject", "公开符号"),
        ("app.modules.transfer_pack.configuration", "from app.modules.ontology.transfer import stage_templates", None),
        ("app.modules.transfer_pack.local_review", "from app.modules.ontology.transfer import stage_templates", "公开符号"),
        ("app.modules.margin.query", "from app.modules.ontology.facade import batch_mapping", "公开符号"),
        ("app.spec07_events", "from app.modules.ontology.facade import batch_mapping", None),
        ("app.spec07_events", "from app.modules.ontology.mapping_sources import open_warehouse", "公开符号"),
    ],
)
def test_symbol_boundary(module, text, violation):
    sources = {module: ast.parse(text)}
    violations = inspect_dependencies(sources, set())
    assert all(violation in item for item in violations) if violation else not violations
    assert bool(violations) is (violation is not None)


def test_module_and_domain_cycles_are_reported_separately():
    sources = {
        "app.modules.analytics.entry": ast.parse("from ..knowledge.query import rows"),
        "app.modules.analytics.shared": ast.parse("from ontology_core.facade import OntologyQueryFacade"),
        "app.modules.knowledge.query": ast.parse("from ..analytics.shared import records"),
        "ontology_core.facade": ast.parse("from .ports import read"),
        "ontology_core.ports": ast.parse("from .facade import assemble"),
    }
    violations = inspect_dependencies(sources, set())
    assert any("模块循环" in item and "ontology_core.facade" in item for item in violations)
    assert any("领域循环" in item and "app.modules.analytics" in item for item in violations)


def test_cycle_across_core_and_domain_pack_is_rejected_at_both_levels():
    sources = {
        "ontology_core.facade": ast.parse("from otc_domain_pack.delivery import Method"),
        "otc_domain_pack.delivery": ast.parse("from ontology_core.facade import OntologyQueryFacade"),
    }
    violations = inspect_dependencies(sources, set())
    for level in ("模块循环", "领域循环"):
        assert any(level in item and "otc_domain_pack" in item for item in violations)


def test_public_facade_symbol_cannot_be_an_alias_of_an_internal_adapter():
    sources = {
        "app.modules.analytics.query": ast.parse("from ..ontology.facade import ontology_queries as query"),
        "app.modules.ontology.facade": ast.parse("from .catalog import CatalogAdapter as builder\nontology_queries = builder"),
        "app.modules.ontology.catalog": ast.parse("class CatalogAdapter: pass"),
    }
    violations = inspect_dependencies(sources, set())
    assert any("公开符号重导出" in item and "CatalogAdapter" in item for item in violations)


def test_public_schema_cannot_reexport_the_host_orm_through_an_intermediate_module():
    sources = {
        "app.modules.analytics.query": ast.parse("from ontology_core.ports import MappingView"),
        "ontology_core.ports": ast.parse("from .internal import Alias as MappingView"),
        "ontology_core.internal": ast.parse("from app.modules.ontology.mapping_models import MappingVersion as Alias"),
    }
    violations = inspect_dependencies(sources, set())
    assert any("公开符号重导出" in item and "mapping_models.MappingVersion" in item for item in violations)


@pytest.mark.parametrize(("package", "public", "symbol"), [
    ("app.modules.ontology", "facade", "ontology_queries"),
    ("ontology_core", "ports", "MappingView"),
    ("otc_domain_pack", "mapping_templates", "OBJECTS"),
])
def test_ontology_layers_reject_wildcard_reexports(package, public, symbol):
    sources = {
        "app.modules.analytics.query": ast.parse(f"from {package}.{public} import {symbol}"),
        f"{package}.{public}": ast.parse("from .internal import *"),
        f"{package}.internal": ast.parse(f"class {symbol}: pass"),
    }
    violations = inspect_dependencies(sources, set())
    assert any("星号重导出" in item and f"{package}.internal.*" in item for item in violations)


def test_production_consumers_and_packages_respect_ontology_boundaries():
    root = Path(__file__).resolve().parents[1]
    sources = {}
    packages = set()
    for package in ("app", "ontology_core", "otc_domain_pack"):
        for path in (root / package).rglob("*.py"):
            parts = path.relative_to(root).with_suffix("").parts
            module = ".".join(parts[:-1] if path.name == "__init__.py" else parts)
            if path.name == "__init__.py":
                packages.add(module)
            sources[module] = ast.parse(path.read_text(encoding="utf-8"))
    assert {"ontology_core", "otc_domain_pack"} <= packages
    violations = inspect_dependencies(sources, packages)
    assert not violations, "\n".join(violations)
