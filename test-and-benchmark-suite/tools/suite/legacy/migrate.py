"""tools/suite/migrate.py — W2 physical restructure executor.

One-shot migration: moves/renames every test file per the restructure
plan, rewrites provenance tokens out of symbol names, rewrites imports
and path expressions, migrates fixture/golden data, and writes the seed
``tests/suite_manifest.json``. Kept for reference — the restructure skill
documents the procedure.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .naming import clean_symbol_name
from .restructure_plan import plan_migration

# ---------------------------------------------------------------------------
# data migrations
# ---------------------------------------------------------------------------

FIXTURE_DIR_RENAMES = {
    "arch_graph_002_order": "graph_order",
    "arch_graph_011_exported_symbol": "graph_exported_symbol",
    "arch_graph_012_hierarchy": "graph_hierarchy_resolution",
    "arch_graph_013_reexport_chain": "graph_reexport_chain",
    "arch_graph_014_reexports": "graph_reexports_by_language",
}

GOLDEN_RELOCATIONS = {
    "tests/core/config/golden/effective_env_config.json": "tests/fixtures/golden/config/effective_env_config.json",
    "tests/modules/dependency/golden/arch_dep_011_manifest_parse.json": "tests/fixtures/golden/dependency/manifest_parse.json",
    "tests/mcp/golden/tool_definitions_harness_22.json": "tests/fixtures/golden/mcp/tool_definitions_harness_22.json",
    "tests/golden/golden/metadata_golden.json": "tests/fixtures/golden/metadata/metadata_golden.json",
    "tests/install/fixtures/skills-receipt.json": "tests/fixtures/install/skills-receipt.json",
}

STALE_GOLDENS = ["tests/mcp/golden/legacy_outputs", "tests/mcp/golden/tool_definitions_baseline_27.json", "tests/mcp/golden/allowlist_spec01.json"]

# directories whose resolution target moves (for path-expression rewriting)
MOVED_DIR_MAP = {
    "tests/core/config/golden": "tests/fixtures/golden/config",
    "tests/modules/dependency/golden": "tests/fixtures/golden/dependency",
    "tests/mcp/golden": "tests/fixtures/golden/mcp",
    "tests/golden/golden": "tests/fixtures/golden/metadata",
    "tests/install/fixtures": "tests/fixtures/install",
}

IMPORT_REWRITES = {
    "tests.architecture.finding_registry": "tests.support.architecture.finding_registry",
    "tests.architecture.import_scanner": "tests.support.architecture.import_scanner",
    "tests.determinism.support": "tests.support.determinism",
    "tests.determinism._build_ordered": "tests.support.golden._build_ordered",
    "tests.golden.artifact_bytes": "tests.support.golden.artifact_bytes",
    "tests.golden.harness": "tests.support.golden.harness",
    "tests.golden.regenerate": "tests.support.golden.regenerate",
    "tests.helpers.community_digest": "tests.support.community_digest",
}

# sys.path-hack imports used inside subprocess probes / scripts
IMPORT_REWRITE_TEXTUAL = {
    "from golden.harness import": "from tests.support.golden.harness import",
    "from golden.artifact_bytes import": "from tests.support.golden.artifact_bytes import",
    "from determinism.support import": "from tests.support.determinism import",
    "import golden.harness": "import tests.support.golden.harness",
}


def rewrite_imports(source: str) -> str:
    """Rewrite moved-module imports in *source*."""
    for old, new in sorted(IMPORT_REWRITES.items()):
        source = source.replace(f"from {old} import", f"from {new} import")
        source = source.replace(f"import {old}\n", f"import {new}\n")
        source = source.replace(f"import {old} ", f"import {new} ")
    for old, new in IMPORT_REWRITE_TEXTUAL.items():
        source = source.replace(old, new)
    # _seed_multi_artifact extraction: rewrite import + call sites
    source = source.replace(
        "from tests.cli.test_enrich_modules import _seed_multi_artifact",
        "from tests.support.artifacts import seed_multi_artifact as _seed_multi_artifact",
    )
    return source


def rewrite_fixture_strings(source: str) -> str:
    for old, new in sorted(FIXTURE_DIR_RENAMES.items()):
        source = source.replace(f'"{old}"', f'"{new}"')
    return source


# ---------------------------------------------------------------------------
# path expression rewriting
# ---------------------------------------------------------------------------

PATH_EXPR_RE = re.compile(
    r"Path\(__file__\)"
    r"(?P<chain>(?:\.resolve\(\)|\.parents\[\d+\]|\.parent|\.with_name\(\"[^\"]+\"\))+)"
    r"(?P<tail>(?:\s*/\s*\"[^\"]+\")*)"
)


def _resolve_original(src_file: Path, chain: str, tail: str) -> Path | None:
    """Resolve the path expression against the ORIGINAL file location."""
    base = src_file.parent  # Path(__file__) parent dir — chains start from file
    # chain applies to Path(__file__) itself, so first go to the file then apply
    cursor = src_file
    for m in re.finditer(r"\.parents\[(\d+)\]|\.parent\b|\.with_name\(\"([^\"]+)\"\)|\.resolve\(\)", chain):
        if m.group(0) == ".resolve()":
            continue
        if m.group(1):
            # parents[N] of a file path: parents[0] is the containing dir
            n = int(m.group(1))
            cursor = list(cursor.parents)[n] if n < len(list(cursor.parents)) else cursor
        elif m.group(0) == ".parent":
            cursor = cursor.parent
        elif m.group(2):
            cursor = cursor.parent / m.group(2)
    for seg in re.findall(r'/\s*"([^"]+)"', tail):
        cursor = cursor / seg
    return cursor


def _express(cursor: Path, repo_root: Path) -> str | None:
    """Re-express a resolved path via tests.support.paths constants."""
    try:
        rel = cursor.relative_to(repo_root) if cursor.is_absolute() else cursor
    except ValueError:
        # pre-existing overshoot bugs (e.g. parents[5] meant as repo root):
        # clamp to REPO_ROOT; the expression is always root-intent in practice
        return "REPO_ROOT"
    rel_str = rel.as_posix()
    # moved dirs first
    for old_dir, new_dir in sorted(MOVED_DIR_MAP.items(), key=lambda kv: -len(kv[0])):
        if rel_str == old_dir or rel_str.startswith(old_dir + "/"):
            sub = rel_str[len(old_dir):].lstrip("/")
            target = Path(new_dir) / sub if sub else Path(new_dir)
            rel_str = target.as_posix()
            break

    def join(constant: str, base: str) -> str:
        sub = rel_str[len(base):].lstrip("/")
        if sub in ("", "."):
            return constant
        parts = " / ".join(f'"{p}"' for p in sub.split("/") if p and p != ".")
        return f"{constant} / {parts}" if parts else constant

    if rel_str == "tests/fixtures/golden" or rel_str.startswith("tests/fixtures/golden/"):
        return join("GOLDEN_ROOT", "tests/fixtures/golden")
    if rel_str == "tests/fixtures" or rel_str.startswith("tests/fixtures/"):
        return join("FIXTURES_ROOT", "tests/fixtures")
    if rel_str == "tests" or rel_str.startswith("tests/"):
        return join("TESTS_ROOT", "tests")
    if rel_str in ("", "."):
        return "REPO_ROOT"
    if not rel_str.startswith(".."):
        return join("REPO_ROOT", "")
    return None


def rewrite_path_expressions(source: str, src_file: Path, repo_root: Path) -> tuple[str, list[str]]:
    """Rewrite Path(__file__) chains to constants; returns (source, needed constants)."""
    needed: set[str] = set()
    problems: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        chain = match.group("chain")
        tail = match.group("tail")
        cursor = _resolve_original(src_file, chain, tail)
        if cursor is None:
            problems.append(f"unresolvable: {match.group(0)[:80]}")
            return match.group(0)
        try:
            cursor = cursor.resolve().relative_to(repo_root.resolve())
            cursor = repo_root / cursor
        except (ValueError, OSError):
            pass
        expr = _express(cursor, repo_root)
        if expr is None:
            problems.append(f"outside-repo: {match.group(0)[:80]}")
            return match.group(0)
        const = expr.split(" ")[0]
        needed.add(const)
        return expr

    out = PATH_EXPR_RE.sub(_sub, source)
    for const in ("REPO_ROOT", "TESTS_ROOT", "FIXTURES_ROOT", "GOLDEN_ROOT"):
        out = re.sub(rf"^{const}\s*=\s*{const}\s*\n", "", out, flags=re.M)
        out = re.sub(rf"^{const}\s*=\s*{const}\s*\n", "", out, flags=re.M)
    if needed:
        existing = re.search(r"^from tests\.support\.paths import .*$", out, re.M)
        if existing:
            current = existing.group(0)
            names = current[len("from tests.support.paths import "):].strip()
            have = {n.strip() for n in names.split(",")}
            merged = sorted(have | needed)
            out = out.replace(current, "from tests.support.paths import " + ", ".join(merged))
        else:
            anchored = False
            for pattern in (r"^from pathlib import Path\n", r"^from __future__ import annotations\n"):
                m = re.search(pattern, out, re.M)
                if m:
                    insert = "from tests.support.paths import " + ", ".join(sorted(needed)) + "\n"
                    out = out[: m.end()] + insert + out[m.end():]
                    anchored = True
                    break
            if not anchored:
                # no import anchor: insert after the module docstring if present
                doc = re.match(r'\s*"""(?:[^"\\]|\\.|""(?!"))*"""\n', out)
                anchor = doc.end() if doc else 0
                insert = "\nfrom tests.support.paths import " + ", ".join(sorted(needed)) + "\n"
                out = out[:anchor] + insert + out[anchor:]
    return out, problems


# ---------------------------------------------------------------------------
# symbol renaming
# ---------------------------------------------------------------------------

DEF_RE = re.compile(r"^(?P<indent>\s*)(?P<async>async )?def (?P<name>test_\w+)\(", re.M)
CLASS_RE = re.compile(r"^class (?P<name>Test\w+)(?P<rest>[\(:])", re.M)


def rename_symbols(source: str) -> tuple[str, dict[str, str]]:
    """Strip provenance tokens from test function/class names in source.

    Collision-safe: a rename is skipped when its target name already
    exists in the file or two symbols would collapse onto the same name
    (leftovers are flagged by the naming lint for manual resolution).
    """
    all_defs = [m.group("name") for m in DEF_RE.finditer(source)]
    all_classes = [m.group("name") for m in CLASS_RE.finditer(source)]

    proposals: dict[str, str] = {}
    targets: dict[str, list[str]] = {}
    for old in all_defs + all_classes:
        new = clean_symbol_name(old, is_class=old.startswith("Test") and not old.startswith("test_"))
        if new != old:
            proposals[old] = new
            targets.setdefault(new, []).append(old)

    renames: dict[str, str] = {}
    existing = (set(all_defs) | set(all_classes)) - set(proposals)
    for old, new in sorted(proposals.items()):
        if len(targets[new]) > 1:
            continue  # collision between renamed symbols: keep originals
        if new in existing:
            continue  # target name already taken by an unrenamed symbol
        renames[old] = new

    def _def_sub(match: re.Match[str]) -> str:
        old = match.group("name")
        if old in renames:
            return f"{match.group('indent')}{match.group('async') or ''}def {renames[old]}("
        return match.group(0)

    out = DEF_RE.sub(_def_sub, source)

    def _class_sub(match: re.Match[str]) -> str:
        old = match.group("name")
        if old in renames:
            return f"class {renames[old]}{match.group('rest')}"
        return match.group(0)

    out = CLASS_RE.sub(_class_sub, out)
    # rename references to renamed symbols within the same file
    for old, new in sorted(renames.items()):
        out = re.sub(rf"(?<!def )(?<!class )\b{re.escape(old)}\b", new, out)
    return out, renames


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------

def execute_migration(repo_root: Path, overrides: dict, *, dry_run: bool = False) -> dict:
    entries, problems = plan_migration(repo_root, overrides)
    if problems:
        raise SystemExit("plan problems: " + "; ".join(problems))
    report = {"moved": [], "symbol_renames": {}, "path_problems": {}, "errors": []}

    # 1. data migrations: fixture dir renames
    for old, new in sorted(FIXTURE_DIR_RENAMES.items()):
        src = repo_root / "tests/fixtures/remediation" / old
        dst = repo_root / "tests/fixtures/remediation" / new
        if src.exists():
            if not dry_run:
                shutil.move(str(src), str(dst))
            report["moved"].append((str(src), str(dst)))

    # 2. golden relocations
    for old, new in sorted(GOLDEN_RELOCATIONS.items()):
        src, dst = repo_root / old, repo_root / new
        if src.exists():
            if not dry_run:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
            report["moved"].append((old, new))

    # 3. stale golden deletion
    for stale in STALE_GOLDENS:
        p = repo_root / stale
        if p.exists():
            if not dry_run:
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()

    # 4. test files
    for entry in entries:
        src = repo_root / entry.src
        dst = repo_root / entry.dst
        if not src.exists():
            report["errors"].append(f"missing source: {entry.src}")
            continue
        source = src.read_text(encoding="utf-8")
        source = rewrite_imports(source)
        source = rewrite_fixture_strings(source)
        source, path_problems = rewrite_path_expressions(source, src, repo_root)
        if path_problems:
            report["path_problems"][entry.src] = path_problems
        source, renames = rename_symbols(source)
        if renames:
            report["symbol_renames"][entry.src] = renames
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(source, encoding="utf-8")
            src.unlink()
        report["moved"].append((entry.src, entry.dst))

    return report
