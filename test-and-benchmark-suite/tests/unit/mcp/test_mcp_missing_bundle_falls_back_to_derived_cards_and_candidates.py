"""tests/unit/mcp/test_mcp_missing_bundle_falls_back_to_derived_cards_and_candidates.py — behaviour-split from tests/unit/mcp/test_mcp_merged_communities.py."""

from __future__ import annotations

import hashlib

import json

import shutil

from pathlib import Path

from typing import Any

import pytest

from jsonschema import Draft202012Validator

from batho.mcp.profiles import PROFILE_TOOLS

from batho.mcp.registry import RepoRegistry

from batho.mcp.server import create_app

from batho.modules.graph.community_decisions import compute_member_digest

from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)

from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from tests.unit.mcp.test_mcp_merged_communities import _call
from tests.unit.mcp.test_mcp_merged_communities import _community_row
from tests.unit.mcp.test_mcp_merged_communities import _ent
from tests.unit.mcp.test_mcp_merged_communities import _file_row
from tests.unit.mcp.test_mcp_merged_communities import _make_app
from tests.unit.mcp.test_mcp_merged_communities import _snapshot
from tests.unit.mcp.test_mcp_merged_communities import _write_artifact
from tests.unit.mcp.test_mcp_merged_communities import communities_repo
from tests.unit.mcp.test_mcp_merged_communities import communities_repo_no_bundle

A1 = "ent|pkg/alpha.py::a1"

A2 = "ent|pkg/alpha.py::a2"

A3 = "ent|pkg/alpha.py::a3"

B1 = "ent|pkg/beta.py::b1"

B2 = "ent|pkg/beta.py::b2"

G1 = "ent|pkg/gamma.py::g1"

D1 = "ent|pkg/delta.py::d1"

D2 = "ent|pkg/delta.py::d2"

D3 = "ent|pkg/delta.py::d3"

D4 = "ent|pkg/delta.py::d4"

FILE_ALPHA = 1

FILE_BETA = 2

FILE_GAMMA = 3

FILE_DELTA = 4

DETAIL_FIELDS = (
    "community_id",
    "name",
    "entity_count",
    "file_count",
    "top_entities",
    "description",
    "file_paths",
    "is_singleton",
    "absorbed_into",
    "heuristic_label",
    "parent_id",
    "level",
    "llm_label",
    "label_source",
    "label_input_hash",
    "label_model",
    "member_digest",
)










@pytest.mark.asyncio
async def test_missing_bundle_falls_back_to_derived_cards_and_candidates(
    tmp_path: Path, communities_repo_no_bundle: Path
):
    app = _make_app(tmp_path, communities_repo_no_bundle)
    cards = await _call(app, detail="cards")
    assert not cards.is_error, cards.content
    card_sc = cards.structured_content
    assert card_sc["cards_source"] == "derived"
    assert card_sc["cards"]
    assert all(card.get("derived") is True for card in card_sc["cards"])
    assert {card["community_id"] for card in card_sc["cards"]} == {1, 2, 4}
    by_id = {card["community_id"]: card for card in card_sc["cards"]}
    assert by_id[1]["member_digest"] == compute_member_digest([A1, A2, A3])
    assert by_id[1]["dominant_dirs"] == ["/pkg"]

    candidates = await _call(app, detail="candidates")
    assert not candidates.is_error, candidates.content
    cand_sc = candidates.structured_content
    assert cand_sc["candidates_source"] == "derived"
    assert cand_sc["candidates_available"] is False
    kinds = {candidate["kind"] for candidate in cand_sc["candidates"]}
    assert "tiny_community" in kinds
    assert any(
        candidate.get("community_id") == 2 and candidate.get("kind") == "tiny_community"
        for candidate in cand_sc["candidates"]
    )

    summary = await _call(app)
    assert not summary.is_error, summary.content
    assert summary.structured_content["candidates_available"] is False
    detail = await _call(app, detail="detail", community_ids=[1])
    assert not detail.is_error
    assert detail.structured_content["communities"][0]["member_digest"] == (
        compute_member_digest([A1, A2, A3])
    )


@pytest.mark.asyncio
async def test_invalid_ids_caps_and_parameter_errors(
    tmp_path: Path, communities_repo: Path
):
    app = _make_app(tmp_path, communities_repo)
    unknown = await _call(app, detail="detail", community_ids=[999])
    assert unknown.is_error
    assert unknown.structured_content["error_type"] == "client_error"
    assert "Unknown community ids" in unknown.structured_content["message"]
    assert "include_absorbed" in unknown.structured_content["hint"]

    absorbed = await _call(app, detail="detail", community_ids=[3])
    assert absorbed.is_error
    assert absorbed.structured_content["error_type"] == "client_error"
    assert "Unknown community ids" in absorbed.structured_content["message"]

    too_many = await _call(app, detail="detail", community_ids=list(range(101)))
    assert too_many.is_error
    assert too_many.structured_content["error_type"] == "client_error"
    assert "community_ids" in too_many.structured_content["message"]
    assert "100" in too_many.structured_content["message"]

    bad_detail = await _call(app, detail="bogus")
    assert bad_detail.is_error
    assert bad_detail.structured_content["error_type"] == "client_error"

    bad_format = await _call(app, response_format="verbose")
    assert bad_format.is_error
    assert bad_format.structured_content["error_type"] == "client_error"

    bad_limit = await _call(app, detail="detail", limit=0)
    assert bad_limit.is_error
    assert bad_limit.structured_content["error_type"] == "client_error"

    bad_offset = await _call(app, detail="detail", offset=-1)
    assert bad_offset.is_error
    assert bad_offset.structured_content["error_type"] == "client_error"

    bad_tokens = await _call(app, max_tokens=0)
    assert bad_tokens.is_error
    assert bad_tokens.structured_content["error_type"] == "client_error"

    capped = await _call(app, detail="detail", limit=5000)
    assert not capped.is_error
    assert capped.structured_content["meta"]["pagination"]["limit"] == 1000


@pytest.mark.asyncio
async def test_determinism_schema_no_writes_and_profile_registration(
    tmp_path: Path, communities_repo: Path
):
    assert "batho_communities" in PROFILE_TOOLS["harness"]
    assert "batho_communities" in PROFILE_TOOLS["harness"]

    harness = _make_app(tmp_path, communities_repo, profile="harness")
    tools = await harness.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_communities" in tool_map
    tool = tool_map["batho_communities"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "batho_communities"
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    input_props = tool.parameters["properties"]
    for key in (
        "repo",
        "detail",
        "community_ids",
        "include_absorbed",
        "limit",
        "offset",
        "response_format",
        "max_tokens",
    ):
        assert key in input_props

    validator = Draft202012Validator(tool.output_schema)
    before = _snapshot(communities_repo)
    args_list = [
        {},
        {"detail": "detail", "community_ids": [1, 2]},
        {"detail": "cards"},
        {"detail": "candidates"},
        {"detail": "members", "community_ids": [1], "limit": 1, "offset": 1},
    ]
    for args in args_list:
        first = await _call(harness, **args)
        assert not first.is_error, first.content
        errors = sorted(
            validator.iter_errors(first.structured_content),
            key=lambda e: list(e.path),
        )
        assert not errors, "\n".join(f"{list(e.path)}: {e.message}" for e in errors)
        second = await _call(harness, **args)
        assert not second.is_error
        assert second.structured_content == first.structured_content
        assert second.content[0].text == first.content[0].text
        assert json.dumps(
            second.structured_content, sort_keys=True, ensure_ascii=False
        ) == json.dumps(first.structured_content, sort_keys=True, ensure_ascii=False)
    after = _snapshot(communities_repo)
    assert after == before

    for profile in ("harness",):
        app = _make_app(tmp_path, communities_repo, profile=profile)
        names = {t.name for t in await app.list_tools()}
        assert "batho_communities" in names

    error_res = await _call(harness, detail="bogus")
    assert error_res.is_error
    assert not list(validator.iter_errors(error_res.structured_content))

    copy_root = tmp_path / "repo-copy"
    shutil.copytree(communities_repo, copy_root)
    fresh = _make_app(tmp_path, copy_root, repo_name="sample-copy")
    res = await _call(fresh, repo="sample-copy", detail="detail", community_ids=[1])
    assert not res.is_error
    assert res.structured_content["communities"][0]["community_id"] == 1
