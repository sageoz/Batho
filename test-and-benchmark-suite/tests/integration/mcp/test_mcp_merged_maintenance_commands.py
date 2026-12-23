"""Integration coverage for batho_maintenance command construction."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.integration.mcp.test_mcp_merged_admin_and_views import _app


@pytest.mark.asyncio
async def test_maintenance_build_and_patch_commands(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, built_artifact)
    calls: list[list[str]] = []

    class _Proc:
        returncode = 0
        stdout = "done\n"
        stderr = ""

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["capture_output"] is True
        assert kwargs["timeout"] == 1800
        return _Proc()

    monkeypatch.setattr("batho.mcp.merged.maintenance.subprocess.run", _fake_run)

    build = await app.call_tool(
        "batho_maintenance",
        {
            "repo": "sample",
            "action": "build",
            "full": True,
            "max_workers": 3,
            "max_file_size_kb": 250,
            "graph_backend": "arrow",
        },
    )
    assert not build.is_error, build.content
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "build",
        "--root",
        str(built_artifact.resolve()),
        "--full",
        "--max-workers",
        "3",
        "--max-file-size-kb",
        "250",
        "--graph-backend",
        "arrow",
    ]
    sc = build.structured_content
    assert sc["action"] == "build"
    assert sc["repo"] == "sample"
    assert sc["success"] is True
    assert sc["exit_code"] == 0
    assert sc["stdout"] == "done\n"
    assert "meta" in sc
    assert "done" in build.content[0].text

    patch = await app.call_tool(
        "batho_maintenance",
        {"repo": "sample", "action": "patch", "max_file_size_kb": 100},
    )
    assert not patch.is_error
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "patch",
        "--root",
        str(built_artifact.resolve()),
        "--max-file-size-kb",
        "100",
    ]


@pytest.mark.asyncio
async def test_maintenance_fix_export_gc_load_commands(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, built_artifact)
    calls: list[list[str]] = []

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "failed\n"

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _Proc()

    monkeypatch.setattr("batho.mcp.merged.maintenance.subprocess.run", _fake_run)

    fix = await app.call_tool(
        "batho_maintenance",
        {
            "repo": "sample",
            "action": "fix",
            "deep": True,
            "dry_run": True,
            "target": "graph",
            "phase": "integrity",
            "parallel": True,
        },
    )
    assert not fix.is_error
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "fix",
        "--root",
        str(built_artifact.resolve()),
        "--deep",
        "--dry-run",
        "--target",
        "graph",
        "--phase",
        "integrity",
        "--parallel",
    ]
    assert fix.structured_content["success"] is False
    assert fix.structured_content["exit_code"] == 1
    assert "failed" in fix.content[0].text

    export = await app.call_tool(
        "batho_maintenance",
        {
            "repo": "sample",
            "action": "export",
            "view": "symbols",
            "output": "out.json",
            "index_id": "idx-1",
            "filter_pattern": "src/**",
            "category": "source",
            "token_budget": 500,
            "json_mode": True,
            "include_relationships": True,
        },
    )
    assert not export.is_error
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "export",
        "--root",
        str(built_artifact.resolve()),
        "--view",
        "symbols",
        "--output",
        "out.json",
        "--index-id",
        "idx-1",
        "--filter",
        "src/**",
        "--category",
        "source",
        "--token-budget",
        "500",
        "--json",
        "--rel",
    ]

    gc_run = await app.call_tool(
        "batho_maintenance",
        {"repo": "sample", "action": "gc", "subcommand": "run", "run_uuid": "run-9"},
    )
    assert not gc_run.is_error
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "gc",
        "run",
        "--root",
        str(built_artifact.resolve()),
        "run-9",
    ]

    gc_runs = await app.call_tool(
        "batho_maintenance",
        {"repo": "sample", "action": "gc", "subcommand": "runs", "older_than": "7d"},
    )
    assert not gc_runs.is_error
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "gc",
        "runs",
        "--root",
        str(built_artifact.resolve()),
        "--older-than",
        "7d",
    ]

    load = await app.call_tool(
        "batho_maintenance",
        {
            "repo": "sample",
            "action": "load",
            "artifact_path": "artifact.zip",
            "force": True,
        },
    )
    assert not load.is_error
    assert calls[-1] == [
        sys.executable,
        "-m",
        "batho_cli",
        "load",
        "artifact.zip",
        "--root",
        str(built_artifact.resolve()),
        "--force",
    ]


@pytest.mark.asyncio
async def test_maintenance_subprocess_error_and_repo_resolution(
    built_artifact: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, built_artifact)

    def _boom(cmd, **kwargs):
        raise RuntimeError("spawn failed")

    monkeypatch.setattr("batho.mcp.merged.maintenance.subprocess.run", _boom)
    failed = await app.call_tool(
        "batho_maintenance", {"repo": "sample", "action": "patch"}
    )
    assert failed.is_error
    assert failed.structured_content["error_type"] == "external_error"
    assert "spawn failed" in failed.structured_content["message"]

    unresolved = await app.call_tool(
        "batho_maintenance", {"repo": "ghost", "action": "patch"}
    )
    assert unresolved.is_error
    assert "not registered" in unresolved.structured_content["message"].lower()
