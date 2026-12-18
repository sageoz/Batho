"""Tests for the refine_report MCP tool (task-11: machine-readable review.md + loop state)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import FastMCP

from batho.mcp.server import create_app
from batho.orchestrator.build import run_build, BuildOptions

JOURNAL_SCHEMA = "batho.agent_journal.v1"


@pytest.fixture
def repo_with_artifact(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main(): pass\n", encoding="utf-8")
    # A reference to a module that does not exist in-repo → pending stubs.
    (repo / "ghost_caller.py").write_text(
        "import somemissingpkg\n\n\ndef call_ghost() -> None:\n"
        "    somemissingpkg.do_thing()\n",
        encoding="utf-8",
    )
    run_build(BuildOptions(root=repo))
    return repo


@pytest.fixture
def mcp_app(tmp_path: Path) -> FastMCP:
    return create_app(registry_path=tmp_path / "mcp-repos.json")


@pytest.fixture
def registered_app(mcp_app: FastMCP, repo_with_artifact: Path, tmp_path: Path):
    from batho.mcp.registry import RepoRegistry
    RepoRegistry(config_path=tmp_path / "mcp-repos.json").add(
        "sample", str(repo_with_artifact)
    )
    return mcp_app, repo_with_artifact


def _write_attempt(path: Path, attempt_id: str, status: str, elapsed: float, val_bpb: float) -> None:
    entry = {
        "schema": JOURNAL_SCHEMA,
        "op": "attempt",
        "applied_at": "2026-12-16T00:00:00+00:00",
        "payload": {
            "attempt_id": attempt_id,
            "iteration": 1,
            "declared_target": "taxonomy",
            "cost": {"elapsed_min": elapsed, "llm_calls": 0},
            "decision": {"status": status, "reason": "test"},
            "eval": {"val_bpb": val_bpb, "components": {}, "schema": "refine-eval.v1"},
            "eval_before": {"val_bpb": val_bpb + 1.0},
        },
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


@pytest.mark.asyncio
async def test_summary_shape_fresh_build(registered_app):
    app, repo = registered_app
    res = await app.call_tool("refine_report", {"repo": "sample"})
    assert not res.is_error
    payload = res.structured_content["sections"]["summary"]
    assert isinstance(payload["val_bpb"], (int, float))
    assert isinstance(payload["components"], dict) and payload["components"]
    assert isinstance(payload["gaps_firing"], list)
    assert payload["budget"]["spent_min"] == 0
    assert payload["budget"]["remaining_min"] == payload["budget"]["usable_min"]
    assert payload["stall_streak"] == 0
    assert payload["journal_head"] == 0
    assert isinstance(payload["plugin_hashes"], dict)
    assert res.structured_content["meta"]["resolved_via"] in ("explicit", "sticky", "sole_artifact", "most_recent")


@pytest.mark.asyncio
async def test_gaps_section_full_populations(registered_app):
    app, repo = registered_app
    res = await app.call_tool("refine_report", {"repo": "sample", "section": "gaps"})
    payload = res.structured_content["sections"]["gaps"]
    assert "gaps" in payload and "count" in payload
    assert payload["count"] == len(payload["gaps"])
    for gap in payload["gaps"]:
        # Common core across gap kinds; extras (ratio/uncategorized_pct/
        # top_targets/samples) are kind-specific.
        assert {"gap", "count", "suggested_rule_shape"} <= set(gap)


@pytest.mark.asyncio
async def test_fitness_section(registered_app):
    app, repo = registered_app
    res = await app.call_tool("refine_report", {"repo": "sample", "section": "fitness"})
    payload = res.structured_content["sections"]["fitness"]
    assert isinstance(payload["insufficient_history"], bool)
    assert isinstance(payload["rules"], list)
    # Sorted by (plugin, rule) — determinism contract.
    keys = [(r.get("plugin", ""), r.get("rule", "")) for r in payload["rules"]]
    assert keys == sorted(keys)
    # Plugin states scanned from the agent layer (empty dir → empty dict).
    assert isinstance(payload["plugin_states"], dict)


@pytest.mark.asyncio
async def test_journal_section_budget_and_streak(registered_app):
    app, repo = registered_app
    journal = repo / ".batho" / "agent" / "journal.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    _write_attempt(journal, "att_a", "accepted", 2.0, 12.0)
    _write_attempt(journal, "att_b", "rejected", 1.5, 12.5)
    _write_attempt(journal, "att_c", "rejected", 1.0, 12.4)

    res = await app.call_tool("refine_report", {"repo": "sample", "section": "journal"})
    payload = res.structured_content["sections"]["journal"]
    assert payload["journal_head"] == 3
    assert payload["budget"]["spent_min"] == 4.5
    assert payload["stall_streak"] == 2  # rejected, rejected (accepted breaks the streak)
    assert len(payload["attempts_tail"]) == 3
    assert payload["attempts_tail"][-1]["attempt_id"] == "att_c"
    assert payload["best"]["attempt_id"] == "att_a"  # min val_bpb among accepted

    # Summary carries the same loop state (fast-path contract).
    res = await app.call_tool("refine_report", {"repo": "sample"})
    summary = res.structured_content["sections"]["summary"]
    assert summary["journal_head"] == 3
    assert summary["budget"]["spent_min"] == 4.5
    assert summary["stall_streak"] == 2


@pytest.mark.asyncio
async def test_all_section_and_validation(registered_app):
    app, repo = registered_app
    res = await app.call_tool("refine_report", {"repo": "sample", "section": "all"})
    sections = res.structured_content["sections"]
    assert set(sections.keys()) == {"summary", "gaps", "fitness", "journal"}

    res = await app.call_tool("refine_report", {"repo": "sample", "section": "bogus"})
    assert res.is_error
    assert "Allowed sections" in res.content[0].text


@pytest.mark.asyncio
async def test_determinism_golden(registered_app):
    app, repo = registered_app
    res1 = await app.call_tool("refine_report", {"repo": "sample"})
    res2 = await app.call_tool("refine_report", {"repo": "sample"})
    assert res1.structured_content == res2.structured_content


@pytest.mark.asyncio
async def test_no_batho_status_overlap(registered_app):
    app, repo = registered_app
    res = await app.call_tool("refine_report", {"repo": "sample"})
    summary = res.structured_content["sections"]["summary"]
    # Infra-health keys belong to batho_status, not the loop report.
    for forbidden in ("watcher", "pending_files", "dangling_edges", "unindexed_files"):
        assert forbidden not in summary


# ---------------------------------------------------------------------------
# Task 18 — per-gap feasibility math
# ---------------------------------------------------------------------------


@pytest.fixture
def repo_three_dirs(tmp_path: Path) -> Path:
    """>=3 top-level dirs with no domain metadata → B1 fires (feasible)."""
    repo = tmp_path / "wide_repo"
    repo.mkdir()
    for d in ("batho", "tests", "docs"):
        (repo / d).mkdir()
    (repo / "batho" / "core.py").write_text(
        "def core_fn() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_core.py").write_text(
        "def test_core_fn() -> None:\n    assert True\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
    # A pending stub so A4 fires too.
    (repo / "ghost.py").write_text(
        "import somemissingpkg\n\n\ndef call_ghost() -> None:\n"
        "    somemissingpkg.do_thing()\n",
        encoding="utf-8")
    run_build(BuildOptions(root=repo))
    return repo


@pytest.fixture
def wide_app(mcp_app: FastMCP, repo_three_dirs: Path, tmp_path: Path):
    from batho.mcp.registry import RepoRegistry
    RepoRegistry(config_path=tmp_path / "mcp-repos.json").add(
        "wide", str(repo_three_dirs)
    )
    return mcp_app, repo_three_dirs


@pytest.mark.asyncio
async def test_a4_always_infeasible_diagnostic(registered_app):
    app, repo = registered_app
    res = await app.call_tool("refine_report", {"repo": "sample", "section": "gaps"})
    payload = res.structured_content["sections"]["gaps"]
    a4 = [g for g in payload["gaps"] if g["gap"] == "unresolved_stub_density"]
    assert a4, "fixture must fire the stub-density gap"
    for g in a4:
        assert g["feasible"] is False
        assert "diagnostic" in g["feasibility_note"]


@pytest.mark.asyncio
async def test_b1_feasible_with_upper_bound_math(wide_app):
    app, repo = wide_app
    res = await app.call_tool("refine_report", {"repo": "wide", "section": "gaps"})
    payload = res.structured_content["sections"]["gaps"]
    b1 = [g for g in payload["gaps"] if g["gap"] == "domain_taxonomy_missing"]
    assert b1, "3-dir fixture must fire the domain gap"
    g = b1[0]
    assert g["target_axis"] == "taxonomy"
    # Upper bound: 0.5 × count/total (the domain half of taxonomy pressure).
    total = payload["total_entities"]
    assert total > 0
    assert g["max_delta"] == round(0.5 * g["count"] / total, 6)
    assert g["min_delta"] == payload["min_delta"] == 0.005
    assert g["feasible"] == (g["max_delta"] >= g["min_delta"])
    assert g["feasible"] is True  # a 3-dir repo is far above the floor
    assert "upper bound" in g["feasibility_note"] or "at most" in g["feasibility_note"]


@pytest.mark.asyncio
async def test_feasibility_deterministic(wide_app):
    app, _repo = wide_app
    r1 = await app.call_tool("refine_report", {"repo": "wide", "section": "gaps"})
    r2 = await app.call_tool("refine_report", {"repo": "wide", "section": "gaps"})
    assert r1.structured_content["sections"]["gaps"] == r2.structured_content["sections"]["gaps"]
