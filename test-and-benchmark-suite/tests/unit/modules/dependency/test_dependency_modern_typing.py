"""ARCH-DEP-007 regression: modern typing syntax only across dependency modules."""

from __future__ import annotations

import ast
from pathlib import Path

from batho.modules.dependency import manifest_parser as mp

_DEP_DIR = Path(mp.__file__).resolve().parent
_FORBIDDEN_NAMES = frozenset(
    {"List", "Dict", "Optional", "Set", "Tuple", "FrozenSet", "Type"}
)
_ALLOWED_TYPING_IMPORTS = frozenset({"Any", "Callable", "Literal"})


def _future_annotations_first(tree: ast.Module) -> bool:
    for index, node in enumerate(tree.body):
        if (
            index == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        return (
            isinstance(node, ast.ImportFrom)
            and node.module == "__future__"
            and any(alias.name == "annotations" for alias in node.names)
        )
    return False


def test_no_legacy_typing_generics_or_imports() -> None:
    problems: list[str] = []
    for path in sorted(_DEP_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if not _future_annotations_first(tree):
            problems.append(f"{path.name}: missing future annotations import")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES:
                problems.append(f"{path.name}:{node.lineno}: legacy name {node.id}")
            if isinstance(node, ast.ImportFrom) and node.module == "typing":
                for alias in node.names:
                    if alias.name not in _ALLOWED_TYPING_IMPORTS:
                        problems.append(
                            f"{path.name}:{node.lineno}: unexpected typing import {alias.name}"
                        )
    assert not problems, "\n".join(problems)
