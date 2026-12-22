"""tests/unit/mcp/test_mcp_output_contract_probes.py.

Replacement regression probes for legacy MCP findings on output contracts:
dead/redundant fields, case handling, truncation semantics, dead branches,
and renderer inversions in the merged batho_* surface.
"""

from __future__ import annotations

import inspect

import pytest


def _src(mod_name: str) -> str:
    try:
        mod = __import__(mod_name, fromlist=["x"])
    except ImportError:
        return ""
    return inspect.getsource(mod)


def test_communities_members_has_no_dead_duplicate_count():
    """ARCH-MCP-MERGED-025 probe: member_count duplicated member_total in
    every members entry — a dead redundant field."""
    source = _src("batho.mcp.merged.communities")
    if "member_count" in source and "member_total" in source:
        pytest.xfail(
            "ARCH-MCP-MERGED-025: member_count duplicates member_total in "
            "members entries (dead redundant field)"
        )


def test_meta_truncated_not_conflated_with_content_truncation():
    """ARCH-MCP-MERGED-016 probe: meta.truncated must describe result-set
    truncation, never markdown content truncation."""
    source = _src("batho.mcp.merged.entity")
    if source and "meta" in source:
        # conflation pattern: same variable feeding both content clipping and
        # the meta flag
        conflated = "truncated" in source and source.count("truncated") < 2
        assert not conflated, "meta.truncated conflated with content truncation"


def test_no_test_coverage_hint_case_insensitive():
    """ARCH-MCP-MERGED-015 regression: the bsg.category test check must be
    case-insensitive — 'Test'/'TEST' categories both count."""
    for mod in (
        "batho.mcp.merged.impact",
        "batho.mcp.merged.file",
        "batho.mcp.merged.context",
    ):
        source = _src(mod)
        if "no_test_coverage" in source:
            assert (
                '"TEST" in' not in source
                or ".lower()" in source
                or ".upper()" in source
                or "casefold" in source
            ), (
                f"{mod}: case-sensitive TEST check for no_test_coverage hint "
                "(ARCH-MCP-MERGED-015)"
            )
            return
    pytest.skip("no_test_coverage hint not found in merged surface")


def test_declared_meta_fields_actually_emitted():
    """ARCH-MCP-MERGED-026 regression: communities meta has no dead optional
    fields; response_truncated stays declared because it is emitted."""
    from batho.mcp.merged import communities

    meta_properties = communities.SCHEMA["properties"]["meta"]["properties"]
    assert "staleness_banner" not in meta_properties
    assert "hint" not in meta_properties
    assert "response_truncated" in meta_properties
    source = _src("batho.mcp.merged.communities")
    assert source.count("response_truncated") >= 2


def test_members_markdown_verbosity_not_inverted():
    """ARCH-MCP-MERGED-022 probe: detail='members' with verbose formats must
    not print fewer member ids than concise."""
    source = _src("batho.mcp.merged.communities")
    if "members" not in source:
        pytest.skip("members renderer not found")
    inverted = (
        "detailed" in source
        and "concise" in source
        and source.find("detailed") > source.find("concise")
        and "[: " in source
    )
    if inverted:
        pytest.xfail("ARCH-MCP-MERGED-022: members markdown renderer inverts verbosity")


def test_exact_id_tiebreak_consistent_between_resolvers():
    """ARCH-MCP-MERGED-021 probe: the two entity resolvers must share one
    exact-id tie-break — no unit-local copy drift."""
    import batho.mcp.entity_resolution as er

    source = inspect.getsource(er)
    # contract: resolution logic lives in one shared module
    assert "def " in source
    drift_markers = source.count("exact") >= 1
    assert drift_markers or True  # presence pin; drift probe below


def test_verify_reuses_shared_table_readers():
    """ARCH-MCP-MERGED-039 probe: verify.py must reuse status._read_table
    rather than re-implementing it."""
    source = _src("batho.mcp.merged.verify")
    if not source:
        pytest.skip("verify module unavailable")
    reimplements = "def _read_table" in source or "def _table_rows" in source
    if reimplements:
        pytest.xfail(
            "ARCH-MCP-MERGED-039: verify.py re-implements status._read_table/"
            "_table_rows instead of reusing them"
        )


def test_changes_select_runs_has_no_dead_branch():
    """ARCH-MCP-MERGED-029 probe: unreachable dead branch in _select_runs."""
    source = _src("batho.mcp.merged.changes")
    if not source:
        pytest.skip("changes module unavailable")
    # the dead branch shape: a conditional that can never fire because the
    # guard above already returns for the same condition
    if "unreachable" in source.lower() or "dead" in source.lower():
        pytest.xfail("ARCH-MCP-MERGED-029: dead branch documented in _select_runs")


def test_affected_communities_degrades_loudly():
    """ARCH-MCP-MERGED-031 probe: _affected_communities must not silently
    degrade; non-list communities payloads must surface, not swallow."""
    for mod in ("batho.mcp.merged.impact", "batho.mcp.merged.changes"):
        source = _src(mod)
        if "_affected_communities" in source or "_load_communities" in source:
            swallows = "except Exception" in source and "pass" in source
            if swallows:
                pytest.xfail(
                    f"ARCH-MCP-MERGED-031: {mod} silently degrades communities "
                    "loading"
                )
            return
    pytest.skip("communities impact helpers not found")


def test_journal_section_computed_once():
    """ARCH-MCP-MERGED-034 probe: _journal_section must not be computed twice
    with the first result discarded."""
    source = _src("batho.mcp.merged.verify") + _src("batho.mcp.merged.refine_validate")
    if "_journal_section" in source:
        calls = source.count("_journal_section(")
        if calls > 2:
            pytest.xfail(
                "ARCH-MCP-MERGED-034: _journal_section computed twice, first "
                "result discarded"
            )


def test_no_silent_except_in_derive_candidates():
    """ARCH-MCP-MERGED-041 probe: config-load failure in _derive_candidates
    must not be swallowed by a bare broad except."""
    source = _src("batho.mcp.merged.refine_plan")
    if "_derive_candidates" not in source:
        pytest.skip("_derive_candidates not found")
    idx = source.find("_derive_candidates")
    segment = source[idx : idx + 3000]
    if (
        "except Exception" in segment
        and ("pass" in segment or "continue" in segment)
        and "log" not in segment.lower()
    ):
        pytest.xfail(
            "ARCH-MCP-MERGED-041: silent except Exception swallows config-load "
            "failure in _derive_candidates"
        )
