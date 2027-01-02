import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name

from tests.test_module_boundaries_04a import imports, module_target

HOST = "app.modules.ontology"
CORE = "ontology_core"
OTC = "otc_domain_pack"
PUBLIC_SYMBOLS = {
    f"{HOST}.facade": {"ontology_queries", "read_landed_catalog", "current_mapping_id"},
    f"{HOST}.access": {"MAPPING_READ", "RULING_READ", "MappingRead", "ensure_current_access"},
    f"{HOST}.locks": {"lock_workspace"},
    f"{HOST}.mapping_sources": {"CatalogView"},
    f"{HOST}.ruling_schemas": {"CardInput"},
    f"{CORE}.ports": {"MappingView", "EffectiveRuling"},
    f"{CORE}.schema": {"SourceRef"},
    f"{CORE}.metrics": {"MetricSpec", "MetricCandidate"},
    f"{CORE}.metric_evaluation": {
        "MetricFormula", "evaluate_metric", "metric_columns", "validate_metric_definition",
    },
    f"{CORE}.objects": {"Attribute", "ObjectCode", "ObjectDefinition"},
    f"{CORE}.registry": {"Capability", "CapabilityRegistry", "DomainPack"},
    f"{CORE}.values": {"quantity"},
    f"{OTC}.mapping_schemas": {"Binding", "Draft", "Join", "PathCode"},
    f"{OTC}.mapping_templates": {"OBJECTS", "CONTRACT_PATHS", "OTC_PACK", "OTC_OBJECT_RELATIONS"},
    f"{OTC}.metric_specs": {"OTC_METRIC_SPECS"},
    f"{OTC}.mapping_allocations": {"classifications"},
    f"{OTC}.mapping_validation": {"validate_mapping"},
    f"{OTC}.commitments": {
        "allocation_total", "amount_text", "cents", "delivery_progress", "missed_commitment",
    },
}
HOST_ENTRY_POINTS = {
    "app.main": {f"{HOST}.assembly.{name}" for name in ("ONTOLOGY_PERMISSIONS", "ONTOLOGY_ROUTERS")},
    "app.spec07_events": {f"{HOST}.facade.batch_mapping"},
    "app.modules.exploration.orders": {f"{HOST}.locks.lock_sqlite"},
    "app.modules.exploration.router": {f"{HOST}.locks.sqlite_contention"},
    "app.modules.exploration.worker": {f"{HOST}.locks.lock_sqlite"},
    "app.modules.margin.service": {f"{HOST}.locks.lock_sqlite"},
    "app.modules.transfer_pack.configuration": {
        f"{HOST}.transfer.{name}" for name in (
            "metric_keys", "object_codes", "object_revisions", "stage_templates", "transfer_metrics", "transfer_objects",
        )
    },
    "app.modules.transfer_pack.local_review": {
        f"{HOST}.transfer.{name}" for name in ("MetricChoice", "ObjectTarget", "approved_metrics", "transfer_objects")
    },
    "app.modules.sandbox.service": {f"{HOST}.actions.stage_sandbox_ontology"},
    "app.modules.mcp_server.draft_service": {
        f"{HOST}.actions.confirm_mapping_proposal", f"{HOST}.actions.confirm_ruling_proposal",
    },
}


def within(name: str, package: str) -> bool:
    return name == package or name.startswith(package + ".")


def domain(name: str) -> str | None:
    if name.startswith("app.modules."):
        return ".".join(name.split(".")[:3])
    return next((package for package in (CORE, OTC) if within(name, package)), None)


def matching_import(reference: str, aliases: dict[str, set[str]]) -> set[str]:
    parts = reference.split(".")
    for index in range(len(parts), 0, -1):
        head = ".".join(parts[:index])
        if head in aliases:
            return {".".join((target, *parts[index:])) for target in aliases[head]}
    return {reference}


def references(tree: ast.Module, package: str) -> set[str]:
    aliases = imports(tree, package)
    targets = {target for names in aliases.values() for target in names}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            targets.update(matching_import(ast.unparse(node), aliases))
        if isinstance(node, ast.Call) and node.args:
            argument = node.args[0]
            loader = matching_import(ast.unparse(node.func), aliases)
            if loader.intersection({"__import__", "importlib.import_module"}) and (
                isinstance(argument, ast.Constant) and isinstance(argument.value, str)
            ):
                target = argument.value
                if target.startswith("."):
                    target = resolve_name(target, package)
                targets.add(target)
    return targets


def exported_aliases(sources: dict[str, ast.Module], packages: set[str]) -> dict[str, set[str]]:
    exports = {}
    for module, tree in sources.items():
        package = module if module in packages else module.rpartition(".")[0]
        module_level = ast.Module(
            body=[item for item in tree.body if not isinstance(
                item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )],
            type_ignores=[],
        )
        bindings = imports(module_level, package)
        for item in tree.body:
            if isinstance(item, ast.Assign | ast.AnnAssign) and isinstance(item.value, ast.Name | ast.Attribute):
                names = item.targets if isinstance(item, ast.Assign) else [item.target]
                for name in names:
                    if isinstance(name, ast.Name):
                        bindings.setdefault(name.id, set()).add(f"{module}.{ast.unparse(item.value)}")
        exports.update({f"{module}.{name}": targets for name, targets in bindings.items()})
    return exports


def alias_origins(initial: str, exports: dict[str, set[str]]) -> set[str]:
    visited = {initial}
    expanded = set()
    pending = [initial]
    while pending:
        reference = pending.pop()
        parts = reference.split(".")
        prefix = next(
            (name for index in range(len(parts), 0, -1) if (name := ".".join(parts[:index])) in exports),
            None,
        )
        if prefix is None or prefix in expanded:
            continue
        expanded.add(prefix)
        for origin in matching_import(reference, exports) - visited:
            visited.add(origin)
            pending.append(origin)
    return visited - {initial}


def violation(source: str, target: str) -> str | None:
    if target.endswith(".*") and any(within(source, root) for root in (HOST, CORE, OTC)):
        return "本体层禁止星号重导出"
    if within(source, CORE) and any(within(target, package) for package in ("app", OTC)):
        return "核心反向依赖"
    if within(source, OTC) and within(target, "app"):
        return "行业包反向依赖"
    if not within(source, HOST) and within(source, "app") and any(
        within(target, package) for package in (HOST, CORE, OTC)
    ):
        stem, _, symbol = target.rpartition(".")
        if symbol not in PUBLIC_SYMBOLS.get(stem, ()) and target not in HOST_ENTRY_POINTS.get(source, ()):
            # a.b.PublicType.attribute 是对类型或值的使用，不是导入内部符号。
            segments = target.split(".")
            for index in range(1, len(segments) - 1):
                if segments[index] in PUBLIC_SYMBOLS.get(".".join(segments[:index]), ()):
                    return None
            return "仅允许本体公开符号"
    return None


def inspect_dependencies(sources: dict[str, ast.Module], packages: set[str]) -> list[str]:
    findings = []
    modules = TopologicalSorter[str]()
    domains = TopologicalSorter[str]()
    aliases = exported_aliases(sources, packages)
    for module, symbols in PUBLIC_SYMBOLS.items():
        for symbol in symbols:
            public = f"{module}.{symbol}"
            for origin in sorted(alias_origins(public, aliases)):
                findings.append(f"{module}: 公开符号重导出 ({public} → {origin})")
    for source, tree in sorted(sources.items()):
        package = source if source in packages else source.rpartition(".")[0]
        direct = references(tree, package)
        indirect = {
            origin for reference in direct if any(within(reference, root) for root in (HOST, CORE, OTC))
            for origin in alias_origins(reference, aliases)
        }
        for reference in sorted(direct | indirect):
            if problem := violation(source, reference):
                findings.append(f"{source}: {problem} ({reference})")
            target = module_target(reference, sources)
            if target is not None and source != target:
                modules.add(source, target)
                caller, dependency = domain(source), domain(target)
                if caller is not None and dependency is not None and caller != dependency:
                    domains.add(caller, dependency)
    for kind, graph in (("模块", modules), ("领域", domains)):
        try:
            tuple(graph.static_order())
        except CycleError as error:
            findings.append(f"{kind}循环: {' → '.join(error.args[1])}")
    return findings
