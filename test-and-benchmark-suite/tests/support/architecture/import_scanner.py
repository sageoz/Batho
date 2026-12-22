"""tests/architecture/import_scanner.py — AST import collector for architecture gates.

Scans production Python modules under ``batho/`` and ``sdk/batho_plugin/``
and records resolved imports. Architecture tests consume the resulting
``ImportRef`` rows to enforce adapter direction rules and cross-package
private-import allowlists.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
PRODUCTION_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / "batho",
    REPO_ROOT / "sdk" / "batho_plugin",
)


@dataclass(frozen=True, slots=True)
class ImportRef:
    source_file: str
    source_module: str
    source_package: str
    target_module: str
    imported_name: str
    lineno: int
    is_private: bool
    is_cross_package: bool


def _resolve_module(root: Path, path: Path) -> tuple[str, str]:
    """Return ``(module, package)`` for a file under ``root``."""
    import_root = root / "sdk" if path.is_relative_to(root / "sdk") else root
    rel = path.relative_to(import_root)
    parts = list(rel.with_suffix("").parts)
    is_package_init = bool(parts and parts[-1] == "__init__")
    if is_package_init:
        parts = parts[:-1]
    module = ".".join(parts)
    if is_package_init:
        package = module
    elif "." in module:
        package = module.rsplit(".", 1)[0]
    else:
        package = module
    return module, package


def _is_private_name(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _resolve_relative_module(
    source_package: str,
    level: int,
    module: str | None,
) -> str | None:
    parts = source_package.split(".") if source_package else []
    keep = len(parts) - (level - 1)
    if keep <= 0:
        return None
    base = parts[:keep]
    if module:
        base = [*base, *module.split(".")]
    return ".".join(base)


def _is_project_module(module: str) -> bool:
    return (
        module == "batho"
        or module.startswith("batho.")
        or (module == "batho_plugin" or module.startswith("batho_plugin."))
    )


def _target_package(module: str) -> str:
    return module.rsplit(".", 1)[0] if "." in module else module


def _iter_import_nodes(tree: ast.AST):
    """Yield Import/ImportFrom nodes without walking expression subtrees.

    Imports are statements: they can only appear inside statement containers
    (module body, function/class bodies, control-flow blocks, except handlers
    and match cases). Walking every expression node costs ~10x more for no
    extra coverage.
    """
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                yield child
            elif isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                stack.append(child)


def scan_paths(repo_root: Path, paths: list[Path]) -> list[ImportRef]:
    refs: list[ImportRef] = []
    for path in sorted(paths):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        source_module, source_package = _resolve_module(repo_root, path)
        source_file = path.relative_to(repo_root).as_posix()
        for node in _iter_import_nodes(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    target_module = _resolve_relative_module(
                        source_package, node.level, node.module
                    )
                else:
                    target_module = node.module
                if not target_module or not _is_project_module(target_module):
                    continue
                target_package = _target_package(target_module)
                for alias in node.names:
                    refs.append(
                        ImportRef(
                            source_file=source_file,
                            source_module=source_module,
                            source_package=source_package,
                            target_module=target_module,
                            imported_name=alias.name,
                            lineno=node.lineno,
                            is_private=_is_private_name(alias.name),
                            is_cross_package=target_package != source_package,
                        )
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    target_module = alias.name
                    if not _is_project_module(target_module):
                        continue
                    module_segments = target_module.split(".")
                    private_segment = next(
                        (
                            segment
                            for segment in module_segments
                            if segment.startswith("_") and segment != "__init__"
                        ),
                        None,
                    )
                    refs.append(
                        ImportRef(
                            source_file=source_file,
                            source_module=source_module,
                            source_package=source_package,
                            target_module=target_module,
                            imported_name=private_segment or "<module>",
                            lineno=node.lineno,
                            is_private=private_segment is not None,
                            is_cross_package=_target_package(target_module)
                            != source_package,
                        )
                    )
    return refs


@lru_cache(maxsize=4)
def _scan_repo_cached(repo_root: Path) -> tuple[ImportRef, ...]:
    paths: list[Path] = []
    for root in ("batho", "sdk/batho_plugin"):
        base = repo_root / root
        if base.is_dir():
            paths.extend(
                path for path in base.rglob("*.py") if "__pycache__" not in path.parts
            )
    return tuple(scan_paths(repo_root, paths))


def scan_repo(repo_root: Path = REPO_ROOT) -> list[ImportRef]:
    """Scan the repo's production modules for import refs (cached per root).

    Several architecture gates share one repo-wide scan; the tree is static
    during a session, so the result is memoized per root path.
    """
    return list(_scan_repo_cached(repo_root))


def cross_package_private_imports(refs: list[ImportRef]) -> list[ImportRef]:
    return [ref for ref in refs if ref.is_private and ref.is_cross_package]


def mcp_cli_imports(refs: list[ImportRef]) -> list[ImportRef]:
    hits = []
    for ref in refs:
        if not ref.source_file.startswith("batho/mcp/"):
            continue
        if (
            ref.target_module == "batho.cli"
            or ref.target_module.startswith("batho.cli.")
            or (ref.target_module == "batho" and ref.imported_name == "cli")
        ):
            hits.append(ref)
    return hits
