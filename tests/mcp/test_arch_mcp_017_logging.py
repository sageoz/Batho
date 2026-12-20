"""ARCH-MCP-017: diagnostics/lifecycle degrade with specific catches + logs."""

from __future__ import annotations

from pathlib import Path

import pytest
from structlog.testing import capture_logs

from batho.mcp._support import app_context_for
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app


def _app(tmp_path: Path, repo: Path):
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(
        registry_path=cfg,
        disabled_tools=set(),
        sessions_config={"store_path": str(tmp_path / "sessions.db")},
    )


@pytest.mark.asyncio
async def test_arch_mcp_017_status_reader_failure_logged(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.mcp._support.context import ReaderPool

    app = _app(tmp_path, built_artifact)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("reader boom")

    monkeypatch.setattr(ReaderPool, "get_by_repo", _boom)
    monkeypatch.setattr(ReaderPool, "get_by_root", _boom)
    with capture_logs() as logs:
        res = await app.call_tool("batho_status", {"repo": "sample"})
    assert not res.is_error, res.structured_content
    events = [str(entry.get("event")) for entry in logs]
    assert any("status_repo_stats_failed" in event for event in events), events


@pytest.mark.asyncio
async def test_arch_mcp_017_table_describe_failure_logged(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

    app = _app(tmp_path, built_artifact)
    original = BathoBundleReader.read_table

    def _flaky(self, name: str, *args, **kwargs):
        if name == "communities":
            raise RuntimeError("corrupt communities table")
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(BathoBundleReader, "read_table", _flaky)
    with capture_logs() as logs:
        res = await app.call_tool(
            "read_artifact_table",
            {"repo": "sample", "table": "all", "describe": True},
        )
    assert not res.is_error
    tables = res.structured_content["tables"]
    assert any(t.get("table") == "communities" and "error" in t for t in tables)
    events = [str(entry.get("event")) for entry in logs]
    assert any("read_artifact_table_describe_failed" in event for event in events), events
