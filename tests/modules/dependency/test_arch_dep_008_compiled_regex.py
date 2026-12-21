"""ARCH-DEP-008 regression: no per-call regex compilation in hot paths."""

from __future__ import annotations

import ast
from pathlib import Path

from batho.modules.dependency import manifest_parser as mp

_DEP_DIR = Path(mp.__file__).resolve().parent
_REGEX_ATTRS = frozenset(
    {
        "compile",
        "match",
        "search",
        "finditer",
        "findall",
        "fullmatch",
        "sub",
        "subn",
        "split",
    }
)


def _regex_calls(node: ast.AST) -> list[ast.Call]:
    return [
        child
        for child in ast.walk(node)
        if isinstance(child, ast.Call)
        and isinstance(child.func, ast.Attribute)
        and isinstance(child.func.value, ast.Name)
        and child.func.value.id == "re"
        and child.func.attr in _REGEX_ATTRS
    ]


def test_arch_dep_008_no_regex_calls_inside_function_bodies() -> None:
    problems: list[str] = []
    for path in sorted(_DEP_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in _regex_calls(func):
                problems.append(
                    f"{path.name}:{node.lineno}: re.{node.func.attr} in {func.name}"
                )
    assert not problems, "\n".join(problems)


def test_arch_dep_008_non_compile_regex_calls_are_not_module_level() -> None:
    problems: list[str] = []
    compiled = 0
    for path in sorted(_DEP_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        def _walk_without_functions(nodes) -> None:
            nonlocal compiled
            for node in nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if isinstance(node, ast.ClassDef):
                    _walk_without_functions(node.body)
                    continue
                for call in _regex_calls(node):
                    if call.func.attr == "compile":
                        compiled += 1
                    else:
                        problems.append(
                            f"{path.name}:{call.lineno}: module-level re.{call.func.attr}"
                        )

        _walk_without_functions(tree.body)
    assert compiled > 30, compiled
    assert not problems, "\n".join(problems)
