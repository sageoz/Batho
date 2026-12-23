"""tools/suite/legacy/manifest_seed.py — one-shot manifest generator (W2).

Kept alongside the restructure executor for reference; excluded from active
quality gates. Active tooling validates and refreshes the manifest through
``tools.suite.manifest``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from ..contracts import MigrationReport, PlanEntry, SuiteManifest

# split tasks deferred during W2 (spec section 6.4): catch-all files keep a
# behaviour-family name and carry this follow-up
SPLIT_TASKS = [
    {
        "file": "tests/integration/modules/extraction/test_extraction_extractor_edge_cases.py",
        "into": [
            "test_extraction_python_queries.py",
            "test_extraction_typescript_accessors.py",
            "test_extraction_csharp_inheritance.py",
        ],
        "reason": "review-round catch-all (8 fix themes)",
    },
    {
        "file": "tests/unit/modules/extraction/test_extraction_scope_collision.py",
        "into": ["test_extraction_scope_name_collision.py", "test_extraction_ast_cache_variant.py"],
        "reason": "review-round catch-all (2 fix themes)",
    },
    {
        "file": "tests/integration/mcp/test_mcp_parsing_config.py",
        "into": ["per-behaviour test_mcp_* files"],
        "reason": "review-fix catch-all (3 fix themes)",
    },
    {
        "file": "tests/unit/mcp/test_mcp_stub_resolution.py",
        "into": ["per-behaviour test_mcp_* files"],
        "reason": "review-round catch-all (3 fix themes)",
    },
    {
        "file": "tests/unit/mcp/test_mcp_legacy_type_normalization.py",
        "into": ["per-behaviour test_mcp_* files"],
        "reason": "review-round catch-all (3 fix themes)",
    },
]


def generate_manifest(
    repo_root: Path,
    migration_report: MigrationReport,
    plan_entries: Sequence[PlanEntry],
) -> SuiteManifest:
    """Build the manifest from the executed migration."""
    from ..manifest import MODULE_REGISTRY, module_for_path, type_for_path

    src_to_dst = {src: dst for src, dst in migration_report["moved"]}
    finding_by_dst: dict[str, list[str]] = {}
    legacy_by_dst: dict[str, list[str]] = {}
    module_by_dst: dict[str, str] = {}
    for plan in plan_entries:
        dst = src_to_dst.get(plan.src, plan.dst)
        finding_by_dst[dst] = sorted(plan.finding_ids)
        legacy_by_dst[dst] = [plan.src]
        module_by_dst[dst] = plan.module

    files: dict[str, dict] = {}
    test_files = sorted(
        p
        for base in ("unit", "integration", "benchmark")
        for p in (repo_root / "tests" / base).rglob("test_*.py")
    )
    for path in test_files:
        rel = path.relative_to(repo_root).as_posix()
        module = module_by_dst.get(rel) or module_for_path(rel)
        file_type = type_for_path(rel)
        file_entry: dict = {
            "type": file_type,
            "module": module,
            "kinds": [],
            "soft_budget_ms": {"unit": 250, "integration": 5000, "benchmark": 2000}[file_type],
            "hard_timeout_ms": {"unit": 5000, "integration": 120000, "benchmark": 30000}[file_type],
            "provenance": {
                "finding_ids": finding_by_dst.get(rel, []),
                "tasks": [],
                "specs": [],
                "legacy_paths": legacy_by_dst.get(rel, []),
            },
        }
        files[rel] = file_entry

    return {
        "schema": "batho.test_suite.manifest.v1",
        "generated_at": "2026-12-21T00:00:00Z",
        "modules": dict(sorted(MODULE_REGISTRY.items())),
        "files": dict(sorted(files.items())),
        "dedupe": [],
        "removed_tests": [],
        "split_tasks": SPLIT_TASKS,
        "retired_findings": {},
    }


def write_manifest(repo_root: Path, manifest: SuiteManifest) -> Path:
    path = repo_root / "tests" / "suite_manifest.json"
    path.write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return path
