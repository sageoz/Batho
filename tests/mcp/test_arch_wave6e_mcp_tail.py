"""tests/mcp/test_arch_wave6e_mcp_tail.py — Wave 6E MCP residual-tail regression tests."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from batho.mcp.delta_reader import find_latest_patch_run, read_delta
from batho.mcp.merged import changes as changes_module
from batho.mcp.merged import refine_plan as refine_plan_module
from batho.mcp.merged import verify as verify_module
from batho.mcp.profiles import (
    ALL_TOOL_NAMES,
    LEGACY_TOOL_NAMES,
    MERGED_TOOL_NAMES,
    PROFILE_TOOLS,
    SESSION_TOOL_NAMES,
)
from batho.mcp.registry import RepoEntry, RepoRegistry
from batho.mcp.server import create_app
from batho.mcp.tools_impl.toolsets import DEFAULT_DISABLED_TOOLS
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc
from batho.mcp._support import reader_for_root

SEED = "ent|pkg/seed.py::seed"
CALLER = "ent|pkg/caller.py::caller"
TEST_ENTITY = "ent|pkg/test_seed.py::test_seed"
ALPHA = "ent|pkg/alpha.py::alpha"
BETA = "ent|pkg/beta.py::beta"

RUN_BASE = "build_1000_aa"
RUN_PATCH = "patch_2000_bb"


def _file_row(file_id: int, file_path: str) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "file_path": file_path,
        "content_hash": f"hash-{file_id}",
        "mtime_ns": None,
        "inode": None,
        "size": 10,
        "is_indexed": True,
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
        "encoding": "utf-8",
    }


def _ent(
    file_id: int,
    entity_id: str,
    name: str,
    *,
    entity_type: str = "FUNCTION",
    start_line: int = 1,
    end_line: int | None = None,
    signature: str | None = None,
    exported: bool = False,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "name": name,
        "entity_type": entity_type,
        "start_line": start_line,
        "end_line": end_line if end_line is not None else start_line + 1,
        "signature": signature,
        "content_hash": None,
        "is_exported": exported,
        "fqn": name,
        "metadata_json": json.dumps(meta) if meta is not None else None,
    }


def _rel(
    file_id: int,
    source_id: str,
    target_id: str,
    relation_type: str = "CALLS",
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "source_id": source_id,
        "target_id": target_id,
        "relation_type": relation_type,
        "metadata_json": None,
        "roles": 0,
        "confidence": 1.0,
    }


def _community_row(
    community_id: int,
    name: str,
    *,
    members: list[str] | None = None,
    file_paths: list[str] | None = None,
    heuristic_label: str | None = None,
    llm_label: str | None = None,
    parent_id: int | None = None,
    absorbed_into: int | None = None,
    level: int = 0,
) -> dict[str, Any]:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": len(members or []),
        "file_count": len(file_paths or []),
        "top_entities": None,
        "description": None,
        "file_paths": file_paths,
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


def _run_row(
    run_uuid: str,
    started_at: str,
    *,
    completed_at: str | None = None,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "run_uuid": run_uuid,
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "started_at": started_at,
        "completed_at": completed_at,
        "status": status,
        "git_commit": None,
        "git_branch": None,
        "root_path": "/tmp/repo",
        "entity_count": 1,
        "rel_count": 1,
        "file_count": 1,
        "duration_ms": 1,
        "error_message": None,
    }


def _changelog_row(
    run_uuid: str,
    file_id: int,
    file_path: str | None,
    entity_id: str,
    change_kind: str,
) -> dict[str, Any]:
    return {
        "run_uuid": run_uuid,
        "base_run_uuid": RUN_BASE,
        "file_id": file_id,
        "file_path": file_path,
        "entity_id": entity_id,
        "entity_name": entity_id.rsplit("::", 1)[-1],
        "entity_type": "FUNCTION",
        "change_kind": change_kind,
        "changed_fields": ["body"],
        "old_hash": "old",
        "new_hash": None,
    }


def _write_bundle(
    tmp_path: Path,
    *,
    root_name: str = "repo",
    files: dict[int, str] | None = None,
    entities: list[dict[str, Any]] | None = None,
    rels: list[dict[str, Any]] | None = None,
    communities: list[dict[str, Any]] | None = None,
    runs: list[dict[str, Any]] | None = None,
    changelog: list[dict[str, Any]] | None = None,
    include_communities: bool = True,
    include_runs: bool = False,
    generation: int = 7,
) -> Path:
    root = tmp_path / root_name
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    if files is None:
        files = {1: "pkg/alpha.py", 2: "pkg/beta.py"}
    if entities is None:
        entities = [
            _ent(1, ALPHA, "alpha"),
            _ent(2, BETA, "beta"),
        ]
    active_files: dict[str, str] = {}

    write_simple_ipc(
        [_file_row(fid, path) for fid, path in sorted(files.items())],
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    active_files["file_tracking"] = "file_tracking.v1.ipc"

    write_simple_ipc(
        entities, ALL_SCHEMAS["agent_views"], artifact / "agent_views.v1.ipc"
    )
    active_files["agent_views"] = "agent_views.v1.ipc"

    write_simple_ipc(
        rels if rels is not None else [],
        ALL_SCHEMAS["rels_views"],
        artifact / "rels_views.v1.ipc",
    )
    active_files["rels_views"] = "rels_views.v1.ipc"

    if include_communities:
        write_simple_ipc(
            communities if communities is not None else [],
            ALL_SCHEMAS["communities"],
            artifact / "communities.ipc",
        )
        active_files["communities"] = "communities.ipc"

    if include_runs:
        write_simple_ipc(
            runs if runs is not None else [],
            ALL_SCHEMAS["runs"],
            artifact / "runs.v1.ipc",
        )
        active_files["runs"] = "runs.v1.ipc"

    if changelog is not None:
        write_simple_ipc(
            changelog,
            ALL_SCHEMAS["file_changelog"],
            artifact / "file_changelog.v1.ipc",
        )
        active_files["file_changelog"] = "file_changelog.v1.ipc"

    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": generation,
        "active_files": active_files,
        "last_run_uuid": RUN_PATCH,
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
) -> Any:
    cfg = tmp_path / f"repos-{repo_name}-{profile}.json"
    RepoRegistry(config_path=cfg).add(repo_name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


def _call(app: Any, tool: str, **kwargs: Any) -> Any:
    payload = {"repo": "sample", **kwargs}
    return asyncio.run(app.call_tool(tool, payload))


def _impact_bundle(tmp_path: Path, **kwargs: Any) -> Path:
    files = {1: "pkg/seed.py", 2: "pkg/caller.py"}
    entities = [
        _ent(1, SEED, "seed", start_line=1, meta={"bsg.category": "SOURCE"}),
        _ent(2, CALLER, "caller", start_line=5, meta={"bsg.category": "SOURCE"}),
    ]
    rels = [_rel(2, CALLER, SEED, "CALLS")]
    return _write_bundle(
        tmp_path, files=files, entities=entities, rels=rels, **kwargs
    )


def test_arch_mcp_008_read_artifact_table_not_null_predicate(tmp_path: Path) -> None:
    files = {1: "pkg/alpha.py"}
    entities = [
        _ent(
            1,
            "ent|pkg/alpha.py::with_sig",
            "with_sig",
            signature="def with_sig():",
        ),
        _ent(1, "ent|pkg/alpha.py::no_sig", "no_sig", signature=None),
    ]
    root = _write_bundle(tmp_path, files=files, entities=entities)
    app = _make_app(tmp_path, root)

    not_null = _call(
        app,
        "read_artifact_table",
        table="agent_views",
        where={"column": "signature", "op": "not_null"},
        columns=["entity_id", "signature"],
        limit=10,
    )
    assert not not_null.is_error, not_null.content
    nn_payload = not_null.structured_content
    assert {row["entity_id"] for row in nn_payload["rows"]} == {
        "ent|pkg/alpha.py::with_sig"
    }
    assert all(row["signature"] is not None for row in nn_payload["rows"])

    is_null = _call(
        app,
        "read_artifact_table",
        table="agent_views",
        where={"column": "signature", "op": "is_null"},
        columns=["entity_id", "signature"],
        limit=10,
    )
    assert not is_null.is_error, is_null.content
    null_payload = is_null.structured_content
    assert {row["entity_id"] for row in null_payload["rows"]} == {
        "ent|pkg/alpha.py::no_sig"
    }
    assert (
        nn_payload["total_unfiltered"] + null_payload["total_unfiltered"] == 2
    )

    bad_op = _call(
        app,
        "read_artifact_table",
        table="agent_views",
        where={"column": "signature", "op": "not-null"},
    )
    assert bad_op.is_error
    assert bad_op.structured_content["error_type"] == "client_error"


def test_arch_mcp_027_read_delta_keeps_deleted_file_changelog_rows(
    tmp_path: Path,
) -> None:
    root = _write_bundle(
        tmp_path,
        files={1: "pkg/current.py"},
        runs=[_run_row(RUN_PATCH, "2026-12-02T00:00:00Z")],
        changelog=[
            _changelog_row(
                RUN_PATCH, 2, "pkg/gone.py", "ent|pkg/gone.py::old", "removed"
            )
        ],
        include_runs=True,
    )
    reader = reader_for_root(str(root))
    assert reader.file_id_for_path("pkg/gone.py") is None

    changes, _stats, run_info = read_delta(
        reader, run_id=RUN_PATCH, file_path="pkg/gone.py"
    )
    assert [c["entity_id"] for c in changes] == ["ent|pkg/gone.py::old"]
    assert changes[0]["change_kind"] == "removed"
    assert changes[0]["file_path"] == "pkg/gone.py"
    assert run_info is not None

    missing = read_delta(reader, run_id=RUN_PATCH, file_path="pkg/other.py")
    assert missing[0] == []


def test_arch_mcp_032_repo_entry_is_frozen_and_slots() -> None:
    entry = RepoEntry(name="sample", path="/tmp/sample")
    assert not hasattr(entry, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.sync_state = "pending"
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.status = "ready"

    evolved = dataclasses.replace(entry, sync_state="patching")
    assert evolved.sync_state == "patching"
    assert entry.sync_state == "idle"


def test_arch_mcp_033_instruction_tool_counts_match_profiles() -> None:
    from batho.mcp.instructions import INSTRUCTIONS

    default_registered = len(PROFILE_TOOLS["default"])
    assert default_registered == len(LEGACY_TOOL_NAMES) + len(SESSION_TOOL_NAMES)
    assert default_registered == 29
    admin_disabled = len(DEFAULT_DISABLED_TOOLS)
    assert admin_disabled == 4
    default_exposed = default_registered - admin_disabled
    sessions_off_registered = len(LEGACY_TOOL_NAMES)
    sessions_off_exposed = sessions_off_registered - admin_disabled
    assert len(MERGED_TOOL_NAMES) == 13
    assert len(ALL_TOOL_NAMES) == 42

    expected_phrase = (
        f"Default profile: {default_registered} registered tools "
        f"({default_exposed} exposed; {admin_disabled} admin disabled; "
        f"with sessions disabled: {sessions_off_registered} tools / "
        f"{sessions_off_exposed} exposed)."
    )
    normalized = " ".join(INSTRUCTIONS.split())
    assert expected_phrase in normalized
    assert (
        f"legacy {sessions_off_registered}-tool default surface "
        f"({sessions_off_exposed} exposed by default)"
    ) in normalized
    assert f"`harness` {len(PROFILE_TOOLS['harness'])}" in normalized
    assert (
        f"`harness-apply` {len(PROFILE_TOOLS['harness-apply'])}"
    ) in normalized
    assert f"`all` {len(PROFILE_TOOLS['all'])} canonical tools" in normalized


class _FakeRunsReader:
    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self._runs = runs

    def get_all_runs(self) -> list[dict[str, Any]]:
        return list(self._runs)


def test_arch_mcp_038_find_latest_patch_run_explicit_order(
    tmp_path: Path,
) -> None:
    patch_old = _run_row(
        "patch_1000_aa",
        "2026-12-01T00:00:00Z",
        completed_at="2026-12-01T00:10:00Z",
    )
    patch_new = _run_row(
        "patch_2000_bb",
        "2026-12-02T00:00:00Z",
        completed_at="2026-12-02T00:10:00Z",
    )
    patch_tie_a = _run_row(
        "patch_3000_aa",
        "2026-12-03T00:00:00Z",
        completed_at="2026-12-03T00:10:00Z",
    )
    patch_tie_b = _run_row(
        "patch_3000_bb",
        "2026-12-03T00:00:00Z",
        completed_at="2026-12-03T00:10:00Z",
    )
    build_later = _run_row(
        RUN_BASE,
        "2026-12-09T00:00:00Z",
        completed_at="2026-12-09T00:10:00Z",
    )
    runs = [patch_old, patch_new, patch_tie_a, patch_tie_b, build_later]
    results = {
        find_latest_patch_run(_FakeRunsReader(list(order)))
        for order in itertools.permutations(runs)
    }
    assert len(results) == 1
    assert next(iter(results)) == "patch_3000_aa"

    no_patch = [
        _run_row("build_1000_aa", "2026-12-01T00:00:00Z"),
        _run_row("build_3000_cc", "2026-12-03T00:00:00Z"),
        _run_row("build_2000_bb", "2026-12-02T00:00:00Z"),
    ]
    no_patch_results = {
        find_latest_patch_run(_FakeRunsReader(list(order)))
        for order in itertools.permutations(no_patch)
    }
    assert no_patch_results == {"build_3000_cc"}

    assert find_latest_patch_run(_FakeRunsReader([])) is None


def test_arch_mcp_merged_010_file_scope_error_parity(tmp_path: Path) -> None:
    root = _impact_bundle(tmp_path)
    app = _make_app(tmp_path, root)

    for bad_value in ("../secret.py", "./"):
        ctx_res = _call(
            app,
            "batho_context",
            scope={"kind": "file", "value": bad_value},
        )
        imp_res = _call(
            app,
            "batho_impact",
            scope={"kind": "file", "value": bad_value},
        )
        assert ctx_res.is_error
        assert imp_res.is_error
        assert ctx_res.structured_content["error_type"] == "client_error"
        assert imp_res.structured_content["error_type"] == "client_error"
        assert (
            ctx_res.structured_content["details"]["code"] == "INVALID_SCOPE"
        )
        assert (
            imp_res.structured_content["details"]["code"] == "INVALID_SCOPE"
        )


@pytest.mark.parametrize("category", ["test", "Test", "unit_test"])
def test_arch_mcp_merged_015_test_category_case_insensitive(
    tmp_path: Path, category: str
) -> None:
    files = {1: "pkg/seed.py", 2: "pkg/test_seed.py"}
    entities = [
        _ent(1, SEED, "seed", start_line=1, meta={"bsg.category": "SOURCE"}),
        _ent(
            2,
            TEST_ENTITY,
            "test_seed",
            start_line=1,
            meta={"bsg.category": category},
        ),
    ]
    rels = [_rel(2, TEST_ENTITY, SEED, "CALLS")]
    root = _write_bundle(
        tmp_path,
        root_name=f"repo-{category}",
        files=files,
        entities=entities,
        rels=rels,
    )
    app = _make_app(tmp_path, root, repo_name=f"sample-{category}")
    res = _call(
        app,
        "batho_impact",
        scope={"kind": "entity", "value": SEED},
        repo=f"sample-{category}",
    )
    assert not res.is_error, res.content
    hints = {
        hint["code"]: hint for hint in res.structured_content["risk_hints"]
    }
    assert "no_test_coverage" not in hints


def test_arch_mcp_merged_016_impact_meta_truncated_not_conflated(
    tmp_path: Path,
) -> None:
    root = _impact_bundle(tmp_path)
    app = _make_app(tmp_path, root)
    res = _call(
        app,
        "batho_impact",
        scope={"kind": "entity", "value": SEED},
        limit=100,
        max_tokens=1,
    )
    assert not res.is_error, res.content
    meta = res.structured_content["meta"]
    assert meta["truncated"] is False
    assert meta["content_truncated"] is True
    assert meta["pagination"]["truncated"] is False


def test_arch_mcp_merged_017_missing_artifact_preflight_parity(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "unbuilt"
    repo.mkdir()
    (repo / "main.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    app = create_app(
        root=str(repo),
        profile="harness",
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )
    ctx_res = asyncio.run(
        app.call_tool(
            "batho_context", {"scope": {"kind": "query", "value": "hello"}}
        )
    )
    imp_res = asyncio.run(
        app.call_tool(
            "batho_impact",
            {"scope": {"kind": "entity", "value": "hello"}},
        )
    )
    assert ctx_res.is_error and imp_res.is_error
    ctx_env = ctx_res.structured_content
    imp_env = imp_res.structured_content
    assert (ctx_env["error_type"], ctx_env["message"], ctx_env["hint"]) == (
        imp_env["error_type"],
        imp_env["message"],
        imp_env["hint"],
    )
    assert ctx_env["error_type"] == "external_error"
    assert ctx_env["message"].startswith("No Batho artifact found at ")
    assert not (repo / ".batho").exists()


def test_arch_mcp_merged_029_select_runs_dead_branch_removed() -> None:
    source = inspect.getsource(changes_module._select_runs)
    assert source.count("if not runs_raw:") == 1
    result, error, _note = changes_module._select_runs(
        reader=object(),
        runs_raw=[],
        run_id=None,
        since="missing_since",
        to_run_id=None,
    )
    assert result == []
    assert error is not None
    assert error.structured_content["details"]["parameter"] == "since"


def test_arch_mcp_merged_035_yml_plugin_in_plugin_states(
    tmp_path: Path,
) -> None:
    root = tmp_path / "fitness_repo"
    plugins = root / ".batho" / "agent" / "plugins"
    plugins.mkdir(parents=True)
    plugin_body = "plugin_id: p\nversion: 1.0.0\nrules: []\n"
    (plugins / "alpha.yaml").write_text(plugin_body, encoding="utf-8")
    (plugins / "beta.yml").write_text(plugin_body, encoding="utf-8")

    fitness = refine_plan_module._fitness_section(root, None)
    assert set(fitness["plugin_states"]) == {"alpha.yaml", "beta.yml"}
    assert fitness["plugin_states"]["beta.yml"] == "active"


def test_arch_mcp_merged_036_relative_from_root_preserves_dot_dirs(
    tmp_path: Path,
) -> None:
    root = Path("/tmp/repo")
    assert (
        refine_plan_module._relative_from_root(".batho/agent/x.py", root)
        == ".batho/agent/x.py"
    )
    assert (
        refine_plan_module._relative_from_root("./.github/y", root)
        == ".github/y"
    )
    assert (
        refine_plan_module._relative_from_root("/tmp/repo/.github/y", root)
        == ".github/y"
    )

    bundle_root = _write_bundle(
        tmp_path,
        runs=[_run_row(RUN_BASE, "2026-12-01T00:00:00Z")],
        include_runs=True,
        communities=[
            _community_row(
                1,
                "workflows",
                members=[ALPHA],
                file_paths=[".github/workflows/ci.yml"],
                heuristic_label="Workflows",
            )
        ],
    )
    app = _make_app(tmp_path, bundle_root)
    res = _call(
        app,
        "batho_refine_plan",
        section="communities",
        scope={"dir": ".github"},
    )
    assert not res.is_error, res.content
    worklist = res.structured_content["sections"]["communities"][
        "community_worklist"
    ]
    assert [row["community_id"] for row in worklist["rows"]] == [1]


def test_arch_mcp_merged_037_community_label_precedence_unified(
    tmp_path: Path,
) -> None:
    communities = [
        _community_row(
            1,
            "parent-name",
            members=[ALPHA],
            file_paths=["pkg/alpha.py"],
            heuristic_label="Heuristic Parent",
            llm_label="LLM Parent",
            level=0,
        ),
        _community_row(
            2,
            "child-name",
            members=[ALPHA],
            file_paths=["pkg/alpha.py"],
            heuristic_label="Heuristic Child",
            llm_label="LLM Child",
            parent_id=1,
            level=1,
        ),
    ]
    root = _write_bundle(
        tmp_path,
        runs=[_run_row(RUN_BASE, "2026-12-01T00:00:00Z")],
        include_runs=True,
        communities=communities,
    )
    app = _make_app(tmp_path, root)

    verify_res = _call(app, "batho_verify", community_ids=[1, 2])
    assert not verify_res.is_error, verify_res.content
    verify_labels = {
        item["community_id"]: item["label"]
        for item in verify_res.structured_content["community_results"]
    }
    assert verify_labels == {1: "LLM Parent", 2: "LLM Child"}

    plan_res = _call(app, "batho_refine_plan", section="communities")
    assert not plan_res.is_error, plan_res.content
    plan = plan_res.structured_content["sections"]["communities"][
        "community_worklist"
    ]
    by_id = {row["community_id"]: row for row in plan["rows"]}
    assert by_id[1]["label"] == verify_labels[1]
    assert by_id[2]["label"] == verify_labels[2]
    assert by_id[2]["parent"] == verify_labels[1]


def test_arch_mcp_merged_040_verify_enforces_name_and_file_with_id(
    tmp_path: Path,
) -> None:
    files = {1: "pkg/alpha.py"}
    entities = [
        _ent(1, ALPHA, "alpha", start_line=10, end_line=20),
    ]
    root = _write_bundle(tmp_path, files=files, entities=entities)
    app = _make_app(tmp_path, root)

    res = _call(
        app,
        "batho_verify",
        entities=[
            {"id": ALPHA},
            {"id": ALPHA, "name": "alpha", "file": "pkg/alpha.py"},
            {"id": ALPHA, "file": "pkg/wrong.py"},
            {"id": ALPHA, "name": "wrong_name"},
        ],
    )
    assert not res.is_error, res.content
    results = res.structured_content["entity_results"]
    assert results[0]["status"] == "verified"
    assert results[1]["status"] == "verified"
    assert results[2]["status"] == "not_found"
    assert results[2]["nearest_matches"][0]["entity_id"] == ALPHA
    assert results[2]["nearest_matches"][0]["file"] == "pkg/alpha.py"
    assert results[3]["status"] == "not_found"
    assert results[3]["nearest_matches"][0]["entity_id"] == ALPHA
