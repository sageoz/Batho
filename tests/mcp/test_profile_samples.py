"""Tests for PR-5 (task-42): profile_entities.samples + sample_metadata_keys."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.mcp.server import create_app


def _make_app(built_artifact: Path):
    return create_app(root=str(built_artifact), disabled_tools=set())


@pytest.mark.asyncio
async def test_profile_samples_default_unchanged(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool("profile_entities", {"group_by": "type", "top_n": 5})
    assert not res.is_error
    sc = res.structured_content
    assert "samples_requested" not in sc["meta"]
    for group in sc["groups"]:
        assert "samples" not in group


@pytest.mark.asyncio
async def test_profile_samples_deterministic_and_sorted(built_artifact: Path):
    app = _make_app(built_artifact)
    args = {"group_by": "type", "top_n": 5, "samples": 3}
    res1 = await app.call_tool("profile_entities", args)
    res2 = await app.call_tool("profile_entities", args)
    assert not res1.is_error and not res2.is_error
    sc1 = res1.structured_content
    sc2 = res2.structured_content
    assert sc1["meta"]["samples_requested"] == 3
    assert sc1 == sc2
    assert sc1["groups"]
    for group in sc1["groups"]:
        samples = group["samples"]
        assert len(samples) <= min(3, group["count"])
        ids = [s["entity_id"] for s in samples]
        assert ids == sorted(ids)
        assert len(ids) == len(set(ids))
        for sample in samples:
            assert set(sample.keys()) == {
                "entity_id", "name", "entity_type", "file", "start_line", "end_line"
            }
            assert "metadata" not in sample


@pytest.mark.asyncio
async def test_profile_samples_small_group_returns_all(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool(
        "profile_entities", {"group_by": "type", "top_n": 10, "samples": 25}
    )
    assert not res.is_error
    for group in res.structured_content["groups"]:
        assert len(group["samples"]) == min(25, group["count"])


@pytest.mark.asyncio
async def test_profile_samples_metadata_keys(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool(
        "profile_entities",
        {
            "group_by": "type",
            "top_n": 5,
            "samples": 3,
            "sample_metadata_keys": ["bsg.category"],
        },
    )
    assert not res.is_error
    any_meta = False
    for group in res.structured_content["groups"]:
        for sample in group["samples"]:
            assert "metadata" in sample
            assert set(sample["metadata"].keys()) <= {"bsg.category"}
            if sample["metadata"]:
                any_meta = True
    assert any_meta, "expected at least one sample with bsg.category metadata"


@pytest.mark.asyncio
async def test_profile_samples_with_preset_and_multi_group(built_artifact: Path):
    app = _make_app(built_artifact)
    preset = await app.call_tool(
        "profile_entities", {"preset": "category_coverage", "samples": 2}
    )
    assert not preset.is_error
    psc = preset.structured_content
    assert psc["meta"]["samples_requested"] == 2
    assert psc["sections"]
    for section in psc["sections"]:
        for group in section["groups"]:
            assert "samples" in group
            assert len(group["samples"]) <= min(2, group["count"])
            ids = [s["entity_id"] for s in group["samples"]]
            assert ids == sorted(ids)

    multi = await app.call_tool(
        "profile_entities", {"group_by": ["type", "dir"], "samples": 2, "top_n": 5}
    )
    assert not multi.is_error
    msc = multi.structured_content
    assert msc["meta"]["samples_requested"] == 2
    assert len(msc["sections"]) == 2
    for section in msc["sections"]:
        for group in section["groups"]:
            assert "samples" in group
            assert len(group["samples"]) <= min(2, group["count"])


@pytest.mark.asyncio
async def test_profile_samples_top_n_groups_only(built_artifact: Path):
    app = _make_app(built_artifact)
    res = await app.call_tool(
        "profile_entities", {"group_by": "name", "top_n": 2, "samples": 1}
    )
    assert not res.is_error
    groups = res.structured_content["groups"]
    assert len(groups) <= 2
    for group in groups:
        assert len(group["samples"]) <= 1


@pytest.mark.asyncio
async def test_profile_samples_validation(built_artifact: Path):
    app = _make_app(built_artifact)
    for bad in (-1, 26):
        res = await app.call_tool("profile_entities", {"samples": bad})
        assert res.is_error
        assert res.structured_content["error_type"] == "client_error"

    from fastmcp.exceptions import ValidationError as FastMCPValidationError

    with pytest.raises(FastMCPValidationError):
        await app.call_tool("profile_entities", {"samples": "not-an-int"})
