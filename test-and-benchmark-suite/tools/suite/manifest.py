"""tools/suite/manifest.py — validate ``test-and-benchmark-suite/tests/suite_manifest.json``.

The manifest is the single source of truth for suite structure, module
registry, classification, provenance (finding ids + legacy paths), dedupe
resolutions, and split tasks (spec section 5.2/5.4). The one-shot migration
generator lives in ``tools/suite/legacy``; active tooling validates and
refreshes provenance here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

from .contracts import (
    ManifestFileEntry,
    ProvenanceEntry,
    SuiteManifest,
)
from .layout import (
    SUITE_DIR_NAME,
    current_type_for_relative_path,
    scan_roots,
    type_for_relative_path,
)
from .naming import violates_naming

MANIFEST_SCHEMA = "batho.test_suite.manifest.v1"
_CANONICAL_FINDING_RE = re.compile(r"^ARCH(?:-[A-Z0-9]+)+-\d{3}$")

MODULE_REGISTRY: dict[str, dict[str, Any]] = {
    "core": {
        "source_globs": ["batho/core/**", "batho_cli.py"],
        "criticality": "high",
        "coverage_floor": 85,
        "benchmark_required": False,
    },
    "utils": {
        "source_globs": ["batho/utils/**"],
        "criticality": "medium",
        "coverage_floor": 85,
        "benchmark_required": False,
    },
    "modules.extraction": {
        "source_globs": ["batho/modules/extraction/**"],
        "criticality": "high",
        "coverage_floor": 70,
        "benchmark_required": True,
    },
    "modules.graph": {
        "source_globs": ["batho/modules/graph/**"],
        "criticality": "high",
        "coverage_floor": 70,
        "benchmark_required": True,
    },
    "modules.storage": {
        "source_globs": ["batho/modules/storage/**"],
        "criticality": "high",
        "coverage_floor": 75,
        "benchmark_required": True,
    },
    "modules.dependency": {
        "source_globs": ["batho/modules/dependency/**"],
        "criticality": "medium",
        "coverage_floor": 70,
        "benchmark_required": True,
    },
    "modules.compression": {
        "source_globs": ["batho/modules/compression/**"],
        "criticality": "medium",
        "coverage_floor": 75,
        "benchmark_required": True,
    },
    "modules.enrich": {
        "source_globs": ["batho/modules/enrich/**"],
        "criticality": "medium",
        "coverage_floor": 70,
        "benchmark_required": False,
    },
    "modules.integrity": {
        "source_globs": ["batho/modules/integrity/**"],
        "criticality": "medium",
        "coverage_floor": 70,
        "benchmark_required": False,
    },
    "modules.agent_layer": {
        "source_globs": ["batho/modules/agent_layer/**"],
        "criticality": "medium",
        "coverage_floor": 70,
        "benchmark_required": False,
    },
    "mcp": {
        "source_globs": ["batho/mcp/**"],
        "criticality": "high",
        "coverage_floor": 70,
        "benchmark_required": True,
    },
    "sdk": {
        "source_globs": ["sdk/batho_plugin/**"],
        "criticality": "high",
        "coverage_floor": 80,
        "benchmark_required": False,
    },
    "orchestrator": {
        "source_globs": ["batho/orchestrator/**"],
        "criticality": "high",
        "coverage_floor": 75,
        "benchmark_required": True,
    },
    "cli": {
        "source_globs": ["batho/cli/**"],
        "criticality": "medium",
        "coverage_floor": 65,
        "benchmark_required": True,
    },
    "install": {
        "source_globs": ["batho/install/**"],
        "criticality": "medium",
        "coverage_floor": 70,
        "benchmark_required": False,
    },
    "architecture": {
        "source_globs": [],
        "criticality": "medium",
        "coverage_floor": 0,
        "benchmark_required": False,
    },
    "scripts": {
        "source_globs": [
            "scripts/analyze_session.py",
            "scripts/export_devin_session.py",
            "scripts/knowledge_base_ingest.py",
        ],
        "criticality": "low",
        "coverage_floor": 0,
        "benchmark_required": False,
    },
    "packaging": {
        "source_globs": [],
        "criticality": "medium",
        "coverage_floor": 0,
        "benchmark_required": False,
    },
}

# target dir fragment -> module id
DIR_MODULE_MAP = {
    "core/config": "core",
    "core/schemas": "core",
    "core": "core",
    "utils": "utils",
    "modules/extraction": "modules.extraction",
    "modules/graph": "modules.graph",
    "modules/storage": "modules.storage",
    "modules/dependency": "modules.dependency",
    "modules/compression": "modules.compression",
    "modules/enrich": "modules.enrich",
    "modules/integrity": "modules.integrity",
    "modules/agent_layer": "modules.agent_layer",
    "mcp": "mcp",
    "sdk": "sdk",
    "orchestrator": "orchestrator",
    "cli": "cli",
    "install": "install",
    "architecture": "architecture",
    "determinism": "architecture",
    "golden": "modules.graph",
    "scripts": "scripts",
    "packaging": "packaging",
}

_REQUIRED_FILE_KEYS = (
    "type",
    "module",
    "kinds",
    "soft_budget_ms",
    "hard_timeout_ms",
    "provenance",
)


def module_for_path(path: str) -> str:
    parts = path.split("/")
    if type_for_relative_path(path) == "benchmark":
        return "architecture"
    if len(parts) > 3 and parts[0] == SUITE_DIR_NAME and parts[1] == "tests":
        rel = "/".join(parts[3:-1])
    elif len(parts) > 2 and parts[0] == "tests":
        # Legacy pre-wrapper layout, retained for the one-shot migration helpers.
        rel = "/".join(parts[2:-1])
    else:
        rel = "/".join(parts[:-1])
    for frag, module in sorted(DIR_MODULE_MAP.items(), key=lambda kv: -len(kv[0])):
        if rel == frag or rel.startswith(frag + "/"):
            return module
    return "architecture"


def type_for_path(path: str) -> str:
    return type_for_relative_path(path) or "unit"


def _validate_file_entry(
    repo_root: Path,
    rel: str,
    raw_entry: Any,
    modules: dict[str, Any],
) -> list[str]:
    problems: list[str] = []
    if not isinstance(raw_entry, dict):
        return [f"{rel}: entry is not an object"]
    entry = cast(dict[str, Any], raw_entry)
    for key in _REQUIRED_FILE_KEYS:
        if key not in entry:
            problems.append(f"{rel}: missing required key {key}")

    path = repo_root / rel
    if not path.exists():
        problems.append(f"{rel}: manifest file does not exist")
    expected_type = current_type_for_relative_path(rel)
    if expected_type is None:
        problems.append(f"{rel}: outside the test-and-benchmark-suite layout")
    elif entry.get("type") != expected_type:
        problems.append(
            f"{rel}: type {entry.get('type')!r} does not match directory type {expected_type!r}"
        )
    module = entry.get("module")
    if not isinstance(module, str) or module not in modules:
        problems.append(f"{rel}: unknown module {module!r}")
    violations = violates_naming(Path(rel).name)
    if violations:
        problems.append(f"{rel}: naming violations {', '.join(violations)}")

    provenance = entry.get("provenance")
    if isinstance(provenance, dict):
        for fid in provenance.get("finding_ids", []):
            if not isinstance(fid, str) or not _CANONICAL_FINDING_RE.fullmatch(fid):
                problems.append(f"{rel}: non-canonical finding id {fid!r}")
    elif "provenance" in entry:
        problems.append(f"{rel}: provenance is not an object")

    for key in ("soft_budget_ms", "hard_timeout_ms"):
        value = entry.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            problems.append(f"{rel}: {key} must be a positive number")
    return problems


def validate_manifest(repo_root: Path, manifest_path: Path) -> list[str]:
    """Return deterministic validation problems for *manifest_path*."""
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"manifest unreadable: {exc}"]
    if not isinstance(payload, dict):
        return ["manifest root is not an object"]
    manifest = cast(dict[str, Any], payload)
    problems: list[str] = []
    if manifest.get("schema") != MANIFEST_SCHEMA:
        problems.append(f"schema mismatch: {manifest.get('schema')!r}")

    modules_raw = manifest.get("modules")
    modules: dict[str, Any] = (
        cast(dict[str, Any], modules_raw) if isinstance(modules_raw, dict) else {}
    )
    if not modules:
        problems.append("modules registry missing/empty")
    for module_id, meta in sorted(modules.items()):
        if not isinstance(meta, dict):
            problems.append(f"module {module_id}: entry is not an object")
            continue
        for key in (
            "source_globs",
            "criticality",
            "coverage_floor",
            "benchmark_required",
        ):
            if key not in meta:
                problems.append(f"module {module_id}: missing {key}")
    for module_id in sorted(MODULE_REGISTRY):
        if module_id not in modules:
            problems.append(f"module registry missing module {module_id}")

    files_raw = manifest.get("files")
    files: dict[str, Any] = (
        cast(dict[str, Any], files_raw) if isinstance(files_raw, dict) else {}
    )
    if not files:
        problems.append("files mapping missing/empty")
    for rel, raw_entry in sorted(files.items()):
        problems.extend(_validate_file_entry(repo_root, rel, raw_entry, modules))

    known = manifest.get("known_failures", {})
    if isinstance(known, dict):
        for nodeid in sorted(known):
            file_part = str(nodeid).split("::")[0]
            if not (repo_root / file_part).exists():
                problems.append(f"known failure references missing file: {file_part}")
    else:
        problems.append("known_failures is not an object")
    return sorted(problems)


def refresh_provenance(repo_root: Path, manifest_path: Path) -> SuiteManifest:
    """Union migration-time provenance with ids cited in current file bodies.

    The migration captures provenance once; replacement probes and new tests
    cite finding ids in docstrings/xfail markers afterwards. This refresh
    keeps the manifest truthful without discarding legacy-path lineage.
    Returns the updated manifest (also written back to *manifest_path*).
    """
    from .inventory import scan_file

    manifest = cast(
        SuiteManifest, json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    files = manifest.get("files", {})
    for rel in sorted(p for p in files if not (repo_root / p).exists()):
        del files[rel]
    present = sorted(
        path
        for root in scan_roots(repo_root)
        if root.exists()
        for path in root.rglob("test_*.py")
        if "fixtures" not in path.relative_to(root).parts
    )
    for path in present:
        rel = path.relative_to(repo_root).as_posix()
        if rel in files:
            continue
        ttype = type_for_path(rel)
        prov: ProvenanceEntry = {
            "finding_ids": [],
            "tasks": [],
            "specs": [],
            "legacy_paths": [],
        }
        files[rel] = {
            "type": ttype,
            "module": module_for_path(rel),
            "kinds": [],
            "soft_budget_ms": {"unit": 250, "integration": 5000, "benchmark": 2000}[
                ttype
            ],
            "hard_timeout_ms": {
                "unit": 5000,
                "integration": 120000,
                "benchmark": 30000,
            }[ttype],
            "provenance": prov,
        }
    for rel in sorted(files):
        entry: ManifestFileEntry = files[rel]
        path = repo_root / rel
        if not path.exists():
            continue
        facts = scan_file(path, repo_root)
        prov = entry["provenance"]
        prov["finding_ids"] = sorted(
            set(prov.get("finding_ids", [])) | facts.finding_ids
        )
    manifest["files"] = dict(sorted(files.items()))
    manifest_path.write_text(
        json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest
