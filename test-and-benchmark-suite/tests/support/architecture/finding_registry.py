"""tests/architecture/finding_registry.py — mechanical finding-ID test mapping.

Convention: finding regression tests carry canonical finding IDs as lowercase
tokens (``ARCH-EXTR-003`` → ``arch_extr_003``,
``ARCH-MCP-MERGED-009`` → ``arch_mcp_merged_009``) in the test module or
function/class name. This module converts between canonical IDs and tokens,
extracts tokens from test names, and builds a registry mapping canonical
finding IDs to the test node IDs that cover them.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Iterable

CANONICAL_FINDING_RE = re.compile(r"ARCH(?:-[A-Z0-9]+)+-\d{3}")
TOKEN_FINDING_RE = re.compile(r"arch(?:_[a-z]+)+_\d{3}")
_TOKEN_IN_TEXT_RE = re.compile(r"(?<![a-z0-9])(arch(?:_[a-z]+)+_\d{3})(?![a-z0-9])")
_CANONICAL_IN_TEXT_RE = re.compile(
    r"(?<![A-Z0-9-])(ARCH(?:-[A-Z0-9]+)+-\d{3})(?![A-Z0-9-])"
)

REPO_ROOT = Path(__file__).resolve().parents[4]
TESTS_ROOT = REPO_ROOT / "test-and-benchmark-suite" / "tests"


def finding_token(finding_id: str) -> str:
    """Convert ``ARCH-EXTR-003`` → ``arch_extr_003``."""
    canonical = finding_id.strip().upper()
    if not CANONICAL_FINDING_RE.fullmatch(canonical):
        raise ValueError(f"invalid finding id: {finding_id!r}")
    return canonical.lower().replace("-", "_")


def canonical_finding_id(token: str) -> str:
    """Convert ``arch_mcp_merged_009`` → ``ARCH-MCP-MERGED-009``."""
    normalized = token.strip().lower()
    if not TOKEN_FINDING_RE.fullmatch(normalized):
        raise ValueError(f"invalid finding token: {token!r}")
    parts = normalized.split("_")
    if parts[0] != "arch":
        raise ValueError(f"invalid finding token prefix: {token!r}")
    number = parts[-1]
    module = "-".join(part.upper() for part in parts[1:-1])
    return f"ARCH-{module}-{number}"


def finding_tokens_in_text(text: str) -> list[str]:
    return [match.group(1) for match in _TOKEN_IN_TEXT_RE.finditer(text)]


def canonical_ids_in_text(text: str) -> list[str]:
    return [match.group(1) for match in _CANONICAL_IN_TEXT_RE.finditer(text)]


def _names_in_test_file(path: Path) -> list[tuple[str, list[str]]]:
    """Return ``(test_node_name, lowercase_name_candidates)`` pairs."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    entries: list[tuple[str, list[str]]] = []
    module_stem = path.stem.lower()
    for node in tree.body:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            entries.append(
                (
                    node.name,
                    [module_stem, node.name.lower()],
                )
            )
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for child in node.body:
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and child.name.startswith("test_"):
                    entries.append(
                        (
                            f"{node.name}::{child.name}",
                            [module_stem, node.name.lower(), child.name.lower()],
                        )
                    )
    return entries


def collect_finding_registry(
    paths: Iterable[Path] | None = None,
) -> dict[str, list[str]]:
    """Map canonical finding IDs to sorted test node ids.

    Sources, merged: (1) legacy lowercase tokens in test names, and (2) the
    authoritative provenance mapping in ``tests/suite_manifest.json`` (the
    post-restructure source of truth — behaviour-named tests no longer carry
    tokens).
    """
    if paths is None:
        paths = sorted(TESTS_ROOT.rglob("test_*.py"))
    registry: dict[str, list[str]] = {}
    for path in sorted(Path(p) for p in paths):
        if not path.is_file():
            continue
        rel = path.relative_to(TESTS_ROOT).as_posix()
        for node_name, candidates in _names_in_test_file(path):
            tokens: list[str] = []
            for candidate in candidates:
                tokens.extend(finding_tokens_in_text(candidate))
            for token in sorted(set(tokens)):
                finding_id = canonical_finding_id(token)
                registry.setdefault(finding_id, []).append(f"{rel}::{node_name}")
    manifest_path = TESTS_ROOT / "suite_manifest.json"
    if manifest_path.exists():
        import json

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for rel_path, meta in sorted(manifest.get("files", {}).items()):
            rel = rel_path.removeprefix("test-and-benchmark-suite/tests/").removeprefix("tests/").removesuffix(".py")
            file_ref = rel_path.removeprefix("test-and-benchmark-suite/tests/").removeprefix("tests/")
            for finding_id in meta.get("provenance", {}).get("finding_ids", []):
                if CANONICAL_FINDING_RE.fullmatch(finding_id):
                    registry.setdefault(finding_id, []).append(f"{file_ref}::manifest")
    for finding_id in registry:
        registry[finding_id] = sorted(set(registry[finding_id]))
    return dict(sorted(registry.items()))


def xfail_finding_tokens_in_file(path: Path) -> list[tuple[str, str, list[str]]]:
    """Return ``(test_node, reason, tokens)`` for xfail markers naming ARCH-* IDs."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    entries: list[tuple[str, str, list[str]]] = []

    def _visit(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                _visit(child, f"{prefix}{child.name}::")
            elif isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and child.name.startswith("test_"):
                for decorator in child.decorator_list:
                    if not isinstance(decorator, ast.Call):
                        continue
                    func = decorator.func
                    if not (
                        isinstance(func, ast.Attribute)
                        and func.attr == "xfail"
                        and isinstance(func.value, ast.Attribute)
                        and func.value.attr == "mark"
                    ):
                        continue
                    reason = ""
                    for kw in decorator.keywords:
                        if kw.arg == "reason" and isinstance(kw.value, ast.Constant):
                            reason = str(kw.value.value)
                    if not reason:
                        continue
                    canonical = canonical_ids_in_text(reason)
                    if canonical:
                        entries.append(
                            (
                                f"{prefix}{child.name}",
                                reason,
                                [finding_token(cid) for cid in canonical],
                            )
                        )

    _visit(tree)
    return entries
