"""tools/suite/deadcode.py — dead/deprecated code and dead-test detection.

Design, informed by published tool benchmarks (see references in
``deprecation-playbook.md``): purely textual dead-code linters (vulture,
deadcode) measure poorly on real repos — independent hand-checks find most
findings are not removable. Graph reachability is the stronger signal, so the
primary detector dogfoods Batho's own artifact: usage edges (CALLS/READS/
INHERITS/USES) in ``rels_views`` decide which production symbols any code
reaches. Zero-caller detection naturally implements root-only semantics — a
dead region's entry point has no callers while its victims do — matching the
noise-reduction strategy of graph-based detectors (rgctl, code-graph-rag).

Findings are a review queue, never a delete list: dynamic dispatch, MCP tool
registration, and external SDK consumers are invisible to any static graph.
Confidence tiers separate acting-now from review-carefully.

Outputs ``reports/suite/dead-code.json`` (schema ``batho.suite.deadcode.v1``),
deterministic for identical artifact + source state.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

DEADCODE_SCHEMA = "batho.suite.deadcode.v1"

_USAGE_RELATIONS = frozenset({"CALLS", "READS", "INHERITS", "USES"})
_CODE_ENTITY_TYPES = frozenset({"FUNCTION", "METHOD", "CLASS", "CONSTRUCTOR"})
_PRODUCTION_PREFIXES = ("batho/", "sdk/", "batho_cli.py")
_TEST_PREFIX = "test-and-benchmark-suite/"
_DEPRECATION_RE = re.compile(r"\bdeprecated\b|\bDEPRECATED\b|DeprecationWarning", re.IGNORECASE)
_TEST_PIN_RE = re.compile(
    r"@pytest\.mark\.(xfail|skip)\s*(?:\((?P<args>[^\n]*)\))?"
)

# dunder methods are invoked implicitly by the runtime — never dead-code candidates
_DUNDER_RE = re.compile(r"^__\w+__$")


def _is_production(path: str) -> bool:
    return path.startswith(_PRODUCTION_PREFIXES) and not path.startswith(_TEST_PREFIX)


def _is_test(path: str) -> bool:
    return path.startswith(_TEST_PREFIX)


def _is_private(name: str) -> bool:
    return name.startswith("_") and not _DUNDER_RE.match(name)


def _load_entities(reader: Any) -> list[dict[str, Any]]:
    table = reader.read_table("agent_views")
    rows = table.to_pylist()
    return [row for row in rows if row.get("entity_type") in _CODE_ENTITY_TYPES]


def _load_usage_edges(reader: Any) -> list[dict[str, Any]]:
    table = reader.read_table("rels_views")
    rows = table.to_pylist()
    return [row for row in rows if row.get("relation_type") in _USAGE_RELATIONS]


def scan_deprecations(repo_root: Path) -> list[dict[str, Any]]:
    """Scan production sources for deprecation markers, sorted deterministically."""
    findings: list[dict[str, Any]] = []
    for prefix in ("batho", "sdk"):
        root = repo_root / prefix
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.py")):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            rel = str(path.relative_to(repo_root))
            for lineno, line in enumerate(lines, start=1):
                if _DEPRECATION_RE.search(line):
                    findings.append(
                        {
                            "file": rel,
                            "line": lineno,
                            "marker": line.strip()[:160],
                        }
                    )
    cli = repo_root / "batho_cli.py"
    if cli.exists():
        for lineno, line in enumerate(
            cli.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if _DEPRECATION_RE.search(line):
                findings.append(
                    {"file": "batho_cli.py", "line": lineno, "marker": line.strip()[:160]}
                )
    return findings


def scan_test_pins(repo_root: Path) -> list[dict[str, Any]]:
    """Inventory unconditional xfail/skip pins in tests — research shows disabled
    tests rarely return, so they are review-queue candidates, not noise."""
    pins: list[dict[str, Any]] = []
    tests_root = repo_root / _TEST_PREFIX
    if not tests_root.exists():
        return pins
    for path in sorted(tests_root.rglob("test_*.py")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        rel = str(path.relative_to(repo_root))
        for lineno, line in enumerate(lines, start=1):
            match = _TEST_PIN_RE.search(line)
            if not match:
                continue
            args = match.group("args") or ""
            if "condition" in args or re.search(r"\bif\b", args):
                kind = f"conditional_{match.group(1)}"
            else:
                kind = match.group(1)
            reason_match = re.search(r"reason\s*=\s*[\"']([^\"']+)[\"']", args)
            pins.append(
                {
                    "file": rel,
                    "line": lineno,
                    "kind": kind,
                    "reason": (reason_match.group(1)[:120] if reason_match else ""),
                }
            )
    return pins


def analyze_deadcode(repo_root: Path, artifact_dir: Path | None = None) -> dict[str, Any]:
    """Run all detectors and return the deadcode payload (not yet written)."""
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
    from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir

    artifact = artifact_dir or resolve_bundle_dir(repo_root)
    payload: dict[str, Any] = {
        "schema": DEADCODE_SCHEMA,
        "artifact": {"path": str(artifact), "available": False, "fresh": False},
        "summary": {},
        "findings": [],
        "deprecations": [],
        "test_pins": [],
    }

    payload["deprecations"] = scan_deprecations(repo_root)
    payload["test_pins"] = scan_test_pins(repo_root)

    graph_findings: list[dict[str, Any]] = []
    artifact_ok = artifact.exists() and (artifact / "meta.json").exists()
    if artifact_ok:
        try:
            reader = BathoBundleReader(artifact)
            meta = json.loads((artifact / "meta.json").read_text(encoding="utf-8"))
            payload["artifact"].update(
                {
                    "available": True,
                    "generation": meta.get("generation"),
                    "updated_at": meta.get("updated_at"),
                }
            )
            tracking = reader.get_all_file_tracking()
            file_paths = {
                int(record["file_id"]): path
                for path, record in tracking.items()
                if isinstance(record, dict) and "file_id" in record
            }
            entities = _load_entities(reader)
            edges = _load_usage_edges(reader)
            payload["artifact"]["fresh"] = _artifact_fresh(repo_root, meta)
            production_files = {
                path for path in file_paths.values() if _is_production(path)
            }
            graph_findings = build_graph_findings(
                entities,
                edges,
                file_paths,
                repo_root=repo_root,
                entry_roots=frozenset(parse_console_script_roots(repo_root)),
                textual_usage=build_textual_usage(repo_root, production_files),
                decorated=frozenset(
                    collect_decorated_symbols(repo_root, production_files)
                ),
            )
        except Exception as exc:  # artifact unreadable — degrade, never abort
            payload["artifact"]["error"] = f"{type(exc).__name__}: {exc}"
    else:
        payload["artifact"]["error"] = "artifact missing — run `batho build` on this repo"

    payload["findings"] = sorted(
        graph_findings, key=lambda f: (f["kind"], f["file"], f["line"], f["symbol"])
    )
    counts: dict[str, int] = {}
    for finding in payload["findings"]:
        counts[finding["kind"]] = counts.get(finding["kind"], 0) + 1
    payload["summary"] = {
        **{kind: counts.get(kind, 0) for kind in sorted(counts)},
        "deprecated_markers": len(payload["deprecations"]),
        "test_pins": len(payload["test_pins"]),
        "unconditional_test_pins": sum(
            1
            for pin in payload["test_pins"]
            if pin["kind"] in ("xfail", "skip")
        ),
    }
    return payload


def _artifact_fresh(repo_root: Path, meta: dict[str, Any]) -> bool:
    """Artifact is fresh when its update timestamp is newer than every
    production source file's mtime (a stale graph yields stale findings)."""
    from datetime import datetime, timezone

    updated_raw = meta.get("updated_at")
    if not updated_raw:
        return False
    try:
        updated = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    newest_source = 0.0
    for prefix in ("batho", "sdk"):
        root = repo_root / prefix
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            try:
                newest_source = max(newest_source, path.stat().st_mtime)
            except OSError:
                continue
    return updated.timestamp() >= newest_source


def parse_console_script_roots(repo_root: Path) -> set[str]:
    """Entry-point function names declared in ``[project.scripts]`` —
    invoked by the packaging layer, invisible to any static graph."""
    try:
        import tomllib
    except ImportError:  # pragma: no cover — py312 always ships tomllib
        return set()
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.exists():
        return set()
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    roots: set[str] = set()
    for target in (data.get("project", {}).get("scripts", {}) or {}).values():
        if ":" in str(target):
            roots.add(str(target).rsplit(":", 1)[-1].split("[")[0])
    return roots


def build_textual_usage(
    repo_root: Path, production_files: set[str]
) -> dict[str, dict[str, int]]:
    """Map identifier -> set of production files mentioning it (word-boundary,
    definition-agnostic). Graph extraction misses registration-by-reference
    patterns (``set_defaults(func=cmd_x)``, dynamic dispatch); textual evidence
    is the overapproximating safety net that keeps precision high — a candidate
    mentioned anywhere else in production is never reported."""
    usage: dict[str, set[str]] = {}
    for rel in sorted(production_files):
        path = repo_root / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        counts: dict[str, int] = {}
        for token in re.findall(r"[A-Za-z_]\w*", text):
            counts[token] = counts.get(token, 0) + 1
        for token, count in counts.items():
            usage.setdefault(token, {})[rel] = count
    return usage


def collect_decorated_symbols(
    repo_root: Path, production_files: set[str]
) -> set[tuple[str, str]]:
    """(file, name) pairs carrying decorators — pydantic validators, FastMCP
    tools, argparse actions, property getters: all invoked through frameworks
    rather than direct calls, so the graph can never prove them live."""
    import ast

    decorated: set[tuple[str, str]] = set()
    for rel in sorted(production_files):
        path = repo_root / rel
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.decorator_list:
                    decorated.add((rel, node.name))
    return decorated


def build_graph_findings(
    entities: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    file_paths: dict[int, str],
    *,
    repo_root: Path | None = None,
    entry_roots: frozenset[str] = frozenset(),
    textual_usage: dict[str, dict[str, int]] | None = None,
    decorated: frozenset[tuple[str, str]] = frozenset(),
) -> list[dict[str, Any]]:
    """Classify production entities by usage-edge provenance.

    Every usage edge targeting an entity is usage evidence (overapproximate by
    design: fewer false positives at the cost of some false negatives, matching
    the published consensus for review-queue detectors).
    """
    usage_by_target: dict[str, dict[str, int]] = {}
    for edge in edges:
        target = str(edge.get("target_id", ""))
        source_file = file_paths.get(edge.get("file_id") or -1, "")
        bucket = "test" if _is_test(source_file) else ("production" if _is_production(source_file) else "other")
        entry = usage_by_target.setdefault(target, {"test": 0, "production": 0, "other": 0})
        entry[bucket] += 1

    findings: list[dict[str, Any]] = []
    for entity in entities:
        file_path = file_paths.get(entity.get("file_id") or -1, "")
        if not _is_production(file_path):
            continue
        if repo_root is not None and not (repo_root / file_path).exists():
            # ghost entity: the artifact indexed a file deleted since the last
            # build — stale graphs must never produce phantom findings
            continue
        name = str(entity.get("name", ""))
        base_name = re.sub(r"_\[[0-9a-f]{6}\]$", "", name)
        lookup_name = base_name.rsplit(".", 1)[-1]
        if _DUNDER_RE.match(base_name):
            continue
        if base_name in entry_roots or lookup_name in entry_roots:
            continue
        if textual_usage is not None:
            mentions = textual_usage.get(lookup_name, {})
            other_file_mentions = any(
                rel != file_path and count > 0 for rel, count in mentions.items()
            )
            own_file_references = mentions.get(file_path, 0) >= 2
            if other_file_mentions or own_file_references:
                continue
        entity_id = str(entity.get("entity_id", ""))
        usage = usage_by_target.get(entity_id, {"test": 0, "production": 0, "other": 0})
        if usage["production"] > 0 or usage["other"] > 0:
            continue
        private = _is_private(lookup_name)
        is_decorated = (file_path, lookup_name) in decorated
        if usage["test"] > 0:
            kind = "test_only_symbol"
            confidence = "medium"
            detail = "used only from tests — no production caller"
        elif private:
            kind = "zero_caller_nonpublic"
            confidence = "low" if is_decorated else "high"
            detail = (
                "decorated non-public symbol with zero usage edges — possible "
                "framework-invoked registration"
                if is_decorated
                else "non-public symbol with zero usage edges in the graph"
            )
        else:
            kind = "zero_caller_public"
            confidence = "low"
            detail = (
                "decorated public symbol with zero internal callers — likely "
                "framework-invoked"
                if is_decorated
                else "public symbol with zero internal callers — may be an intentional API seam"
            )
        findings.append(
            {
                "kind": kind,
                "confidence": confidence,
                "detector": "graph",
                "symbol": str(entity.get("fqn") or base_name),
                "name": base_name,
                "lookup_name": lookup_name,
                "entity_type": str(entity.get("entity_type", "")),
                "file": file_path,
                "line": int(entity.get("start_line") or 0),
                "detail": detail,
            }
        )
    return findings


def write_deadcode_report(
    repo_root: Path, out_path: Path, artifact_dir: Path | None = None
) -> Path:
    payload = analyze_deadcode(repo_root, artifact_dir=artifact_dir)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return out_path
