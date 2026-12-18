"""Tests for the profile_entities MCP tool (task-13: server-side aggregation)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastmcp import FastMCP

from batho.mcp.server import create_app
from batho.mcp.registry import RepoRegistry
from batho.orchestrator.build import run_build, BuildOptions


@pytest.fixture
def repo_with_artifact(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "alpha").mkdir()
    (repo / "beta").mkdir()
    (repo / "alpha" / "core.py").write_text(
        "class AlphaCore:\n    def run(self) -> int:\n        return 1\n",
        encoding="utf-8",
    )
    (repo / "beta" / "util.py").write_text(
        "from pathlib import Path\n\n\ndef make_dir(p: Path) -> None:\n"
        "    p.mkdir()\n    p.write_text('x')\n",
        encoding="utf-8",
    )
    # A reference to a module that does not exist in-repo → pending stubs.
    (repo / "ghost_caller.py").write_text(
        "import somemissingpkg\n\n\ndef call_ghost() -> None:\n"
        "    somemissingpkg.do_thing()\n    somemissingpkg.do_other()\n",
        encoding="utf-8",
    )
    run_build(BuildOptions(root=repo))
    return repo


@pytest.fixture
def registered_app(tmp_path: Path, repo_with_artifact: Path) -> tuple[FastMCP, Path]:
    app = create_app(registry_path=tmp_path / "mcp-repos.json")
    RepoRegistry(config_path=tmp_path / "mcp-repos.json").add("sample", str(repo_with_artifact))
    return app, repo_with_artifact


@pytest.mark.asyncio
async def test_stub_distribution_by_name_last_segment(registered_app):
    app, repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "entity_types": ["EXTERNAL_SYMBOL"],
        "metadata_filters": [{"key": "stub_resolution_state", "op": "eq", "value": "pending"}],
        "group_by": "name_last_segment",
    })
    payload = res.structured_content
    assert payload["total_matched"] >= 2  # do_thing + do_other
    values = {g["value"]: g["count"] for g in payload["groups"]}
    assert values.get("do_thing", 0) >= 1 and values.get("do_other", 0) >= 1
    # Deterministic order: count desc, then value asc.
    counts = [g["count"] for g in payload["groups"]]
    assert counts == sorted(counts, reverse=True)


@pytest.mark.asyncio
async def test_coverage_mass_by_dir_missing_category(registered_app):
    app, repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "metadata_filters": [{"key": "bsg.category", "op": "missing"}],
        "group_by": "dir",
    })
    payload = res.structured_content
    assert payload["total_matched"] >= 0
    # Dependency-introspection externals legitimately live under the
    # __external_symbols__ pseudo-file (top-level "dir" = the whole name).
    assert {g["value"] for g in payload["groups"]} <= {"alpha", "beta", "(root)", "__external_symbols__"}


@pytest.mark.asyncio
async def test_fail_closed_eq_vs_fail_open_missing(registered_app):
    app, repo = registered_app
    # eq on a key absent from every row → 0 matches (fail-closed).
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "metadata_filters": [{"key": "bsg.nonexistent_key", "op": "eq", "value": "x"}],
    })
    assert res.structured_content["total_matched"] == 0
    # missing op → every row matches (fail-open).
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "metadata_filters": [{"key": "bsg.nonexistent_key", "op": "missing"}],
    })
    assert res.structured_content["total_matched"] == res.structured_content["total_rows"]


@pytest.mark.asyncio
async def test_name_globs_collision_check(registered_app):
    app, repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "entity_types": ["EXTERNAL_SYMBOL"],
        "name_globs": ["*.do_thing"],
        "metadata_filters": [{"key": "stub_resolution_state", "op": "eq", "value": "pending"}],
        "group_by": "name",
    })
    values = {g["value"] for g in res.structured_content["groups"]}
    assert "somemissingpkg.do_thing" in values


@pytest.mark.asyncio
async def test_group_by_metadata_key_buckets(registered_app):
    app, repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "entity_types": ["EXTERNAL_SYMBOL"],
        "group_by": "metadata:stub_resolution_state",
    })
    buckets = {g["value"]: g["count"] for g in res.structured_content["groups"]}
    assert "pending" in buckets or "(missing)" in buckets  # fresh builds have both populations


@pytest.mark.asyncio
async def test_validation_errors(registered_app):
    app, repo = registered_app
    res = await app.call_tool("profile_entities", {"repo": "sample", "group_by": "bogus"})
    assert res.is_error and "Allowed" in res.content[0].text
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "metadata_filters": [{"key": "x", "op": "regex_match"}],
    })
    assert res.is_error and "Each filter needs" in res.content[0].text


@pytest.mark.asyncio
async def test_engine_parity_stub_count(registered_app):
    """Parity pin: pending-unquarantined EXTERNAL_SYMBOL count == the engine's
    enrich_profile totals.unresolved_stubs on the same artifact."""
    app, repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample",
        "entity_types": ["EXTERNAL_SYMBOL"],
        "metadata_filters": [{"key": "stub_resolution_state", "op": "eq", "value": "pending"}],
    })
    tool_count = res.structured_content["total_matched"]

    # Read the persisted enrich profile for the same artifact.
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
    reader = BathoBundleReader(Path(repo) / ".batho" / "artifact")
    runs = reader.get_all_runs()
    row = reader.get_run_artifacts(runs[-1]["run_uuid"]) or {}
    raw = row.get("enrich_profile_json")
    if not raw:
        pytest.skip("enrich profile not persisted for this fixture")
    profile = json.loads(raw)
    engine_count = (profile.get("totals") or {}).get("unresolved_stubs")
    assert engine_count is not None
    assert tool_count == engine_count, (
        f"profile_entities {tool_count} != engine totals.unresolved_stubs {engine_count}"
    )


@pytest.mark.asyncio
async def test_determinism_golden(registered_app):
    app, repo = registered_app
    kwargs = {"repo": "sample", "entity_types": ["EXTERNAL_SYMBOL"],
              "group_by": "name_last_segment"}
    res1 = await app.call_tool("profile_entities", kwargs)
    res2 = await app.call_tool("profile_entities", kwargs)
    assert res1.structured_content == res2.structured_content


# ---------------------------------------------------------------------------
# Task 21 — decision presets + multi-group_by
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preset_stub_disposition_sections(registered_app):
    app, _repo = registered_app
    res = await app.call_tool("profile_entities", {"repo": "sample", "preset": "stub_disposition"})
    assert not res.is_error
    payload = res.structured_content
    labels = [s["label"] for s in payload["sections"]]
    assert labels == [
        "pending_by_name_last_segment", "pending_by_dir",
        "pending_by_resolution_state", "first_party_collision_check",
    ]
    for s in payload["sections"]:
        assert {"group_by", "total_matched", "groups", "distinct_groups", "truncated"} <= set(s)
    assert payload["meta"]["preset"] == "stub_disposition"
    # The ghost fixture has pending stubs — the name section must be non-empty.
    assert payload["sections"][0]["total_matched"] > 0


@pytest.mark.asyncio
async def test_preset_deterministic(registered_app):
    app, _repo = registered_app
    r1 = await app.call_tool("profile_entities", {"repo": "sample", "preset": "domain_coverage"})
    r2 = await app.call_tool("profile_entities", {"repo": "sample", "preset": "domain_coverage"})
    assert r1.structured_content == r2.structured_content
    labels = [s["label"] for s in r1.structured_content["sections"]]
    assert labels == [
        "missing_domain_by_top_dir", "missing_domain_by_parent_dir", "missing_domain_by_type",
    ]


@pytest.mark.asyncio
async def test_preset_noise_paths_uses_engine_definition(registered_app):
    app, _repo = registered_app
    res = await app.call_tool("profile_entities", {"repo": "sample", "preset": "noise_paths"})
    assert not res.is_error
    labels = [s["label"] for s in res.structured_content["sections"]]
    assert labels == ["noise_unquarantined_by_dir", "noise_unquarantined_by_type"]
    # The fixture has no noise-path files — sections report zero, not errors.
    assert all(s["total_matched"] == 0 for s in res.structured_content["sections"])


@pytest.mark.asyncio
async def test_preset_category_coverage(registered_app):
    app, _repo = registered_app
    res = await app.call_tool("profile_entities", {"repo": "sample", "preset": "category_coverage"})
    labels = [s["label"] for s in res.structured_content["sections"]]
    assert labels == ["missing_category_by_dir", "missing_category_by_type"]


@pytest.mark.asyncio
async def test_preset_mutually_exclusive_with_raw_filters(registered_app):
    app, _repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample", "preset": "stub_disposition", "group_by": "dir",
    })
    assert res.is_error
    res = await app.call_tool("profile_entities", {
        "repo": "sample", "preset": "stub_disposition",
        "metadata_filters": [{"key": "bsg.domain", "op": "missing"}],
    })
    assert res.is_error
    res = await app.call_tool("profile_entities", {"repo": "sample", "preset": "nope"})
    assert res.is_error
    assert "stub_disposition" in res.content[0].text


@pytest.mark.asyncio
async def test_multi_group_by_shared_population(registered_app):
    app, _repo = registered_app
    res = await app.call_tool("profile_entities", {
        "repo": "sample", "entity_types": ["EXTERNAL_SYMBOL"], "group_by": ["dir", "type"],
    })
    assert not res.is_error
    payload = res.structured_content
    assert [s["group_by"] for s in payload["sections"]] == ["dir", "type"]
    # One shared walk: both sections see the same population.
    assert payload["sections"][0]["total_matched"] == payload["sections"][1]["total_matched"]
    # Parity: each section equals the corresponding single-key call.
    for key in ("dir", "type"):
        single = await app.call_tool("profile_entities", {
            "repo": "sample", "entity_types": ["EXTERNAL_SYMBOL"], "group_by": key,
        })
        assert single.structured_content["groups"] == \
            next(s for s in payload["sections"] if s["group_by"] == key)["groups"]


@pytest.mark.asyncio
async def test_single_group_by_shape_unchanged(registered_app):
    app, _repo = registered_app
    res = await app.call_tool("profile_entities", {"repo": "sample", "group_by": "dir"})
    payload = res.structured_content
    assert "sections" not in payload
    assert {"total_matched", "total_rows", "groups", "distinct_groups", "truncated"} <= set(payload)
    assert payload["meta"]["group_by"] == "dir"
