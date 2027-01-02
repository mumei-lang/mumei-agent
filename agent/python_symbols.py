"""Names shared by Python contract extraction and source matching."""
from __future__ import annotations

import ast
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass


PythonFunction = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True)
class PythonSymbol:
    node: PythonFunction
    class_path: tuple[str, ...]
    atom_name: str
    ambiguous_class_path: bool

    @property
    def qualname(self) -> str:
        return ".".join((*self.class_path, self.node.name))

    @property
    def lineno(self) -> int:
        return self.node.lineno

    @property
    def in_class(self) -> bool:
        return bool(self.class_path)


def is_python_overload_stub(node: PythonFunction) -> bool:
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Name) and decorator.id == "overload":
            return True
        if isinstance(decorator, ast.Attribute) and decorator.attr == "overload":
            return True
    if len(node.body) == 1:
        stmt = node.body[0]
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            return stmt.value.value is Ellipsis
    return False


def resolve_python_symbols(tree: ast.Module) -> list[PythonSymbol]:
    def collect(
        scope: ast.Module | ast.ClassDef, path: tuple[str, ...] = (), ambiguous: bool = False,
    ) -> Iterable[tuple[PythonFunction, tuple[str, ...], bool]]:
        definitions = [
            node for node in scope.body
            if isinstance(node, ast.ClassDef)
            or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not is_python_overload_stub(node)
        ]
        counts = Counter(node.name for node in definitions)
        for node in definitions:
            if isinstance(node, ast.ClassDef):
                yield from collect(node, (*path, node.name), ambiguous or counts[node.name] > 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node, path, ambiguous

    definitions = list(collect(tree))
    scopes_by_name: dict[str, set[tuple[str, ...]]] = defaultdict(set)
    for node, path, _ in definitions:
        scopes_by_name[node.name].add(path)
    reserved = {
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not is_python_overload_stub(node)
    }
    assigned_bare_methods: set[str] = set()
    symbols: list[PythonSymbol] = []
    for node, path, ambiguous in definitions:
        name = node.name
        if path:
            # A property getter and setter can share the same source symbol.
            if len(scopes_by_name[name]) == 1 and name not in assigned_bare_methods:
                assigned_bare_methods.add(name)
            else:
                base = re.sub(r"[^A-Za-z0-9_]", "_", "_".join((*path, name)))
                name = base
                suffix = 2
                while name in reserved:
                    name = f"{base}_{suffix}"
                    suffix += 1
                reserved.add(name)
        symbols.append(PythonSymbol(node, path, name, ambiguous))
    return symbols


def unique_python_method_names(symbols: list[PythonSymbol]) -> dict[str, str]:
    """Map atom names to source qualified names only when they identify one method."""
    methods = [symbol for symbol in symbols if symbol.in_class]
    counts = Counter(symbol.qualname for symbol in methods)
    return {
        symbol.atom_name: symbol.qualname for symbol in methods
        if not symbol.ambiguous_class_path and counts[symbol.qualname] == 1
    }


def python_source_symbols(source: str) -> list[PythonSymbol]:
    try:
        return resolve_python_symbols(ast.parse(source))
    except SyntaxError:
        return []


def python_method_aliases(source: str) -> dict[str, str]:
    return {qualname: name for name, qualname in unique_python_method_names(python_source_symbols(source)).items()}
