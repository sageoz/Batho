"""Benchmark I1 (stdlib resolution rate), I9 (per-language resolution coverage).

Reads a built Batho artifact and checks what fraction of the repo's actual
stdlib imports are correctly resolved as EXTERNAL_SYMBOL entities.
If no artifact path is provided, runs stdlib indexing in-memory only.
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SUITE_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_SUITE_ROOT))

from batho.core.schemas import EntityType
from batho.modules.dependency.indexer import DependencyIndexer
from batho.modules.dependency.stdlib_tables import StdlibSymbolTable
from batho.modules.extraction.scope_manager import ScopeManager

LANGUAGES = [
    "python",
    "javascript",
    "typescript",
    "go",
    "rust",
    "c",
    "cpp",
    "java",
    "ruby",
    "csharp",
    "php",
    "kotlin",
    "swift",
    "scala",
    "dart",
    "haskell",
    "lua",
    "r",
    "perl",
    "julia",
    "zig",
    "bash",
    "objc",
    "erlang",
    "ocaml",
    "hack",
    "verilog",
]


def bench_stdlib_scope_indexing():
    """I1 (indexing speed): Measure stdlib symbol indexing into ScopeManager."""
    table = StdlibSymbolTable()
    scope = ScopeManager()
    cfg = {"stdlib": {"enabled": True, "languages": LANGUAGES}}

    with tempfile.TemporaryDirectory() as tmp:
        indexer = DependencyIndexer(Path(tmp), scope, cfg)
        t0 = time.monotonic()
        indexer._index_stdlib()
        elapsed_ms = (time.monotonic() - t0) * 1000

    total_symbols = scope.global_symbol_count
    print(f"I1 (indexing): {total_symbols} symbols in {elapsed_ms:.1f}ms")
    return total_symbols


def bench_per_language_table_coverage():
    """I9 (table coverage): Per-language stdlib table coverage."""
    table = StdlibSymbolTable()
    per_lang = {}
    for lang in LANGUAGES:
        mods = table.get_all_modules(lang)
        sym_count = sum(len(v) for v in mods.values())
        per_lang[lang] = sym_count

    covered = sum(1 for v in per_lang.values() if v > 0)
    i9 = covered / len(LANGUAGES) * 100
    print(f"I9 (table coverage): {covered}/{len(LANGUAGES)} = {i9:.1f}%")
    for lang, count in sorted(per_lang.items()):
        print(f"  {lang}: {count} symbols")
    return i9


def _normalize_artifact_dir(artifact_path: str) -> Path:
    """Accept either the `.batho` workspace root or the committed bundle dir."""
    path = Path(artifact_path)
    if (path / "artifact").is_dir() and not (path / "agent_views.v4.ipc").exists():
        return path / "artifact"
    return path


def _scan_repo_stdlib_imports(
    repo_root: Path, modules_by_lang: dict[str, set[str]]
) -> dict[str, set[str]]:
    """Ground truth: stdlib modules actually imported per file, parsed with ast.

    Matching is scoped to the file's own language stdlib table — unioning every
    language's tables made repo-local modules like ``utils`` collide with some
    other language's stdlib entry. Returns ``(imports, usage)`` — imports is
    ``{relpath: {module, ...}}`` and usage is ``{relpath: {(module, chain)}}``.
    """
    import ast

    from batho.mcp.search_ranking import language_for_path

    truth: dict[str, set[str]] = {}
    usage: dict[str, set[tuple[str, str]]] = {}
    for py_file in sorted(repo_root.rglob("*.py")):
        if ".batho" in py_file.parts:
            continue
        lang_modules = modules_by_lang.get(language_for_path(py_file.name).lower())
        if not lang_modules:
            continue
        try:
            tree = ast.parse(py_file.read_bytes())
        except (SyntaxError, ValueError):
            continue
        mods: set[str] = set()
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    first = alias.name.split(".")[0]
                    if first in lang_modules:
                        mods.add(first)
                        aliases[alias.asname or first] = first
            elif isinstance(node, ast.ImportFrom) and node.module:
                first = node.module.split(".")[0]
                if first in lang_modules:
                    mods.add(first)
        if mods:
            rel = str(py_file.relative_to(repo_root))
            truth[rel] = mods
            # Attribute usage chains rooted at an imported stdlib module —
            # e.g. ``os.path.basename(...)`` yields ("os", "path.basename").
            # These are the deep references whose resolution evidences the
            # dependency index materializing the symbols the repo uses.
            chains: set[tuple[str, str]] = set()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Attribute):
                    continue
                parts: list[str] = []
                curr: ast.expr = node
                while isinstance(curr, ast.Attribute):
                    parts.append(curr.attr)
                    curr = curr.value
                if isinstance(curr, ast.Name) and curr.id in aliases and parts:
                    root = aliases[curr.id]
                    chains.add((root, ".".join(reversed(parts))))
            if chains:
                usage[rel] = chains
    return truth, usage


def bench_stdlib_resolution_rate(
    artifact_path: str | None = None, repo_root: str | None = None
):
    """I1 (resolution rate): fraction of the repo's actual stdlib imports that
    resolve through the artifact.

    Ground truth comes from parsing the repo's own sources with ``ast`` — never
    from entity names in the artifact itself (which made the measurement
    circular: resolved externals trivially evidenced themselves). A module
    counts as resolved when the artifact materializes it as an EXTERNAL_SYMBOL
    entity *and* at least one IMPORTS edge targets its ``batho stdlib`` id —
    i.e. resolution is verified through the graph, not just entity presence.
    """
    if not artifact_path:
        print("I1 (resolution rate): No artifact path provided -- skipping")
        print("  (Run: python bench_stdlib_resolution.py /path/to/.batho/artifact)")
        return 0.0

    from batho.mcp.search_ranking import language_for_path
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    artifact_dir = _normalize_artifact_dir(artifact_path)
    reader = BathoBundleReader(artifact_dir)
    file_paths_by_id: dict[int, str] = {}
    for file_path, row in reader.get_all_file_tracking().items():
        fid = row.get("file_id")
        if isinstance(fid, int) and not isinstance(fid, bool):
            file_paths_by_id[fid] = str(file_path)
    language_by_file_id: dict[int, str] = {
        fid: language_for_path(path) for fid, path in file_paths_by_id.items()
    }
    all_entities: list[dict[str, Any]] = reader._get_table("agent_views").to_pylist()

    table = StdlibSymbolTable()
    stdlib_module_names: set[str] = set()
    modules_by_lang: dict[str, set[str]] = {}
    for lang in LANGUAGES:
        lang_mods = set(table.get_all_modules(lang).keys())
        modules_by_lang[lang] = lang_mods
        stdlib_module_names.update(lang_mods)

    # --- resolution evidence in the artifact -------------------------------
    external_names: set[str] = set()
    unresolved_stdlib_refs: set[str] = set()
    for e in all_entities:
        etype = str(e.get("entity_type", "")).upper()
        name = e.get("name", "")
        if not name:
            continue
        first_segment = name.split(".")[0].split("/")[0]
        if etype in ("EXTERNAL_SYMBOL", "EXTERNAL"):
            external_names.add(name)
        elif first_segment in stdlib_module_names:
            # A non-external entity whose name is stdlib-ish — an unresolved
            # remnant counting against resolution.
            unresolved_stdlib_refs.add(first_segment)

    rels = reader._get_table("rels_views").to_pylist()
    stdlib_edge_modules: set[str] = set()
    edge_modules_by_lang: dict[str, set[str]] = {}
    for r in rels:
        target = str(r.get("target_id", ""))
        if " stdlib " in target and str(r.get("relation_type", "")).upper() in (
            "IMPORTS",
            "3",
        ):
            # target ids look like "batho stdlib python python json/os.path/" —
            # the language token follows the ``batho stdlib`` prefix and the
            # module path begins after the repeated language token pair.
            parts = target.split()
            if len(parts) >= 5:
                edge_lang = parts[2].lower()
                module_path = " ".join(parts[4:]).rstrip("/")
                first = module_path.split("/")[0].split(".")[0]
                if first:
                    stdlib_edge_modules.add(first)
                    edge_modules_by_lang.setdefault(edge_lang, set()).add(first)

    def _module_resolved(mod: str) -> bool:
        return mod in external_names and mod in stdlib_edge_modules

    # --- ground truth --------------------------------------------------------
    root_path: Path | None = None
    if repo_root and Path(repo_root).is_dir():
        root_path = Path(repo_root)
    else:
        # Derive the repo root from file_tracking paths when the artifact was
        # built in-place and the sources still exist on disk.
        repo_files = [
            path for path in file_paths_by_id.values() if not path.startswith("__")
        ]
        if repo_files:
            candidate = Path(repo_files[0])
            if candidate.exists():
                root_path = artifact_dir.parent.parent
                if not (root_path / candidate.name).exists() and not any(
                    (root_path / f).exists() for f in repo_files[:4]
                ):
                    root_path = None

    usage_chains: dict[str, set[tuple[str, str]]] = {}
    if root_path is not None and root_path.is_dir():
        truth, usage_chains = _scan_repo_stdlib_imports(root_path, modules_by_lang)
    else:
        truth = {}

    if truth:
        all_refs: set[str] = set()
        for mods in truth.values():
            all_refs.update(mods)
        resolved = sum(1 for mod in sorted(all_refs) if _module_resolved(mod))
        total = len(all_refs)
    else:
        # Fallback when sources are unavailable: refs observed by the build
        # itself — stdlib modules targeted by IMPORTS edges plus unresolved
        # stdlib-ish remnants. Still non-circular: externals do not evidence
        # themselves; only graph edges and stubs count.
        edge_refs = set(stdlib_edge_modules)
        all_refs = edge_refs | unresolved_stdlib_refs
        resolved = sum(1 for mod in sorted(all_refs) if _module_resolved(mod))
        total = len(all_refs)
        if total:
            print("  (ground truth derived from graph edges — sources unavailable)")

    rate = (resolved / total * 100) if total > 0 else 0.0
    print(f"I1 (resolution rate): {resolved}/{total} = {rate:.1f}%")
    if total > 0:
        unresolved = sorted(m for m in all_refs if not _module_resolved(m))
        if unresolved:
            print(f"  Unresolved stdlib refs: {unresolved}")

    # I9: per-language resolution rate over the same ground truth, attributed
    # through the owning file's language.
    print("I9 (per-language resolution):")
    lang_rates: list[float] = []
    per_lang_refs: dict[str, set[str]] = {}
    if truth:
        for relpath, mods in truth.items():
            lang = language_for_path(relpath).lower()
            if lang:
                per_lang_refs.setdefault(lang, set()).update(mods)
    else:
        for lang, mods in edge_modules_by_lang.items():
            per_lang_refs.setdefault(lang, set()).update(mods)
    for lang in sorted(per_lang_refs):
        refs = per_lang_refs[lang]
        lang_resolved = sum(1 for mod in sorted(refs) if _module_resolved(mod))
        lang_total = len(refs)
        lang_rate = (lang_resolved / lang_total * 100) if lang_total else 100.0
        lang_rates.append(lang_rate)
        print(f"  {lang}: {lang_resolved}/{lang_total} = {lang_rate:.1f}%")

    if lang_rates:
        i9 = min(lang_rates)
        print(f"I9 (min): {i9:.1f}%")
    else:
        i9 = 100.0
        print(f"I9 (min): {i9:.1f}% (no language-specific ground truth found)")

    # I1-deep: symbol-level resolution — attribute chains the repo actually
    # uses (``os.path.basename``, ``json.dumps``) verified against the deep
    # EXTERNAL_SYMBOL entities the dependency index materialized. Diagnostic
    # only: unresolved chains surface stdlib-table or attribute-var gaps.
    if usage_chains:
        all_chains: set[tuple[str, str]] = set()
        for chains in usage_chains.values():
            all_chains.update(chains)
        deep_resolved = 0
        deep_unresolved: list[str] = []
        for mod, chain in sorted(all_chains):
            qualified = f"{mod}.{chain}"
            if qualified in external_names:
                deep_resolved += 1
            else:
                deep_unresolved.append(qualified)
        deep_total = len(all_chains)
        deep_rate = (deep_resolved / deep_total * 100) if deep_total else 100.0
        print(
            f"I1-deep (symbol resolution): {deep_resolved}/{deep_total} = {deep_rate:.1f}%"
        )
        if deep_unresolved:
            print(f"  Unresolved symbol refs: {deep_unresolved}")

    return rate


def _self_build_artifact() -> tuple[str, str]:
    """Build a small deterministic corpus; return (artifact dir, repo root)."""
    import tempfile

    from benchmarks.lib.corpus import make_python_repo
    from batho.orchestrator.build import BuildOptions, run_build

    tmp = tempfile.mkdtemp(prefix="batho-stdlib-bench-")
    root = make_python_repo(Path(tmp) / "repo", n_files=6)
    result = run_build(BuildOptions(root=root, force_full=True, no_plugins=True, no_progress=True))
    if not result.success:
        raise SystemExit("self-build failed")
    # The reader consumes the committed bundle directory itself, not the
    # `.batho` workspace root — returning the root read zero tables and made
    # the I1 measurement vacuous (0/0).
    return str(root / ".batho" / "artifact"), str(root)


if __name__ == "__main__":
    artifact = sys.argv[1] if len(sys.argv) > 1 else None
    repo = sys.argv[2] if len(sys.argv) > 2 else None
    if artifact is None:
        artifact, repo = _self_build_artifact()
    print("=" * 60)
    print("Batho Stdlib Resolution Benchmark")
    print("=" * 60)
    bench_stdlib_scope_indexing()
    print()
    bench_per_language_table_coverage()
    print()
    bench_stdlib_resolution_rate(artifact, repo)
