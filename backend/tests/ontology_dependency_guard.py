import ast
from graphlib import CycleError, TopologicalSorter

from tests.test_module_boundaries_04a import imports, module_target

HOST = "app.modules.ontology"
CORE = "ontology_core"
OTC = "otc_domain_pack"
PUBLIC_SYMBOLS = {
    f"{HOST}.facade": {"ontology_queries", "read_landed_catalog"},
    f"{HOST}.access": {"MAPPING_READ", "RULING_READ", "MappingRead", "ensure_current_access"},
    f"{HOST}.locks": {"lock_workspace"},
    f"{HOST}.mapping_sources": {"CatalogView"},
    f"{HOST}.ruling_schemas": {"CardInput"},
    f"{CORE}.ports": {"MappingView", "EffectiveRuling"},
    f"{CORE}.schema": {"SourceRef"},
    f"{CORE}.metrics": {"MetricSpec", "MetricCandidate"},
    f"{CORE}.registry": {"Capability", "CapabilityRegistry", "DomainPack"},
    f"{CORE}.values": {"quantity"},
    f"{OTC}.mapping_schemas": {"Binding", "Draft", "Join", "PathCode"},
    f"{OTC}.mapping_templates": {"OBJECTS", "CONTRACT_PATHS", "OTC_PACK"},
    f"{OTC}.mapping_allocations": {"classifications"},
    f"{OTC}.mapping_validation": {"validate_mapping"},
}
HOST_ENTRY_POINTS = {
    "app.main": {f"{HOST}.assembly.{name}" for name in ("ONTOLOGY_PERMISSIONS", "ONTOLOGY_ROUTERS")},
    "app.modules.history.router": {f"{HOST}.history_projection.add_ontology_history"},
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
                    from importlib.util import resolve_name

                    target = resolve_name(target, package)
                targets.add(target)
    return targets


def violation(source: str, target: str) -> str | None:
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
    for source, tree in sorted(sources.items()):
        package = source if source in packages else source.rpartition(".")[0]
        for reference in sorted(references(tree, package)):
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
