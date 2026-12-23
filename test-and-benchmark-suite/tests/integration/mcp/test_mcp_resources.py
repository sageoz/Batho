"""Tests for MCP resources registration and content.

Scenario:
    The MCP server must provide resources for static/contextual data that
    agents can read via URI references, complementing tools and prompts.

Execution Flow:
    1. Create the FastMCP app via create_app().
    2. List all registered resources.
    3. Read each resource and verify content.

Expectations:
    - batho://schema resource is registered and returns valid JSON with entity_types.
    - batho://repos resource is registered and returns valid JSON with repos array.
"""

from __future__ import annotations

import asyncio
import json

import pytest


@pytest.fixture
def app():
    from batho.mcp.server import create_app

    return create_app()


@pytest.fixture
def app_with_artifact(built_artifact):
    from batho.mcp.server import create_app

    return create_app(root=str(built_artifact))


def test_resources_registered(app):
    """Verify batho://schema, batho://repos, and batho://session are registered."""
    resources = asyncio.run(app.list_resources())
    uris = {str(r.uri) for r in resources}

    assert "batho://schema" in uris
    assert "batho://repos" in uris
    assert "batho://session" in uris


def test_schema_resource_content(app):
    """Verify batho://schema returns valid JSON with entity and relation types."""
    result = asyncio.run(app.read_resource("batho://schema"))

    content = result.contents[0].content if hasattr(result, "contents") else str(result)
    data = json.loads(content)

    assert "entity_types" in data
    assert "relation_types" in data
    assert "response_formats" in data
    assert "FUNCTION" in data["entity_types"]
    assert "CALLS" in data["relation_types"]
    assert "summary" in data["response_formats"]
    assert "concise" in data["response_formats"]
    assert "detailed" in data["response_formats"]


def test_schema_resource_change_kinds(app):
    """Verify batho://schema includes change_kinds for patch delta."""
    result = asyncio.run(app.read_resource("batho://schema"))

    content = result.contents[0].content if hasattr(result, "contents") else str(result)
    data = json.loads(content)

    assert "change_kinds" in data
    assert "added" in data["change_kinds"]
    assert "removed" in data["change_kinds"]
    assert "modified" in data["change_kinds"]
    assert "renamed" in data["change_kinds"]


def test_repos_resource_no_registry(tmp_path):
    """Verify batho://repos returns empty list when no registry configured."""
    from batho.mcp.server import create_app

    app = create_app(registry_path=tmp_path / "mcp-repos.json")
    result = asyncio.run(app.read_resource("batho://repos"))

    content = result.contents[0].content if hasattr(result, "contents") else str(result)
    data = json.loads(content)

    assert "repos" in data
    assert data["repos"] == []


def _read_json(app, uri: str) -> tuple[str, dict]:
    result = asyncio.run(app.read_resource(uri))
    content = result.contents[0].content if hasattr(result, "contents") else str(result)
    return content, json.loads(content)


def test_session_resource_matches_status_snapshot(tmp_path, built_artifact):
    """batho://session mirrors batho_session_status(current, include_stats=False)."""
    from batho.mcp.server import create_app

    app = create_app(
        root=str(built_artifact),
        disabled_tools=set(),
        sessions_config={
            "enabled": True,
            "store_path": str(tmp_path / "sessions.db"),
        },
    )

    async def _run():
        started = await app.call_tool(
            "batho_session", {"action": "start", "label": "resource-check"}
        )
        assert not started.is_error
        assert started.structured_content["session"]["label"] == "resource-check"
        status_before = await app.call_tool(
            "batho_session_status", {"include_stats": False}
        )
        assert not status_before.is_error
        return status_before.structured_content

    expected = asyncio.run(_run())
    content, data = _read_json(app, "batho://session")
    assert data == expected
    assert data["ok"] is True
    assert data["view"] == "current"
    assert data["session"]["label"] == "resource-check"
    assert data["session"]["state"] == "active"
    assert "effective_resolution" in data
    assert "server" in data
    for key in (
        "session_id",
        "state",
        "label",
        "active_repo",
        "created_at",
        "updated_at",
        "last_seen_at",
        "revision",
    ):
        assert key in data["session"]

    # Reading the resource is deterministic and read-only.
    content2, data2 = _read_json(app, "batho://session")
    assert content2 == content
    assert data2 == data

    async def _status_after():
        res = await app.call_tool("batho_session_status", {"include_stats": False})
        return res.structured_content

    after = asyncio.run(_status_after())
    assert after == data
    # Existing resources still work alongside batho://session.
    _schema_content, schema = _read_json(app, "batho://schema")
    assert "entity_types" in schema


def test_session_resource_no_current_session(tmp_path):
    """Fresh app returns explanatory JSON instead of crashing."""
    from batho.mcp.server import create_app

    app = create_app(
        root=str(tmp_path),
        disabled_tools=set(),
        sessions_config={
            "enabled": True,
            "store_path": str(tmp_path / "sessions.db"),
        },
    )
    content, data = _read_json(app, "batho://session")
    assert data["ok"] is False
    assert data["status"] == "no_current_session"
    assert data["available"] is True
    assert "no current session is bound" in data["message"]
    assert "server" in data
    assert _read_json(app, "batho://session")[0] == content


def test_session_resource_disabled(tmp_path):
    """Sessions disabled: resource explains status and existing resources work."""
    from batho.mcp.server import create_app

    app = create_app(
        root=str(tmp_path),
        disabled_tools=set(),
        sessions_config={
            "enabled": False,
            "store_path": str(tmp_path / "sessions.db"),
        },
    )
    _content, data = _read_json(app, "batho://session")
    assert data["ok"] is False
    assert data["status"] == "disabled"
    assert data["available"] is False
    assert data["server"]["sessions_enabled"] is False
    assert "error" not in data
    _repos_content, repos = _read_json(app, "batho://repos")
    assert repos.get("repos") == []


def test_session_resource_unavailable_store(tmp_path):
    """Unavailable store: resource returns structured unavailable status."""
    from batho.mcp.server import create_app

    blocked = tmp_path / "store_is_directory"
    blocked.mkdir()
    app = create_app(
        root=str(tmp_path),
        disabled_tools=set(),
        sessions_config={
            "enabled": True,
            "store_path": str(blocked),
        },
    )
    _content, data = _read_json(app, "batho://session")
    assert data["ok"] is False
    assert data["status"] == "unavailable"
    assert data["available"] is False
    assert data["disabled_reason"]
    assert "server" in data
