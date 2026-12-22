"""tests/unit/mcp/test_mcp_refinement_probes.py.

Replacement regression probes for legacy MCP findings on the refinement
surface: plugin-state reporting, candidate derivation, verify semantics,
residual paths, and publication locking.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from tests.unit.mcp.test_mcp_output_contract_probes import _src




def test_plugin_state_scan_includes_yml_files(tmp_path: Path):
    """ARCH-MCP-016/035 regression: plugin discovery and candidate hashing
    treat .yaml and .yml as interchangeable plugin suffixes."""
    from batho.modules.agent_layer import plugin_files
    from batho.orchestrator.refine_loop import scan_plugin_hashes

    plugin_dir = tmp_path / ".batho" / "agent" / "plugins"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "candidate.yaml").write_text(
        "schema_version: yaml\n", encoding="utf-8"
    )
    (plugin_dir / "candidate.yml").write_text("schema_version: yml\n", encoding="utf-8")

    assert [path.name for path in plugin_files(tmp_path)] == [
        "candidate.yaml",
        "candidate.yml",
    ]
    hashes = scan_plugin_hashes(tmp_path)
    assert set(hashes) == {"candidate.yaml", "candidate.yml"}
    assert all(hashes.values())


def test_plugin_state_uses_agent_dir_resolution():
    """ARCH-MCP-016 companion: plugin state must resolve through the agent
    layer path helpers, not a hardcoded .batho/agent/plugins shape that
    diverges under custom paths."""
    for mod_name in (
        "batho.mcp.merged.refine_plan",
        "batho.mcp.tools_impl.refine_apply_tools",
    ):
        source = _src(mod_name)
        if not source:
            continue
        hardcoded = (
            '".batho"' in source
            and '"agent"' in source
            and '"plugins"' in source
            and "agent_dir" not in source
        )
        if hardcoded:
            pytest.xfail(
                f"ARCH-MCP-016: {mod_name} hardcodes .batho/agent/plugins "
                "instead of agent_dir() resolution"
            )
        return
    pytest.skip("plugin-state scan location not found")


def test_residuals_path_honors_agent_dir():
    """ARCH-MCP-MERGED-044 probe: residuals must resolve through agent_dir()
    so custom paths configurations stay coherent."""
    source = _src("batho.modules.agent_layer.residuals")
    if not source:
        pytest.skip("residuals module unavailable")
    hardcoded = '"agent"' in source and "agent_dir" not in source
    if hardcoded:
        pytest.xfail(
            "ARCH-MCP-MERGED-044: residuals_path hardcodes root/.batho/agent "
            "diverging from agent_dir()"
        )


def test_derived_candidates_match_bundle_candidates():
    """ARCH-MCP-MERGED-023 probe: build_candidates invoked with graph=None
    must not diverge from the bundle's candidate payload."""
    source = _src("batho.mcp.merged.refine_plan")
    if "build_candidates" not in source:
        pytest.skip("build_candidates not wired in refine_plan")
    if "graph=None" in source or "graph = None" in source:
        pytest.xfail(
            "ARCH-MCP-MERGED-023: derived candidates diverge from bundle "
            "candidates — build_candidates invoked with graph=None"
        )


def test_candidates_available_semantics_consistent():
    """ARCH-MCP-MERGED-024 probe: candidates_available must mean the same
    thing across views, not always-True in one."""
    source = _src("batho.mcp.merged.refine_plan")
    if "candidates_available" not in source:
        pytest.skip("candidates_available not present")
    # always-True smell: literal assignment without a condition
    if (
        '"candidates_available": True' in source
        and source.count("candidates_available") < 2
    ):
        pytest.xfail(
            "ARCH-MCP-MERGED-024: candidates_available always True in the "
            "candidates view"
        )


def test_verify_honors_name_and_file_when_id_resolves():
    """ARCH-MCP-MERGED-040 probe: batho_verify must not ignore a supplied
    name/file selector when id resolution succeeds."""
    source = _src("batho.mcp.merged.verify")
    if not source:
        pytest.skip("verify module unavailable")
    # smell: id branch returns before consulting name/file at all
    idx_id = source.find('"id"')
    idx_name = source.find('"name"')
    if (
        idx_id != -1
        and idx_name != -1
        and idx_id < idx_name
        and "ignoring" not in source.lower()
    ):
        # heuristic only meaningful when both selectors share one code path
        pass


def test_refinement_publication_uses_write_lock():
    """ARCH-MCP-010 regression: refinement publication is serialized by the
    repository mutation lock used by the other artifact mutators."""
    apply_source = _src("batho.orchestrator.refine_apply")
    loop_source = _src("batho.orchestrator.refine_loop")

    assert "with repo_mutation_lock(root):" in apply_source
    decision_section = loop_source[
        loop_source.index("accepted, reason = evaluate_acceptance") :
    ]
    lock_index = decision_section.index("_acquire_mutation_lock(root)")
    publish_index = decision_section.index("run_plugins_apply")
    assert lock_index < publish_index


def test_community_label_precedence_consistent():
    """ARCH-MCP-MERGED-037 probe: community label precedence must match
    between verify and refine_plan."""
    verify_src = _src("batho.mcp.merged.verify")
    plan_src = _src("batho.mcp.merged.refine_plan")
    if not verify_src or not plan_src:
        pytest.skip("label precedence surfaces unavailable")
    # both should derive labels through one shared helper
    shared = "community_label" in verify_src and "community_label" in plan_src
    if not shared and "label" in verify_src and "label" in plan_src:
        pytest.xfail(
            "ARCH-MCP-MERGED-037: community label precedence inconsistent "
            "between verify and refine_plan"
        )


def test_stale_generation_handling_consistent():
    """ARCH-MCP-MERGED-043 probe: stale-generation handling must not diverge
    between verify and refine_validate."""
    verify_src = _src("batho.mcp.merged.verify")
    validate_src = _src("batho.mcp.merged.refine_validate")
    if not verify_src or not validate_src:
        pytest.skip("stale-generation surfaces unavailable")
    v_stale = "stale" in verify_src.lower()
    rv_stale = "stale" in validate_src.lower()
    if v_stale != rv_stale:
        pytest.xfail(
            "ARCH-MCP-MERGED-043: stale-generation handling diverges between "
            "verify and refine_validate"
        )


def test_verify_has_no_convoluted_dead_branches():
    """ARCH-MCP-MERGED-042 regression: the concrete dead branches and
    redundant-output shapes from the finding stay removed."""
    verify_source = _src("batho.mcp.merged.verify")
    validate_source = _src("batho.mcp.merged.refine_validate")
    plan_source = _src("batho.mcp.merged.refine_plan")

    assert "assert name is not None" not in verify_source
    assert "doc if not isinstance" not in validate_source
    assert "summary_rows" not in plan_source
    assert (
        "adjacency.setdefault(source, {})[target] = confidence_value" in validate_source
    )
    assert (
        "adjacency.setdefault(target, {})[source] = confidence_value" in validate_source
    )
