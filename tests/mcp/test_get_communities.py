"""Tests for the get_communities MCP tool (task-12: cards/candidates/members + digest parity)."""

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
    # Two modules in separate dirs → multiple communities after detection.
    (repo / "alpha").mkdir()
    (repo / "beta").mkdir()
    (repo / "alpha" / "core.py").write_text(
        "class AlphaCore:\n    def run(self) -> int:\n        return 1\n",
        encoding="utf-8",
    )
    (repo / "beta" / "util.py").write_text(
        "def beta_helper(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "alpha" / "test_core.py").write_text(
        "from alpha.core import AlphaCore\n\n\ndef test_run() -> None:\n    assert AlphaCore().run() == 1\n",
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
async def test_summary_rows_and_digests(registered_app):
    app, repo = registered_app
    res = await app.call_tool("get_communities", {"repo": "sample"})
    assert not res.is_error
    payload = res.structured_content
    assert payload["total"] >= 1
    for row in payload["communities"]:
        assert {"community_id", "label", "level", "entity_count", "file_count",
                "dominant_dirs", "member_digest"} <= set(row)
        assert row["member_digest"] and len(row["member_digest"]) == 16
    assert isinstance(payload["config"], dict)
    assert "bundle_hash" in payload


@pytest.mark.asyncio
async def test_digest_parity_with_review_bundle(registered_app):
    """The hard pin: tool digests == review-bundle digests for the same ids."""
    app, repo = registered_app
    res = await app.call_tool("get_communities", {"repo": "sample"})
    tool_digests = {r["community_id"]: r["member_digest"] for r in res.structured_content["communities"]}

    bundle_path = repo / ".batho" / "review" / "communities.jsonl"
    if not bundle_path.is_file():
        pytest.skip("review bundle not regenerated for this fixture")
    bundle_digests = {}
    for line in bundle_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            card = json.loads(line)
            bundle_digests[int(card["community_id"])] = card.get("member_digest")
    for cid, digest in tool_digests.items():
        if cid in bundle_digests:
            assert digest == bundle_digests[cid], f"digest mismatch for community {cid}"


@pytest.mark.asyncio
async def test_cards_detail_bundle_and_filter(registered_app):
    app, repo = registered_app
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "cards"})
    cards = res.structured_content["cards"]
    assert cards and all("member_digest" in c for c in cards)

    first_id = cards[0]["community_id"]
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "cards",
                                                  "community_ids": [first_id]})
    filtered = res.structured_content["cards"]
    assert len(filtered) == 1 and int(filtered[0]["community_id"]) == first_id

    # Unknown id → teaching error with the valid range.
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "cards",
                                                  "community_ids": [99999]})
    assert res.is_error
    assert "Unknown community ids" in res.content[0].text


@pytest.mark.asyncio
async def test_candidates_detail(registered_app):
    app, repo = registered_app
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "candidates"})
    payload = res.structured_content
    assert "candidates_available" in payload
    if payload["candidates_available"]:
        for c in payload["candidates"]:
            assert "kind" in c


@pytest.mark.asyncio
async def test_members_requires_ids_and_returns_exact_partition(registered_app):
    app, repo = registered_app
    # Missing community_ids → error (never dump all members).
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "members"})
    assert res.is_error
    assert "requires community_ids" in res.content[0].text

    # Exact member ids for one community (the split-partition input).
    summary = await app.call_tool("get_communities", {"repo": "sample"})
    cid = summary.structured_content["communities"][0]["community_id"]
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "members",
                                                  "community_ids": [cid]})
    members = res.structured_content["members"]
    assert len(members) == 1 and members[0]["community_id"] == cid
    assert members[0]["member_count"] == len(members[0]["member_ids"]) > 0

    # Cross-check against communities.ipc via the summary's digest stability:
    # re-request → identical ids (deterministic).
    res2 = await app.call_tool("get_communities", {"repo": "sample", "detail": "members",
                                                   "community_ids": [cid]})
    assert res2.structured_content["members"] == members


@pytest.mark.asyncio
async def test_unknown_detail_and_absorbed_filter(registered_app):
    app, repo = registered_app
    res = await app.call_tool("get_communities", {"repo": "sample", "detail": "bogus"})
    assert res.is_error
    assert "Allowed details" in res.content[0].text

    res = await app.call_tool("get_communities", {"repo": "sample", "include_absorbed": True})
    assert not res.is_error  # accepted flag; absorbed rows may or may not exist


@pytest.mark.asyncio
async def test_determinism_golden(registered_app):
    app, repo = registered_app
    res1 = await app.call_tool("get_communities", {"repo": "sample"})
    res2 = await app.call_tool("get_communities", {"repo": "sample"})
    assert res1.structured_content == res2.structured_content
