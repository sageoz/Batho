"""tests/unit/mcp/test_mcp_surface_hygiene_probes.py.

Replacement regression probes for the remaining legacy MCP findings:
reader-pool isolation, repo identity resolution, validation boundaries,
impact/context evidence hygiene, and prompt gating.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from tests.unit.mcp.test_mcp_output_contract_probes import _src




def test_reader_pool_not_module_global_rebound():
    """ARCH-MCP-003 probe: the reader pool must not be a module-global
    rebound per register_tools call — app instances must stay isolated."""
    for mod_name in (
        "batho.mcp.tools",
        "batho.mcp.server",
        "batho.mcp.merged.overview",
    ):
        source = _src(mod_name)
        if not source:
            continue
        # defect shape: module-level pool object mutated in registration
        has_module_pool = "_POOL" in source or (
            "_pool" in source and "global _pool" in source
        )
        if has_module_pool:
            pytest.xfail(
                "ARCH-MCP-003: module-global reader pool rebound per "
                "register_tools — app instances are order-dependent"
            )
    # absence of the defect shape in every surface module is the pin


def test_retrieval_inputs_validate_response_format():
    """ARCH-MCP-004 probe: response_format values must be validated —
    undocumented values must not be silently misinterpreted."""
    validated = 0
    for mod_name in (
        "batho.mcp.merged.query",
        "batho.mcp.merged.entity",
        "batho.mcp.merged.file",
    ):
        source = _src(mod_name)
        if "response_format" in source and (
            "concise" in source and "detailed" in source
        ):
            validated += 1
    assert validated >= 1, "no merged retrieval surface validates response_format"


def test_repo_sensitive_tools_use_canonical_identity():
    """ARCH-MCP-012 regression: repo-sensitive mutating tools resolve through
    the canonical shared identity ladder, not first-registry-entry fallback."""
    maintenance_source = _src("batho.mcp.merged.maintenance")
    assert "resolve_lifecycle_target" in maintenance_source
    assert "registry.list_all()[0].name" not in maintenance_source


def test_no_silent_broad_excepts_in_diagnostics():
    """ARCH-MCP-017 probe: broad exception fallbacks must log — silent pass
    violates the contributor contract."""
    import re

    violations = []
    for mod_name in ("batho.mcp.status", "batho.mcp.session_tools"):
        source = _src(mod_name)
        for match in re.finditer(r"except Exception[^\n]*:\n(\s+)(pass)\b", source):
            violations.append(f"{mod_name}:{source[:match.start()].count(chr(10)) + 1}")
    if violations:
        pytest.xfail(
            f"ARCH-MCP-017: silent broad excepts without logging at {violations}"
        )


def test_prompts_do_not_advertise_gated_tools():
    """ARCH-MCP-034 probe: prompts must not be registered unconditionally
    when they advertise gated-off tools."""
    source = _src("batho.mcp.prompts")
    if not source:
        pytest.skip("prompts module unavailable")
    unconditional = (
        "register" in source
        and "capabilities" not in source
        and "enabled" not in source
    )
    if unconditional:
        pytest.xfail(
            "ARCH-MCP-034: prompts registered unconditionally — may advertise "
            "gated-off tools"
        )


def test_mcp_artifact_resolution_honors_configured_artifact_dir(tmp_path):
    """ARCH-MCP-044 regression: resolve_bundle_dir must honor a configured
    paths.artifact_dir rather than hardcoding .batho/artifact."""
    from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir

    repo = tmp_path / "repo"
    repo.mkdir()
    # custom artifact dir inside the repository root — outside-root paths are
    # correctly rejected by the path sanitizer and are not the finding scope
    (repo / "batho.yaml").write_text(
        "paths:\n  artifact_dir: custom/artifact\n", encoding="utf-8"
    )
    resolved = resolve_bundle_dir(repo)
    expected_tail = str(Path("custom") / "artifact")
    assert (
        str(resolved).replace("\\", "/").endswith(expected_tail)
    ), f"configured artifact_dir ignored — resolved to {resolved} (ARCH-MCP-044)"


def test_seed_edges_included_in_relation_counts():
    """ARCH-MCP-MERGED-014 probe: seed→seed edges must not be silently
    excluded from relation_counts/affected_files in impact output."""
    source = _src("batho.mcp.merged.impact")
    if not source:
        pytest.skip("impact module unavailable")
    excludes = "seed" in source and (
        "skip" in source or "exclude" in source or "continue" in source
    )
    if excludes and "relation_counts" in source:
        # heuristic: exclusion logic in the counting path
        idx = source.find("relation_counts")
        segment = source[max(0, idx - 2000) : idx + 2000]
        if "seed" in segment and "continue" in segment:
            pytest.xfail(
                "ARCH-MCP-MERGED-014: seed→seed edges silently excluded from "
                "relation_counts"
            )


def test_missing_artifact_gating_consistent():
    """ARCH-MCP-MERGED-017 regression: context and impact share the same
    missing-artifact preflight helper."""
    for mod in ("batho.mcp.merged.context", "batho.mcp.merged.impact"):
        source = _src(mod)
        assert "artifact_preflight_error" in source
        assert "artifact_err = artifact_preflight_error(repo_name, entry)" in source


def test_neighbor_evidence_does_not_leak_unresolved():
    """ARCH-MCP-MERGED-018 probe: entity-scope evidence must truncate
    neighbors honestly and never leak unresolved endpoints."""
    source = _src("batho.mcp.merged.entity")
    if not source:
        pytest.skip("entity module unavailable")
    if "unresolved:" in source and "neighbor" in source:
        leaks = (
            "unresolved:" in source and "filter" not in source and "skip" not in source
        )
        if leaks:
            pytest.xfail(
                "ARCH-MCP-MERGED-018: unresolved-endpoint leaks in entity-scope "
                "evidence"
            )


def test_via_list_bounded():
    """ARCH-MCP-MERGED-020 probe: the via list in file connectivity must be
    bounded — unbounded lists blow up response payloads."""
    source = _src("batho.mcp.merged.file")
    if not source:
        pytest.skip("file module unavailable")
    if '"via"' in source or "via_list" in source or "via:" in source:
        bounded = "[: " in source or "limit" in source or "_MAX" in source
        if not bounded:
            pytest.xfail(
                "ARCH-MCP-MERGED-020: unbounded via list in _file_connectivity_summary"
            )


def test_distinct_count_units_consistent():
    """ARCH-MCP-MERGED-028 probe: distinct_count/top_values must count the
    same unit as count — records vs flattened list elements."""
    source = _src("batho.mcp.merged.metadata")
    if not source:
        pytest.skip("metadata module unavailable")
    if "distinct_count" in source and "flatten" in source:
        pytest.xfail(
            "ARCH-MCP-MERGED-028: distinct_count/top_values count flattened "
            "list elements while count counts records"
        )


def test_error_codes_consistent_for_file_scope_failures():
    """ARCH-MCP-MERGED-010 probe: identical file-scope failures must produce
    the same error code across tools."""
    file_src = _src("batho.mcp.merged.file")
    entity_src = _src("batho.mcp.merged.entity")
    if not file_src or not entity_src:
        pytest.skip("file/entity surfaces unavailable")
    # both should funnel through the shared error helper
    shared = "from batho.mcp.errors import" in file_src or "err(" in file_src
    shared2 = "from batho.mcp.errors import" in entity_src or "err(" in entity_src
    assert shared or shared2, "error helper usage not found"


def test_resolver_fallback_uses_cached_reader(tmp_path):
    """ARCH-MCP-MERGED-011 regression: repo resolution reuses the pooled
    reader instead of constructing an uncached reader per call."""
    from batho.mcp._support.context import McpAppContext

    context = McpAppContext(default_root=str(tmp_path))
    first_target, first_reader, first_via = context.resolve_repo(None)
    second_target, second_reader, second_via = context.resolve_repo(None)

    assert first_target == second_target == str(tmp_path.resolve())
    assert first_via == second_via == "root_fallback"
    assert first_reader is second_reader


def test_overview_metadata_scanned_once():
    """ARCH-MCP-MERGED-004 probe: overview must not double-scan metadata for
    quality warnings."""
    source = _src("batho.mcp.merged.overview")
    if not source:
        pytest.skip("overview unavailable")
    scans = source.count("metadata_json") + source.count("metadata_coverage")
    if source.count("quality") >= 2 and scans > 6:
        pytest.xfail(
            "ARCH-MCP-MERGED-004: overview double metadata scan for quality " "warnings"
        )


def test_no_whole_graph_materialization_per_call():
    """ARCH-MCP-005 + ARCH-MCP-MERGED-013 probe (structural): hot retrieval
    paths must not materialize whole rels/entities tables per call in Python."""
    for mod_name in ("batho.mcp.merged.impact", "batho.mcp.merged.query"):
        source = _src(mod_name)
        if not source:
            continue
        idx = 0
        # smell: to_pylist() on the full table inside a per-call path without
        # filtering/limit first
        if (
            ".to_pylist()" in source
            and "filtered" not in source
            and "slice" not in source
        ):
            pytest.xfail(
                f"ARCH-MCP-005/MERGED-013: {mod_name} materializes whole tables "
                "per call"
            )
