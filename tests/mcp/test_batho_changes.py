"""tests/mcp/test_batho_changes.py — MT-8 merged batho_changes contract tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from fastmcp import FastMCP
from jsonschema import Draft202012Validator

from batho.mcp.delta_reader import find_latest_patch_run, read_delta
from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import changes as changes_module
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.mcp._support import reader_for_root as _get_reader
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
    FILE_CHANGELOG_SCHEMA,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

RUN_BASE = "build_1000_aa"
RUN_PATCH_1 = "patch_2000_bb"
RUN_PATCH_2 = "patch_3000_cc"
RUN_PLUGINS = "plugins_apply_4000_dd"

FILE_A = "pkg/a.py"
FILE_B = "pkg/b.py"
FILE_C = "pkg/c.py"

ENTITY_ALPHA = "ent|pkg/a.py::alpha"
ENTITY_BETA = "ent|pkg/a.py::beta"
ENTITY_GAMMA = "ent|pkg/b.py::gamma"
ENTITY_DELTA = "ent|pkg/b.py::delta"
ENTITY_EPSILON = "ent|pkg/c.py::epsilon"
ENTITY_ZETA = "ent|pkg/c.py::zeta"


def _run_row(
    run_uuid: str,
    *,
    started_at: str,
    status: str = "completed",
    git_commit: str | None = None,
    git_branch: str | None = None,
    entity_count: int = 10,
    rel_count: int = 20,
    file_count: int = 3,
) -> dict[str, Any]:
    return {
        "run_uuid": run_uuid,
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "started_at": started_at,
        "completed_at": started_at,
        "status": status,
        "git_commit": git_commit,
        "git_branch": git_branch,
        "root_path": "/tmp/repo",
        "entity_count": entity_count,
        "rel_count": rel_count,
        "file_count": file_count,
        "duration_ms": 100,
        "error_message": None,
    }


def _base_runs() -> list[dict[str, Any]]:
    return [
        _run_row(
            RUN_BASE,
            started_at="2026-12-01T00:00:00Z",
            git_commit="000aaa",
            git_branch="main",
            entity_count=10,
            rel_count=20,
            file_count=3,
        ),
        _run_row(
            RUN_PATCH_1,
            started_at="2026-12-02T00:00:00Z",
            git_commit="aaa111",
            git_branch="main",
            entity_count=11,
            rel_count=21,
            file_count=3,
        ),
        _run_row(
            RUN_PATCH_2,
            started_at="2026-12-03T00:00:00Z",
            git_commit="bbb222",
            git_branch="dev",
            entity_count=12,
            rel_count=22,
            file_count=3,
        ),
        _run_row(
            RUN_PLUGINS,
            started_at="2026-12-04T00:00:00Z",
            git_commit="bbb222",
            git_branch="dev",
            entity_count=12,
            rel_count=22,
            file_count=3,
        ),
    ]


def _cl(
    run_uuid: str,
    file_id: int,
    file_path: str | None,
    entity_id: str,
    entity_name: str,
    entity_type: str,
    change_kind: str,
    changed_fields: Any = None,
    old_hash: str | None = None,
    new_hash: str | None = None,
    base_run_uuid: str | None = None,
) -> dict[str, Any]:
    return {
        "run_uuid": run_uuid,
        "base_run_uuid": base_run_uuid,
        "file_id": file_id,
        "file_path": file_path,
        "entity_id": entity_id,
        "entity_name": entity_name,
        "entity_type": entity_type,
        "change_kind": change_kind,
        "changed_fields": changed_fields,
        "old_hash": old_hash,
        "new_hash": new_hash,
    }


def _base_changelog() -> list[dict[str, Any]]:
    return [
        _cl(
            RUN_BASE,
            1,
            FILE_A,
            ENTITY_ALPHA,
            "alpha",
            "FUNCTION",
            "added",
            ["initial"],
            None,
            "b0",
        ),
        _cl(
            RUN_PATCH_1,
            1,
            FILE_A,
            ENTITY_ALPHA,
            "alpha",
            "FUNCTION",
            "modified",
            ["signature"],
            "h1",
            "h2",
            RUN_BASE,
        ),
        _cl(
            RUN_PATCH_1,
            1,
            FILE_A,
            ENTITY_BETA,
            "Beta",
            "CLASS",
            "added",
            ["body"],
            None,
            "h3",
            RUN_BASE,
        ),
        _cl(
            RUN_PATCH_1,
            2,
            FILE_B,
            ENTITY_GAMMA,
            "gamma",
            "FUNCTION",
            "modified",
            None,
            "g1",
            "g2",
            RUN_BASE,
        ),
        _cl(
            RUN_PATCH_2,
            1,
            FILE_A,
            ENTITY_ALPHA,
            "alpha",
            "FUNCTION",
            "removed",
            ["signature", "decorators"],
            "h2",
            None,
            RUN_PATCH_1,
        ),
        _cl(
            RUN_PATCH_2,
            2,
            FILE_B,
            ENTITY_DELTA,
            "delta",
            "METHOD",
            "modified",
            ["signature"],
            "d1",
            "d2",
            RUN_PATCH_1,
        ),
        _cl(
            RUN_PATCH_2,
            3,
            FILE_C,
            ENTITY_EPSILON,
            "epsilon",
            "FUNCTION",
            "renamed",
            ["name"],
            "e1",
            "e2",
            RUN_PATCH_1,
        ),
        _cl(
            RUN_PLUGINS,
            1,
            FILE_A,
            ENTITY_ALPHA,
            "alpha",
            "FUNCTION",
            "modified",
            ["metadata"],
            "h2",
            "h2b",
            RUN_PATCH_2,
        ),
    ]


def _file_tracking_rows() -> list[dict[str, Any]]:
    return [
        {
            "file_id": idx,
            "file_path": path,
            "content_hash": f"hash-{idx}",
            "mtime_ns": None,
            "inode": None,
            "size": 10,
            "is_indexed": True,
            "last_run_uuid": None,
            "updated_at": "2026-12-19T00:00:00+00:00",
            "encoding": "utf-8",
        }
        for idx, path in ((1, FILE_A), (2, FILE_B), (3, FILE_C))
    ]


def _community_row(
    community_id: int,
    name: str,
    *,
    members: list[str] | None = None,
    heuristic_label: str | None = None,
    llm_label: str | None = None,
    parent_id: int | None = None,
    absorbed_into: int | None = None,
    level: int = 1,
) -> dict[str, Any]:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": len(members or []),
        "file_count": 1,
        "top_entities": None,
        "description": None,
        "file_paths": None,
        "member_entity_ids": members,
        "is_singleton": False,
        "absorbed_into": absorbed_into,
        "heuristic_label": heuristic_label,
        "parent_id": parent_id,
        "level": level,
        "llm_label": llm_label,
        "label_source": None,
        "label_input_hash": None,
        "label_model": None,
    }


def _base_communities() -> list[dict[str, Any]]:
    return [
        _community_row(
            100,
            "Root",
            members=[
                ENTITY_ALPHA,
                ENTITY_BETA,
                ENTITY_GAMMA,
                ENTITY_DELTA,
                ENTITY_EPSILON,
            ],
            level=0,
        ),
        _community_row(
            5,
            "Core",
            members=[ENTITY_ALPHA, ENTITY_BETA],
            parent_id=100,
            llm_label="Core Label",
            heuristic_label="Core Heuristic",
        ),
        _community_row(
            2,
            "Helpers",
            members=[ENTITY_GAMMA, ENTITY_DELTA],
            parent_id=100,
            heuristic_label="Helpers Label",
        ),
        _community_row(
            7,
            "Absorbed",
            members=[ENTITY_ALPHA],
            parent_id=100,
            absorbed_into=5,
        ),
        _community_row(
            9,
            "Unrelated",
            members=[ENTITY_ZETA],
            parent_id=100,
        ),
    ]


def _write_repo(
    tmp_path: Path,
    *,
    root_name: str = "repo",
    runs: list[dict[str, Any]] | None = None,
    changelog: list[dict[str, Any]] | None = None,
    communities: list[dict[str, Any]] | None = None,
    include_runs: bool = True,
    include_changelog: bool = True,
    include_communities: bool = True,
    json_changed_fields: bool = False,
    generation: int = 11,
) -> Path:
    root = tmp_path / root_name
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    active_files: dict[str, str] = {}

    write_simple_ipc(
        _file_tracking_rows(),
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    active_files["file_tracking"] = "file_tracking.v1.ipc"

    if include_runs:
        write_simple_ipc(
            runs if runs is not None else _base_runs(),
            ALL_SCHEMAS["runs"],
            artifact / "runs.v1.ipc",
        )
        active_files["runs"] = "runs.v1.ipc"

    if include_changelog:
        rows = changelog if changelog is not None else _base_changelog()
        if json_changed_fields:
            json_rows = []
            for row in rows:
                value = row.get("changed_fields")
                if isinstance(value, (list, tuple)):
                    text = json.dumps([str(item) for item in value])
                elif value is None:
                    text = None
                else:
                    text = str(value)
                json_rows.append({**row, "changed_fields": text})
            schema = FILE_CHANGELOG_SCHEMA.set(
                FILE_CHANGELOG_SCHEMA.get_field_index("changed_fields"),
                pa.field("changed_fields", pa.utf8(), nullable=True),
            )
            write_simple_ipc(
                json_rows,
                schema,
                artifact / "file_changelog.v1.ipc",
            )
        else:
            write_simple_ipc(
                rows,
                ALL_SCHEMAS["file_changelog"],
                artifact / "file_changelog.v1.ipc",
            )
        active_files["file_changelog"] = "file_changelog.v1.ipc"

    if include_communities:
        write_simple_ipc(
            communities if communities is not None else _base_communities(),
            ALL_SCHEMAS["communities"],
            artifact / "communities.ipc",
        )
        active_files["communities"] = "communities.ipc"

    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": generation,
        "active_files": active_files,
        "last_run_uuid": RUN_PATCH_2,
        "updated_at": "2026-12-19T00:00:00+00:00",
    }
    (artifact / "meta.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return root


def _make_app(
    tmp_path: Path,
    repo: Path,
    *,
    repo_name: str = "sample",
    profile: str = "harness",
    registry_name: str | None = None,
) -> Any:
    tag = registry_name or repo_name
    cfg = tmp_path / f"repos-{tag}-{profile}.json"
    RepoRegistry(config_path=cfg).add(repo_name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


async def _call_changes(app: Any, **kwargs: Any):
    payload: dict[str, Any] = {"repo": "sample"}
    payload.update(kwargs)
    return await app.call_tool("batho_changes", payload)


def _snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        stat = path.stat()
        snapshot[str(path.relative_to(root))] = (
            len(data),
            stat.st_mtime_ns,
            hashlib.sha256(data).hexdigest(),
        )
    return snapshot


@pytest.mark.asyncio
async def test_default_latest_patch_run_sorted_changes_and_communities(
    tmp_path: Path,
):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)
    res = await _call_changes(app)
    assert not res.is_error, res.content
    payload = res.structured_content

    assert payload["artifact_generation"] == 11
    assert payload["summary_only"] is False
    assert payload["runs"] == [
        {
            "run_uuid": RUN_PATCH_2,
            "run_type": "patch",
            "started_at": "2026-12-03T00:00:00Z",
            "status": "completed",
            "git_commit": "bbb222",
            "git_branch": "dev",
            "entity_count": 12,
            "rel_count": 22,
            "file_count": 3,
        }
    ]
    assert [
        (c["file_path"], c["entity_id"], c["change_kind"])
        for c in payload["changes"]
    ] == [
        (FILE_A, ENTITY_ALPHA, "removed"),
        (FILE_B, ENTITY_DELTA, "modified"),
        (FILE_C, ENTITY_EPSILON, "renamed"),
    ]
    assert payload["changes"][0] == {
        "run_uuid": RUN_PATCH_2,
        "file_path": FILE_A,
        "entity_id": ENTITY_ALPHA,
        "entity_name": "alpha",
        "entity_type": "FUNCTION",
        "change_kind": "removed",
        "changed_fields": ["signature", "decorators"],
        "old_hash": "h2",
        "new_hash": None,
    }
    assert payload["stats"] == {
        "total": 3,
        "by_change_kind": {
            "modified": 1,
            "removed": 1,
            "renamed": 1,
        },
        "by_entity_type": {
            "FUNCTION": 2,
            "METHOD": 1,
        },
    }
    assert payload["affected_communities"] == [
        {
            "community_id": 2,
            "label": "Helpers Label",
            "changed_entity_count": 1,
        },
        {
            "community_id": 5,
            "label": "Core Label",
            "changed_entity_count": 1,
        },
    ]
    meta = payload["meta"]
    assert meta["repo"] == "sample"
    assert meta["resolved_via"] == "explicit"
    assert meta["artifact_generation"] == 11
    assert meta["applied_filters"] == {}
    assert meta["pagination"] == {
        "limit": 100,
        "offset": 0,
        "total": 3,
        "next_offset": None,
        "truncated": False,
    }
    assert "changelog_unavailable" not in meta
    assert "communities_unavailable" not in meta
    text = res.content[0].text
    assert "Batho Changes" in text
    assert RUN_PATCH_2 in text
    assert "### Changes (3)" in text
    assert "Helpers Label" in text


@pytest.mark.asyncio
async def test_run_id_selection_and_run_type_derivation(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)

    base = await _call_changes(app, run_id=RUN_BASE)
    assert not base.is_error, base.content
    base_payload = base.structured_content
    assert [r["run_uuid"] for r in base_payload["runs"]] == [RUN_BASE]
    assert base_payload["runs"][0]["run_type"] == "build"
    assert [c["entity_id"] for c in base_payload["changes"]] == [ENTITY_ALPHA]
    assert base_payload["changes"][0]["changed_fields"] == ["initial"]

    plugins = await _call_changes(app, run_id=RUN_PLUGINS)
    assert not plugins.is_error, plugins.content
    plugins_payload = plugins.structured_content
    assert [r["run_uuid"] for r in plugins_payload["runs"]] == [RUN_PLUGINS]
    assert plugins_payload["runs"][0]["run_type"] == "plugins_apply"
    assert plugins_payload["stats"]["total"] == 1

    patch1 = await _call_changes(app, run_id=RUN_PATCH_1)
    assert [
        (c["file_path"], c["entity_id"], c["change_kind"])
        for c in patch1.structured_content["changes"]
    ] == [
        (FILE_A, ENTITY_ALPHA, "modified"),
        (FILE_A, ENTITY_BETA, "added"),
        (FILE_B, ENTITY_GAMMA, "modified"),
    ]
    assert patch1.structured_content["changes"][2]["changed_fields"] == []
    assert patch1.structured_content["meta"]["applied_filters"] == {
        "run_id": RUN_PATCH_1
    }


@pytest.mark.asyncio
async def test_range_selection_inclusive_and_bounds(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)

    both = await _call_changes(
        app, since=RUN_PATCH_1, to_run_id=RUN_PATCH_2
    )
    assert not both.is_error, both.content
    payload = both.structured_content
    assert [r["run_uuid"] for r in payload["runs"]] == [
        RUN_PATCH_1,
        RUN_PATCH_2,
    ]
    assert [c["run_uuid"] for c in payload["changes"]] == (
        [RUN_PATCH_1] * 3 + [RUN_PATCH_2] * 3
    )
    assert payload["stats"]["total"] == 6
    assert payload["stats"]["by_change_kind"] == {
        "added": 1,
        "modified": 3,
        "removed": 1,
        "renamed": 1,
    }
    assert payload["meta"]["applied_filters"] == {
        "since": RUN_PATCH_1,
        "to_run_id": RUN_PATCH_2,
    }
    assert payload["affected_communities"] == [
        {
            "community_id": 2,
            "label": "Helpers Label",
            "changed_entity_count": 2,
        },
        {
            "community_id": 5,
            "label": "Core Label",
            "changed_entity_count": 2,
        },
    ]

    since_only = await _call_changes(app, since=RUN_PATCH_2)
    assert not since_only.is_error, since_only.content
    since_payload = since_only.structured_content
    assert [r["run_uuid"] for r in since_payload["runs"]] == [
        RUN_PATCH_2,
        RUN_PLUGINS,
    ]
    assert [c["run_uuid"] for c in since_payload["changes"]] == (
        [RUN_PATCH_2] * 3 + [RUN_PLUGINS]
    )
    assert since_payload["stats"]["total"] == 4

    to_only = await _call_changes(app, to_run_id=RUN_PATCH_1)
    assert not to_only.is_error, to_only.content
    to_payload = to_only.structured_content
    assert [r["run_uuid"] for r in to_payload["runs"]] == [
        RUN_BASE,
        RUN_PATCH_1,
    ]
    assert [c["run_uuid"] for c in to_payload["changes"]] == (
        [RUN_BASE] + [RUN_PATCH_1] * 3
    )

    reversed_range = await _call_changes(
        app, since=RUN_PATCH_2, to_run_id=RUN_PATCH_1
    )
    assert reversed_range.is_error
    assert reversed_range.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_filters_change_kind_entity_type_and_file_path(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)

    kind = await _call_changes(
        app, run_id=RUN_PATCH_1, change_kind="modified"
    )
    assert not kind.is_error, kind.content
    assert [c["entity_id"] for c in kind.structured_content["changes"]] == [
        ENTITY_ALPHA,
        ENTITY_GAMMA,
    ]
    assert kind.structured_content["stats"] == {
        "total": 2,
        "by_change_kind": {"modified": 2},
        "by_entity_type": {"FUNCTION": 2},
    }

    etype = await _call_changes(
        app, run_id=RUN_PATCH_1, entity_type="function"
    )
    assert not etype.is_error, etype.content
    assert [c["entity_id"] for c in etype.structured_content["changes"]] == [
        ENTITY_ALPHA,
        ENTITY_GAMMA,
    ]
    assert etype.structured_content["meta"]["applied_filters"] == {
        "run_id": RUN_PATCH_1,
        "entity_type": "FUNCTION",
    }

    by_file = await _call_changes(app, run_id=RUN_PATCH_1, file_path=FILE_B)
    assert not by_file.is_error, by_file.content
    assert [c["entity_id"] for c in by_file.structured_content["changes"]] == [
        ENTITY_GAMMA
    ]
    assert by_file.structured_content["meta"]["applied_filters"] == {
        "run_id": RUN_PATCH_1,
        "file_path": FILE_B,
    }

    backslash = await _call_changes(
        app, run_id=RUN_PATCH_1, file_path="pkg\\b.py"
    )
    assert [c["entity_id"] for c in backslash.structured_content["changes"]] == [
        ENTITY_GAMMA
    ]
    assert backslash.structured_content["meta"]["applied_filters"][
        "file_path"
    ] == FILE_B

    empty = await _call_changes(
        app,
        run_id=RUN_PATCH_1,
        change_kind="modified",
        entity_type="class",
    )
    assert not empty.is_error, empty.content
    empty_payload = empty.structured_content
    assert empty_payload["changes"] == []
    assert empty_payload["stats"] == {
        "total": 0,
        "by_change_kind": {},
        "by_entity_type": {},
    }
    assert empty_payload["affected_communities"] == []
    assert empty_payload["meta"]["pagination"] == {
        "limit": 100,
        "offset": 0,
        "total": 0,
        "next_offset": None,
        "truncated": False,
    }


@pytest.mark.asyncio
async def test_summary_only_omits_changes_and_nulls_pagination(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)

    res = await _call_changes(
        app, run_id=RUN_PATCH_1, summary_only=True, limit=1, offset=1
    )
    assert not res.is_error, res.content
    payload = res.structured_content
    assert "changes" not in payload
    assert payload["summary_only"] is True
    assert payload["meta"]["pagination"] is None
    assert payload["stats"] == {
        "total": 3,
        "by_change_kind": {"added": 1, "modified": 2},
        "by_entity_type": {"CLASS": 1, "FUNCTION": 2},
    }
    assert [r["run_uuid"] for r in payload["runs"]] == [RUN_PATCH_1]
    assert payload["affected_communities"] == [
        {
            "community_id": 2,
            "label": "Helpers Label",
            "changed_entity_count": 1,
        },
        {
            "community_id": 5,
            "label": "Core Label",
            "changed_entity_count": 2,
        },
    ]
    assert "summary_only=true" in res.content[0].text


@pytest.mark.asyncio
async def test_missing_changelog_and_communities_degrade(tmp_path: Path):
    root = _write_repo(tmp_path, include_changelog=False)
    app = _make_app(tmp_path, root)

    res = await _call_changes(app, run_id=RUN_PATCH_1)
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["changes"] == []
    assert payload["stats"] == {
        "total": 0,
        "by_change_kind": {},
        "by_entity_type": {},
    }
    assert payload["meta"]["changelog_unavailable"] is True
    assert "communities_unavailable" not in payload["meta"]
    assert payload["meta"]["pagination"] == {
        "limit": 100,
        "offset": 0,
        "total": 0,
        "next_offset": None,
        "truncated": False,
    }
    assert [r["run_uuid"] for r in payload["runs"]] == [RUN_PATCH_1]

    no_comm = _write_repo(
        tmp_path,
        root_name="repo_no_comm",
        include_communities=False,
    )
    app_no_comm = _make_app(tmp_path, no_comm)
    missing_comm = await _call_changes(app_no_comm, run_id=RUN_PATCH_1)
    assert not missing_comm.is_error, missing_comm.content
    assert missing_comm.structured_content["affected_communities"] == []
    assert (
        missing_comm.structured_content["meta"]["communities_unavailable"]
        is True
    )

    skipped = await _call_changes(
        app,
        run_id=RUN_PATCH_1,
        include_community_impact=False,
    )
    assert not skipped.is_error, skipped.content
    assert skipped.structured_content["affected_communities"] == []
    assert "communities_unavailable" not in skipped.structured_content["meta"]

    no_runs = _write_repo(
        tmp_path,
        root_name="repo_no_runs",
        include_runs=False,
        include_changelog=False,
    )
    app_no_runs = _make_app(tmp_path, no_runs)
    degraded = await _call_changes(app_no_runs)
    assert not degraded.is_error, degraded.content
    assert degraded.structured_content["runs"] == []
    assert degraded.structured_content["changes"] == []
    assert degraded.structured_content["meta"]["runs_unavailable"] is True
    assert degraded.structured_content["meta"]["changelog_unavailable"] is True


@pytest.mark.asyncio
async def test_unknown_run_errors_recent_ids_and_mutual_exclusion(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)

    recent = [RUN_PLUGINS, RUN_PATCH_2, RUN_PATCH_1, RUN_BASE]
    for kwargs in (
        {"run_id": "missing_run"},
        {"since": "missing_since"},
        {"to_run_id": "missing_to"},
    ):
        res = await _call_changes(app, **kwargs)
        assert res.is_error, kwargs
        assert res.structured_content["error_type"] == "client_error"
        assert res.structured_content["retryable"] is False
        hint = res.structured_content["hint"]
        for run_uuid in recent:
            assert run_uuid in hint
        param = next(iter(kwargs))
        assert res.structured_content["details"]["parameter"] == param
        assert res.structured_content["details"]["recent_run_ids"] == recent

    for kwargs in (
        {"run_id": RUN_PATCH_1, "since": RUN_BASE},
        {"run_id": RUN_PATCH_1, "to_run_id": RUN_PATCH_2},
        {"run_id": RUN_PATCH_1, "since": RUN_BASE, "to_run_id": RUN_PATCH_2},
    ):
        res = await _call_changes(app, **kwargs)
        assert res.is_error, kwargs
        assert res.structured_content["error_type"] == "client_error"
        assert "mutually exclusive" in res.structured_content["message"]


@pytest.mark.asyncio
async def test_pagination_limit_cap_and_determinism(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)

    page1 = await _call_changes(
        app, run_id=RUN_PATCH_1, limit=2, offset=0
    )
    assert not page1.is_error, page1.content
    p1 = page1.structured_content
    assert [c["entity_id"] for c in p1["changes"]] == [
        ENTITY_ALPHA,
        ENTITY_BETA,
    ]
    assert p1["meta"]["pagination"] == {
        "limit": 2,
        "offset": 0,
        "total": 3,
        "next_offset": 2,
        "truncated": True,
    }

    page2 = await _call_changes(
        app, run_id=RUN_PATCH_1, limit=2, offset=2
    )
    p2 = page2.structured_content
    assert [c["entity_id"] for c in p2["changes"]] == [ENTITY_GAMMA]
    assert p2["meta"]["pagination"] == {
        "limit": 2,
        "offset": 2,
        "total": 3,
        "next_offset": None,
        "truncated": False,
    }

    beyond = await _call_changes(
        app, run_id=RUN_PATCH_1, limit=2, offset=50
    )
    assert beyond.structured_content["changes"] == []
    assert beyond.structured_content["meta"]["pagination"] == {
        "limit": 2,
        "offset": 50,
        "total": 3,
        "next_offset": None,
        "truncated": False,
    }
    assert beyond.structured_content["stats"]["total"] == 3

    extra_rows = [
        _cl(
            RUN_PATCH_2,
            3,
            "pkg/z.py",
            f"ent|pkg/z.py::e{idx:04d}",
            f"e{idx:04d}",
            "FUNCTION",
            "modified",
            ["signature"],
            f"old-{idx}",
            f"new-{idx}",
            RUN_PATCH_1,
        )
        for idx in range(520)
    ]
    big_root = _write_repo(
        tmp_path,
        root_name="big_repo",
        changelog=_base_changelog() + extra_rows,
    )
    big_app = _make_app(tmp_path, big_root)
    capped = await _call_changes(
        big_app, run_id=RUN_PATCH_2, limit=5000
    )
    assert not capped.is_error, capped.content
    capped_payload = capped.structured_content
    assert len(capped_payload["changes"]) == 500
    assert capped_payload["stats"]["total"] == 523
    assert capped_payload["meta"]["pagination"] == {
        "limit": 500,
        "offset": 0,
        "total": 523,
        "next_offset": 500,
        "truncated": True,
    }

    first = await _call_changes(app, run_id=RUN_PATCH_1)
    second = await _call_changes(app, run_id=RUN_PATCH_1)
    assert first.structured_content == second.structured_content
    assert first.content[0].text == second.content[0].text

    reversed_root = _write_repo(
        tmp_path,
        root_name="reversed_repo",
        changelog=list(reversed(_base_changelog())),
    )
    reversed_app = _make_app(
        tmp_path,
        reversed_root,
        registry_name="reversed",
    )
    reversed_res = await _call_changes(reversed_app, run_id=RUN_PATCH_1)
    assert reversed_res.structured_content == first.structured_content
    assert reversed_res.content[0].text == first.content[0].text


@pytest.mark.asyncio
async def test_changed_fields_json_strings_and_single_element(tmp_path: Path):
    rows = [
        _cl(
            RUN_PATCH_1,
            1,
            FILE_A,
            ENTITY_ALPHA,
            "alpha",
            "FUNCTION",
            "modified",
            '["signature", "decorators"]',
            "h1",
            "h2",
        ),
        _cl(
            RUN_PATCH_1,
            1,
            FILE_A,
            ENTITY_BETA,
            "Beta",
            "CLASS",
            "modified",
            '"body"',
            "b1",
            "b2",
        ),
        _cl(
            RUN_PATCH_1,
            2,
            FILE_B,
            ENTITY_GAMMA,
            "gamma",
            "FUNCTION",
            "modified",
            '["signature"]',
            "g1",
            "g2",
        ),
        _cl(
            RUN_PATCH_1,
            2,
            FILE_B,
            ENTITY_DELTA,
            "delta",
            "METHOD",
            "modified",
            "docstring",
            "d1",
            "d2",
        ),
        _cl(
            RUN_PATCH_1,
            3,
            FILE_C,
            ENTITY_EPSILON,
            "epsilon",
            "FUNCTION",
            "modified",
            None,
            "e1",
            "e2",
        ),
    ]
    root = _write_repo(
        tmp_path,
        changelog=rows,
        json_changed_fields=True,
    )
    app = _make_app(tmp_path, root)
    res = await _call_changes(app, run_id=RUN_PATCH_1)
    assert not res.is_error, res.content
    fields = {
        change["entity_id"]: change["changed_fields"]
        for change in res.structured_content["changes"]
    }
    assert fields == {
        ENTITY_ALPHA: ["signature", "decorators"],
        ENTITY_BETA: ["body"],
        ENTITY_DELTA: ["docstring"],
        ENTITY_EPSILON: [],
        ENTITY_GAMMA: ["signature"],
    }


@pytest.mark.asyncio
async def test_schema_title_meta_annotations_and_validation(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)
    tools = await app.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_changes" in tool_map
    tool = tool_map["batho_changes"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.meta["batho.toolset"] == "retrieval"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    annotations = tool.annotations
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False
    assert annotations.openWorldHint is False
    assert annotations.idempotentHint is True
    assert changes_module.TOOL_NAMES == ("batho_changes",)

    schema = tool.output_schema
    assert schema.get("x-batho-schema-version") == 1
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    payloads = [
        (await _call_changes(app)).structured_content,
        (await _call_changes(app, run_id=RUN_PATCH_1)).structured_content,
        (
            await _call_changes(
                app,
                since=RUN_PATCH_1,
                to_run_id=RUN_PATCH_2,
                limit=2,
            )
        ).structured_content,
        (
            await _call_changes(
                app, run_id=RUN_PATCH_1, summary_only=True
            )
        ).structured_content,
        (
            await _call_changes(
                app, run_id=RUN_PATCH_1, response_format="detailed"
            )
        ).structured_content,
    ]
    for payload in payloads:
        errors = sorted(
            validator.iter_errors(payload), key=lambda err: list(err.path)
        )
        assert not errors, "\n".join(
            f"{list(err.path)}: {err.message}" for err in errors
        )

    no_comm_root = _write_repo(
        tmp_path,
        root_name="no_comm_schema",
        include_communities=False,
    )
    no_comm_app = _make_app(tmp_path, no_comm_root)
    no_comm_payload = (
        await _call_changes(no_comm_app, run_id=RUN_PATCH_1)
    ).structured_content
    assert not list(validator.iter_errors(no_comm_payload))

    err_res = await _call_changes(app, run_id="does_not_exist")
    assert err_res.is_error
    assert not list(validator.iter_errors(err_res.structured_content))

    invalid_calls = [
        {"response_format": "verbose"},
        {"limit": 0},
        {"offset": -1},
        {"change_kind": "bogus"},
        {"run_id": "  "},
        {"since": ""},
        {"to_run_id": "   "},
        {"entity_type": ""},
        {"file_path": "   "},
        {"run_id": RUN_PATCH_1, "since": RUN_BASE},
    ]
    for kwargs in invalid_calls:
        res = await _call_changes(app, **kwargs)
        assert res.is_error, kwargs
        assert res.structured_content["error_type"] == "client_error", kwargs


@pytest.mark.asyncio
async def test_no_writes_to_artifact(tmp_path: Path):
    root = _write_repo(tmp_path)
    app = _make_app(tmp_path, root)
    before = _snapshot(root)
    for kwargs in (
        {},
        {"run_id": RUN_PATCH_1},
        {"since": RUN_PATCH_1, "to_run_id": RUN_PATCH_2, "limit": 2},
        {"run_id": RUN_PATCH_1, "summary_only": True},
        {"run_id": RUN_PATCH_1, "response_format": "detailed"},
    ):
        res = await _call_changes(app, **kwargs)
        assert not res.is_error, res.content
    after = _snapshot(root)
    assert after == before


def test_profile_registration_and_default_exclusion(tmp_path: Path):
    root = _write_repo(tmp_path)

    default_names = {
        tool.name
        for tool in asyncio.run(
            _make_app(tmp_path, root, profile="default").list_tools()
        )
    }
    assert "batho_changes" not in default_names

    for profile in ("harness", "harness-apply", "all"):
        names = {
            tool.name
            for tool in asyncio.run(
                _make_app(tmp_path, root, profile=profile).list_tools()
            )
        }
        assert "batho_changes" in names, profile

    gated_app = FastMCP("gated")
    gated_ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=gated_app,
    )
    changes_module.register(gated_app, gated_ctx)
    assert asyncio.run(gated_app.list_tools()) == []

    allowed_app = FastMCP("allowed")
    allowed_ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset({"batho_changes"}),
        app=allowed_app,
    )
    changes_module.register(allowed_app, allowed_ctx)
    allowed_names = {
        tool.name for tool in asyncio.run(allowed_app.list_tools())
    }
    assert allowed_names == {"batho_changes"}


def _normalize_fields(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _change_signature(row: dict[str, Any], file_paths: dict[Any, str]) -> tuple[Any, ...]:
    raw_path = row.get("file_path")
    if not isinstance(raw_path, str) or not raw_path:
        raw_path = file_paths.get(row.get("file_id"), "")
    return (
        str(row.get("run_uuid") or ""),
        str(raw_path or ""),
        str(row.get("entity_id") or ""),
        str(row.get("entity_name") or ""),
        str(row.get("entity_type") or ""),
        str(row.get("change_kind") or ""),
        tuple(_normalize_fields(row.get("changed_fields"))),
        row.get("old_hash"),
        row.get("new_hash"),
    )


@pytest.mark.asyncio
async def test_single_run_delta_parity_with_get_delta(
    tmp_path: Path, patched_artifact: Path
):
    reader = _get_reader(str(patched_artifact))
    run_id = find_latest_patch_run(reader)
    assert run_id is not None
    file_paths = {
        row.get("file_id"): path
        for path, row in reader.get_all_file_tracking().items()
    }

    legacy_explicit, _delta_stats, _run_info = read_delta(
        reader, run_id=run_id, limit=10000
    )
    assert legacy_explicit
    app = _make_app(tmp_path, patched_artifact, profile="harness")
    res = await _call_changes(app, run_id=run_id, limit=500)
    assert not res.is_error, res.content
    payload = res.structured_content
    assert [r["run_uuid"] for r in payload["runs"]] == [run_id]
    legacy_sigs = sorted(
        _change_signature(row, file_paths) for row in legacy_explicit
    )
    new_sigs = sorted(
        _change_signature(change, file_paths)
        for change in payload["changes"]
    )
    assert new_sigs == legacy_sigs

    legacy_default, _stats, legacy_run_info = read_delta(
        reader, limit=10000
    )
    assert legacy_run_info is not None
    default_res = await _call_changes(app, limit=500)
    assert not default_res.is_error, default_res.content
    default_payload = default_res.structured_content
    assert default_payload["runs"][0]["run_uuid"] == legacy_run_info["run_uuid"]
    assert sorted(
        _change_signature(change, file_paths)
        for change in default_payload["changes"]
    ) == sorted(
        _change_signature(row, file_paths) for row in legacy_default
    )
