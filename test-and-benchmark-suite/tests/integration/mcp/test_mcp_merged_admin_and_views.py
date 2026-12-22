"""Merged admin/registry/overview/query/communities/file surface coverage.

Exercises batho_repos registry actions, batho_maintenance validation,
batho_overview formats, batho_capabilities, batho_communities detail views,
batho_file flags, and batho_query filters against a built artifact.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _app(tmp_path: Path, repo: Path) -> Any:
    cfg = tmp_path / "repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        profile="harness",
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


@pytest.mark.asyncio
async def test_repos_list_add_set_default_remove(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    listed = await app.call_tool("batho_repos", {"action": "list"})
    assert not listed.is_error, listed.content
    sc = listed.structured_content
    assert sc["action"] == "list"
    assert sc["total"] == 1
    assert sc["repos"][0]["name"] == "sample"
    assert sc["sticky_default"] in (None, "sample")

    added = await app.call_tool(
        "batho_repos",
        {"action": "add", "name": "other", "path": str(tmp_path / "other")},
    )
    assert not added.is_error, added.content
    assert added.structured_content["action"] == "add"
    assert added.structured_content["total"] == 2

    defaulted = await app.call_tool(
        "batho_repos", {"action": "set_default", "name": "other"}
    )
    assert not defaulted.is_error, defaulted.content
    assert defaulted.structured_content["sticky_default"] == "other"

    removed = await app.call_tool("batho_repos", {"action": "remove", "name": "other"})
    assert not removed.is_error, removed.content
    assert removed.structured_content["removed"] is True
    assert removed.structured_content["total"] == 1

    for kwargs, expected in (
        ({"action": "nope"}, "Unknown action"),
        ({"action": "add", "name": "x"}, "requires a path"),
        ({"action": "add"}, "requires a repo name"),
        ({"action": "set_default", "name": "ghost"}, "not found"),
    ):
        res = await app.call_tool("batho_repos", kwargs)
        assert res.is_error, kwargs
        assert expected in str(res.structured_content.get("message", "")), kwargs


@pytest.mark.asyncio
async def test_maintenance_validates_action_and_load_target(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    bad_action = await app.call_tool("batho_maintenance", {"action": "explode"})
    assert bad_action.is_error
    assert "Unknown action" in str(bad_action.structured_content.get("message", ""))

    missing_path = await app.call_tool(
        "batho_maintenance", {"repo": "sample", "action": "load"}
    )
    assert missing_path.is_error
    assert "artifact_path" in str(missing_path.structured_content.get("message", ""))


@pytest.mark.asyncio
async def test_overview_formats_and_invalid_format(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    for fmt in ("summary", "concise", "detailed"):
        res = await app.call_tool(
            "batho_overview", {"repo": "sample", "response_format": fmt}
        )
        assert not res.is_error, (fmt, res.content)
        sc = res.structured_content
        assert "meta" in sc
    bad = await app.call_tool(
        "batho_overview", {"repo": "sample", "response_format": "verbose"}
    )
    assert bad.is_error
    assert "response_format" in str(bad.structured_content.get("message", ""))


@pytest.mark.asyncio
async def test_capabilities_and_communities_views(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    caps = await app.call_tool("batho_capabilities", {"repo": "sample"})
    assert not caps.is_error, caps.content
    sc = caps.structured_content
    assert sc["artifact"]["available"] is True

    for detail in ("summary", "cards", "candidates", "detail"):
        res = await app.call_tool(
            "batho_communities", {"repo": "sample", "detail": detail}
        )
        assert not res.is_error, (detail, res.content)
    members = await app.call_tool(
        "batho_communities",
        {"repo": "sample", "detail": "members", "community_ids": [0]},
    )
    assert not members.is_error, members.content

    for kwargs, expected in (
        ({"detail": "bogus"}, "Unknown detail"),
        ({"response_format": "bogus"}, "Unknown response_format"),
        ({"limit": 0}, "limit must be an integer"),
        ({"offset": -1}, "offset must be a non-negative integer"),
        ({"max_tokens": 0}, "max_tokens must be a positive integer"),
        ({"detail": "members"}, "community_ids"),
    ):
        res = await app.call_tool("batho_communities", {"repo": "sample", **kwargs})
        assert res.is_error, kwargs
        assert expected in str(res.structured_content.get("message", "")), kwargs


@pytest.mark.asyncio
async def test_file_flags_and_query_filters(
    built_artifact: Path, tmp_path: Path
) -> None:
    app = _app(tmp_path, built_artifact)
    file_res = await app.call_tool(
        "batho_file",
        {
            "repo": "sample",
            "file_path": "main.py",
            "include_source": True,
            "include_connectivity": True,
            "include_cross_file_refs": True,
            "include_metadata": True,
            "relation_direction": "outgoing",
            "include_external": True,
            "response_format": "detailed",
        },
    )
    assert not file_res.is_error, file_res.content
    sc = file_res.structured_content
    assert sc["file"]["file_path"] == "main.py"
    assert sc["entities"]

    missing = await app.call_tool(
        "batho_file", {"repo": "sample", "file_path": "nope.py"}
    )
    assert missing.is_error
    assert "FILE_NOT_FOUND" in str(missing.structured_content.get("message", ""))

    query_res = await app.call_tool(
        "batho_query",
        {
            "repo": "sample",
            "query": "main",
            "entity_types": ["FUNCTION"],
            "name_pattern": "main",
            "file_path": "main.py",
            "include_metadata": True,
            "include_relations": False,
            "limit": 5,
            "offset": 0,
            "response_format": "detailed",
        },
    )
    assert not query_res.is_error, query_res.content
    sc_q = query_res.structured_content
    assert sc_q["graph"]["nodes"]
    assert sc_q["meta"]["pagination"]["total"] >= 1

    bad_query = await app.call_tool(
        "batho_query", {"repo": "sample", "entity_categories": ["not-a-category"]}
    )
    assert bad_query.is_error
