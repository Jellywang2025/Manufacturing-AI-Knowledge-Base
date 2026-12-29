"""AC-02 模块依赖和 HTTP 入口的静态门禁。"""

import ast
from collections import defaultdict
from graphlib import TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROUTE_METHODS = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
    "trace",
    "api_route",
    "websocket",
}


def module_name(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def cli_entry(node: ast.AST) -> bool:
    # 兼容命令入口作为进程组合根，只排除模块顶层的标准 __main__ 分支。
    return isinstance(node, ast.If) and ast.unparse(node.test) == "__name__ == '__main__'"


def imports(tree: ast.Module, package: str) -> dict[str, set[str]]:
    names: dict[str, set[str]] = defaultdict(set)
    for statement in tree.body:
        nodes = (
            (node for branch in statement.orelse for node in ast.walk(branch))
            if (isinstance(statement, ast.If) and cli_entry(statement))
            else ast.walk(statement)
        )
        for node in nodes:
            if isinstance(node, ast.Import):
                for item in node.names:
                    names[item.asname or item.name].add(item.name)
            elif isinstance(node, ast.ImportFrom):
                source = node.module or ""
                if node.level:
                    source = resolve_name("." * node.level + source, package)
                for item in node.names:
                    names[item.asname or item.name].add(f"{source}.{item.name}")
            elif (
                isinstance(node, ast.Call)
                and ast.unparse(node.func)
                in {"import_module", "importlib.import_module", "__import__"}
                and node.args
                and isinstance(argument := node.args[0], ast.Constant)
                and isinstance(argument.value, str)
                and argument.value.startswith("app.")
            ):
                names[argument.value].add(argument.value)
    return names


def module_target(name: str, sources: dict[str, ast.Module]) -> str | None:
    while name:
        if name in sources:
            return name
        name = name.rpartition(".")[0]
    return None


def decorated_routes(tree: ast.Module) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr in ROUTE_METHODS
            for decorator in node.decorator_list
        )
    }


def test_no_python_import_cycles_or_domain_cycles() -> None:
    paths = {module_name(path): path for path in (ROOT / "app").rglob("*.py")}
    sources = {name: ast.parse(path.read_text(encoding="utf-8")) for name, path in paths.items()}
    python = TopologicalSorter[str]()
    domains = TopologicalSorter[str]()
    for source, tree in sources.items():
        package = source if paths[source].name == "__init__.py" else source.rpartition(".")[0]
        for direct in (item for options in imports(tree, package).values() for item in options):
            target = module_target(direct, sources)
            if target is None or target == source:
                continue
            python.add(source, target)
            if source.startswith("app.modules.") and target.startswith("app.modules."):
                caller, dependency = source.split(".")[2], target.split(".")[2]
                if caller != dependency:
                    domains.add(caller, dependency)
    assert tuple(python.static_order())
    assert tuple(domains.static_order())


def test_no_direct_calls_to_another_module_http_handler() -> None:
    paths = {module_name(path): path for path in (ROOT / "app").rglob("*.py")}
    sources = {name: ast.parse(path.read_text(encoding="utf-8")) for name, path in paths.items()}
    router_modules = {
        name: handlers for name, tree in sources.items() if (handlers := decorated_routes(tree))
    }
    routes = {f"{name}.{route}" for name, handlers in router_modules.items() for route in handlers}
    violations = []
    for name, tree in sources.items():
        package = name if paths[name].name == "__init__.py" else name.rpartition(".")[0]
        aliases = imports(tree, package)
        if name.startswith("app.modules.") and name not in router_modules:
            for imported in {item for options in aliases.values() for item in options}:
                target = module_target(imported, sources)
                if target in router_modules and imported != f"{target}.router":
                    violations.append(f"{paths[name].relative_to(ROOT)}: import {imported}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, (ast.Name, ast.Attribute)
            ):
                continue
            reference = ast.unparse(node.func)
            parts = reference.split(".")
            for last in range(1, len(parts) + 1):
                prefix = ".".join(parts[:last])
                if prefix in aliases:
                    for imported in aliases[prefix]:
                        resolved = ".".join((imported, *parts[last:]))
                        if resolved in routes:
                            violations.append(
                                f"{paths[name].relative_to(ROOT)}:{node.lineno}: {resolved}"
                            )
                    break
    assert not violations, "\n".join(violations)


def test_guard_resolves_relative_and_function_local_router_imports() -> None:
    source = ast.parse("""
def dispatch():
    from . import router as ui
    from ..other.router import change as mutate
    return ui.view(), mutate()
""")
    assert imports(source, "app.modules.example") == {
        "ui": {"app.modules.example.router"},
        "mutate": {"app.modules.other.router.change"},
    }
