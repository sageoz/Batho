"""tests/mcp/test_batho_overview.py — MT-1 merged batho_overview contract tests."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.graph_builder import estimate_tokens
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.modules.storage.arrow_bundle.schemas import (
    AGENT_VIEWS_SCHEMA,
    BUNDLE_SCHEMA_VERSION,
    COMMUNITIES_SCHEMA,
    FILE_TRACKING_SCHEMA,
    RELS_VIEWS_SCHEMA,
    RUN_ARTIFACTS_SCHEMA,
    RUNS_SCHEMA,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc


def _register_app(
    tmp_path: Path,
    repo: Path,
    *,
    name: str = "sample",
    profile: str = "harness",
    registry_path: Path | None = None,
):
    cfg = registry_path or (tmp_path / "mcp-repos.json")
    if registry_path is None:
        RepoRegistry(config_path=cfg).add(name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


def _agent_row(
    file_id: int,
    entity_id: str,
    name: str,
    entity_type: str,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "name": name,
        "entity_type": entity_type,
        "start_line": 1,
        "end_line": 1,
        "signature": None,
        "content_hash": None,
        "is_exported": False,
        "fqn": None,
        "metadata_json": json.dumps(meta) if meta else None,
    }


def _community_row(
    community_id: int,
    name: str,
    entity_count: int,
    file_count: int,
    *,
    heuristic_label: str | None = None,
    llm_label: str | None = None,
    label_source: str | None = None,
    absorbed_into: int | None = None,
) -> dict[str, Any]:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": entity_count,
        "file_count": file_count,
        "top_entities": None,
        "description": None,
        "file_paths": None,
        "member_entity_ids": None,
        "is_singleton": False,
        "absorbed_into": absorbed_into,
        "heuristic_label": heuristic_label,
        "parent_id": None,
        "level": 0,
        "llm_label": llm_label,
        "label_source": label_source,
        "label_input_hash": None,
        "label_model": None,
    }


def _write_golden_artifact(root: Path) -> None:
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True)

    files = []
    for idx, rel in enumerate(("pkg/a.py", "pkg/b.py", "pkg/c.py"), start=1):
        files.append({
            "file_id": idx,
            "file_path": rel,
            "content_hash": f"hash-{idx}",
            "mtime_ns": None,
            "inode": None,
            "size": 10,
            "is_indexed": True,
            "last_run_uuid": "build_golden",
            "updated_at": "2026-12-19T00:00:00+00:00",
            "encoding": "utf-8",
        })

    agents = [
        _agent_row(1, "pkg/a.py::f1", "f1", "FUNCTION",
                   {"bsg.language": "Python", "bsg.category": "SOURCE", "bsg.domain": "core"}),
        _agent_row(1, "pkg/a.py::f2", "f2", "FUNCTION",
                   {"bsg.language": "Python", "bsg.category": "TEST",
                    "bsg.domain": ["core", "graph"]}),
        _agent_row(2, "pkg/b.py::C", "C", "CLASS",
                   {"bsg.language": "TypeScript", "bsg.category": "SOURCE", "bsg.domain": "graph"}),
        _agent_row(2, "pkg/b.py::m", "m", "MODULE",
                   {"bsg.language": "TypeScript", "language": "TypeScript"}),
        _agent_row(1, "unresolved:x::1", "x1", "EXTERNAL_SYMBOL",
                   {"bsg.language": "Python"}),
        _agent_row(2, "unresolved:x::2", "x2", "EXTERNAL_SYMBOL",
                   {"bsg.language": "Python", "bsg.noise": True}),
        _agent_row(3, "pkg/c.py::q", "q", "FUNCTION",
                   {"bsg.language": "Python", "bsg.category": "SOURCE",
                    "bsg.domain": "core", "bsg.quarantined": True}),
        _agent_row(3, "pkg/c.py::g", "g", "FUNCTION",
                   {"bsg.language": "Rust", "bsg.category": "TEST", "bsg.domain": "graph"}),
        _agent_row(3, "pkg/c.py::D", "D", "CLASS",
                   {"bsg.language": "Python", "bsg.category": "SOURCE",
                    "bsg.domain": ["graph", "ui"]}),
        _agent_row(3, "pkg/c.py::mod", "mod", "MODULE", {}),
    ]

    rels = [
        {"file_id": 1, "source_id": "pkg/a.py::f1", "target_id": "pkg/a.py::f2",
         "relation_type": "CALLS", "metadata_json": None, "roles": None, "confidence": None},
        {"file_id": 1, "source_id": "pkg/a.py::f2", "target_id": "pkg/b.py::C",
         "relation_type": "USES", "metadata_json": None, "roles": None, "confidence": None},
        {"file_id": 2, "source_id": "pkg/b.py::C", "target_id": "unresolved:missing.one",
         "relation_type": "CALLS", "metadata_json": None, "roles": None, "confidence": None},
        {"file_id": 2, "source_id": "pkg/b.py::C", "target_id": "unresolved:missing.two",
         "relation_type": "CALLS", "metadata_json": None, "roles": None, "confidence": None},
    ]

    runs = [{
        "run_uuid": "build_golden",
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "started_at": "2026-12-19T00:00:00+00:00",
        "completed_at": "2026-12-19T00:00:05+00:00",
        "status": "completed",
        "git_commit": None,
        "git_branch": None,
        "root_path": str(root),
        "entity_count": 10,
        "rel_count": 6,
        "file_count": 3,
        "duration_ms": 5,
        "error_message": None,
    }]

    communities = [
        _community_row(1, "Root", 8, 3, heuristic_label="Heuristic One"),
        _community_row(2, "Two", 3, 2, heuristic_label="Heuristic Two"),
        _community_row(5, "Five", 3, 2, heuristic_label="Heuristic Five",
                       llm_label="LLM Five"),
        _community_row(7, "seven", 3, 1),
        _community_row(99, "absorbed", 50, 9, heuristic_label="Absorbed",
                       absorbed_into=0),
        *[
            _community_row(cid, f"f{cid}", 1, 1)
            for cid in range(10, 18)
        ],
    ]

    artifacts_rows = [{
        "run_uuid": "build_golden",
        "context_overview_json": None,
        "telemetry_json": None,
        "structural_json": None,
        "security_audit_json": None,
        "artifact_payload_json": None,
        "delta_stats_json": None,
        "rule_stats_json": None,
        "enrich_profile_json": None,
        "enrich_score_json": None,
        "community_review_json": None,
        "plugin_report_json": None,
        "created_at": "2026-12-19T00:00:00+00:00",
    }]

    write_simple_ipc(files, FILE_TRACKING_SCHEMA, artifact / "file_tracking.v1.ipc")
    write_simple_ipc(agents, AGENT_VIEWS_SCHEMA, artifact / "agent_views.v1.ipc")
    write_simple_ipc(rels, RELS_VIEWS_SCHEMA, artifact / "rels_views.v1.ipc")
    write_simple_ipc(runs, RUNS_SCHEMA, artifact / "runs.v1.ipc")
    write_simple_ipc(communities, COMMUNITIES_SCHEMA, artifact / "communities.ipc")
    write_simple_ipc(artifacts_rows, RUN_ARTIFACTS_SCHEMA, artifact / "run_artifacts.v1.ipc")

    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": 7,
        "active_files": {
            "file_tracking": "file_tracking.v1.ipc",
            "agent_views": "agent_views.v1.ipc",
            "rels_views": "rels_views.v1.ipc",
            "runs": "runs.v1.ipc",
            "communities": "communities.ipc",
            "run_artifacts": "run_artifacts.v1.ipc",
        },
        "last_run_uuid": "build_golden",
        "updated_at": "2026-12-19T00:00:00+00:00",
    }
    (artifact / "meta.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


@pytest.fixture
def golden_repo(tmp_path: Path) -> Path:
    root = tmp_path / "golden_repo"
    root.mkdir()
    _write_golden_artifact(root)
    return root


GOLDEN_MARKDOWN = """## Batho Overview — golden

- Artifact generation: 7 (resolved via: explicit)
- Entities: 10 (non-stub: 8, unresolved stubs: 2, quarantined: 2)
- Relationships: 4
- Files: 3
- Runs: 1

### Entity Types
- FUNCTION: 4
- CLASS: 2
- EXTERNAL_SYMBOL: 2
- MODULE: 2

### Languages
- Python: 6
- TypeScript: 2
- Rust: 1

### Categories
- SOURCE: 4
- TEST: 2

### Domains
- coverage: 6 entities across 3 domains
- graph: 4
- core: 3
- ui: 1

### Top Communities
- [1] Heuristic One (heuristic) — 8 entities, 3 files
- [2] Heuristic Two (heuristic) — 3 entities, 2 files
- [5] LLM Five (llm) — 3 entities, 2 files
- [7] seven (name) — 3 entities, 1 files
- [10] f10 (name) — 1 entities, 1 files
- [11] f11 (name) — 1 entities, 1 files
- [12] f12 (name) — 1 entities, 1 files
- [13] f13 (name) — 1 entities, 1 files
- [14] f14 (name) — 1 entities, 1 files
- [15] f15 (name) — 1 entities, 1 files

### Quality Warnings
- [warning] count_drift (count: 2): Latest completed run counts differ from active views: entities +0, relationships -2, files +0.
- [warning] dangling_edges (count: 2): 2 relationships target unresolved stubs.
- [warning] metadata_gap_category (count: 4): bsg.category coverage is 62.5% (<100%); 4 entities lack a category tag.
- [warning] metadata_gap_domain (count: 4): bsg.domain coverage is 62.5% (<100%); 4 entities lack a domain tag.
- [warning] missing_enrich_artifacts: No enrich profile artifact was found in run_artifacts; run batho build or plugins apply."""


def _golden_structured() -> dict[str, Any]:
    return {
        "artifact_generation": 7,
        "counts": {
            "entities": 10,
            "relationships": 4,
            "files": 3,
            "runs": 1,
            "unresolved_stub_entities": 2,
            "quarantined_entities": 2,
            "non_stub_entities": 8,
        },
        "entity_types": [
            {"type": "FUNCTION", "count": 4},
            {"type": "CLASS", "count": 2},
            {"type": "EXTERNAL_SYMBOL", "count": 2},
            {"type": "MODULE", "count": 2},
        ],
        "languages": [
            {"language": "Python", "count": 6},
            {"language": "TypeScript", "count": 2},
            {"language": "Rust", "count": 1},
        ],
        "categories": [
            {"category": "SOURCE", "count": 4},
            {"category": "TEST", "count": 2},
        ],
        "domains": {
            "total_domains": 3,
            "covered_entities": 6,
            "top": [
                {"domain": "graph", "count": 4},
                {"domain": "core", "count": 3},
                {"domain": "ui", "count": 1},
            ],
        },
        "top_communities": [
            {"community_id": 1, "label": "Heuristic One", "label_source": "heuristic",
             "entity_count": 8, "file_count": 3},
            {"community_id": 2, "label": "Heuristic Two", "label_source": "heuristic",
             "entity_count": 3, "file_count": 2},
            {"community_id": 5, "label": "LLM Five", "label_source": "llm",
             "entity_count": 3, "file_count": 2},
            {"community_id": 7, "label": "seven", "label_source": "name",
             "entity_count": 3, "file_count": 1},
            *[
                {"community_id": cid, "label": f"f{cid}", "label_source": "name",
                 "entity_count": 1, "file_count": 1}
                for cid in range(10, 16)
            ],
        ],
        "quality_warnings": [
            {
                "code": "count_drift",
                "severity": "warning",
                "message": "Latest completed run counts differ from active views: "
                           "entities +0, relationships -2, files +0.",
                "count": 2,
            },
            {
                "code": "dangling_edges",
                "severity": "warning",
                "message": "2 relationships target unresolved stubs.",
                "count": 2,
            },
            {
                "code": "metadata_gap_category",
                "severity": "warning",
                "message": "bsg.category coverage is 62.5% (<100%); "
                           "4 entities lack a category tag.",
                "count": 4,
            },
            {
                "code": "metadata_gap_domain",
                "severity": "warning",
                "message": "bsg.domain coverage is 62.5% (<100%); "
                           "4 entities lack a domain tag.",
                "count": 4,
            },
            {
                "code": "missing_enrich_artifacts",
                "severity": "warning",
                "message": "No enrich profile artifact was found in run_artifacts; "
                           "run batho build or plugins apply.",
            },
        ],
        "meta": {
            "repo": "golden",
            "resolved_via": "explicit",
            "artifact_generation": 7,
            "tokens_used": estimate_tokens(GOLDEN_MARKDOWN),
            "token_budget": 25000,
            "truncated": False,
        },
    }


@pytest.mark.asyncio
async def test_golden_contract_and_exact_markdown(tmp_path: Path, golden_repo: Path):
    app = _register_app(tmp_path, golden_repo, name="golden")
    res = await app.call_tool("batho_overview", {"repo": "golden"})
    assert not res.is_error, res.content
    assert res.structured_content == _golden_structured()
    assert res.content[0].text == GOLDEN_MARKDOWN


@pytest.mark.asyncio
async def test_descriptor_contract_and_schema_validation(tmp_path: Path, golden_repo: Path):
    app = _register_app(tmp_path, golden_repo, name="golden")
    tools = {tool.name: tool for tool in await app.list_tools()}
    tool = tools["batho_overview"]
    assert tool.title == "Batho Overview"
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "retrieval"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    validator = Draft202012Validator(tool.output_schema)

    ok = await app.call_tool("batho_overview", {"repo": "golden"})
    assert not ok.is_error
    validator.validate(ok.structured_content)

    bad_format = await app.call_tool(
        "batho_overview", {"repo": "golden", "response_format": "bogus"}
    )
    assert bad_format.is_error
    assert bad_format.structured_content["error"] is True
    assert bad_format.structured_content["error_type"] == "client_error"
    validator.validate(bad_format.structured_content)

    bad_budget = await app.call_tool("batho_overview", {"repo": "golden", "max_tokens": 0})
    assert bad_budget.is_error
    assert bad_budget.structured_content["error_type"] == "client_error"
    validator.validate(bad_budget.structured_content)

    error_envelope = {
        "error": True,
        "error_type": "external_error",
        "message": "artifact unavailable",
        "retryable": False,
    }
    validator.validate(error_envelope)


@pytest.mark.asyncio
async def test_deterministic_ordering_and_repeatability(tmp_path: Path, golden_repo: Path):
    app = _register_app(tmp_path, golden_repo, name="golden")
    first = await app.call_tool("batho_overview", {"repo": "golden"})
    second = await app.call_tool("batho_overview", {"repo": "golden"})
    assert first.structured_content == second.structured_content
    assert first.content[0].text == second.content[0].text
    payload = first.structured_content
    assert [item["count"] for item in payload["entity_types"]] == sorted(
        [item["count"] for item in payload["entity_types"]], reverse=True
    )
    assert [item["count"] for item in payload["languages"]] == sorted(
        [item["count"] for item in payload["languages"]], reverse=True
    )
    assert [item["community_id"] for item in payload["top_communities"][:4]] == [1, 2, 5, 7]
    warning_codes = [item["code"] for item in payload["quality_warnings"]]
    assert warning_codes == sorted(warning_codes)

    detailed = await app.call_tool(
        "batho_overview", {"repo": "golden", "response_format": "detailed"}
    )
    assert not detailed.is_error
    assert detailed.structured_content == payload
    concise = await app.call_tool(
        "batho_overview", {"repo": "golden", "response_format": "concise"}
    )
    assert not concise.is_error
    assert concise.structured_content == payload

    tiny = await app.call_tool("batho_overview", {"repo": "golden", "max_tokens": 5})
    assert not tiny.is_error
    assert tiny.structured_content["meta"]["truncated"] is True
    assert "Truncated to fit 5 token budget." in tiny.content[0].text


@pytest.mark.asyncio
async def test_counts_match_tables_and_profile_computations(
    tmp_path: Path, built_artifact: Path
):
    app = _register_app(tmp_path, built_artifact, name="sample", profile="all")
    res = await app.call_tool("batho_overview", {"repo": "sample"})
    assert not res.is_error, res.content
    payload = res.structured_content

    reader = BathoBundleReader(built_artifact / ".batho" / "artifact")
    agent_rows = reader._get_table("agent_views").to_pylist()
    rels_rows = reader._get_table("rels_views").to_pylist()
    files_rows = reader._get_table("file_tracking").to_pylist()
    runs_rows = reader._get_table("runs").to_pylist()
    counts = payload["counts"]
    assert counts["entities"] == len(agent_rows)
    assert counts["relationships"] == len(rels_rows)
    assert counts["files"] == len(files_rows)
    assert counts["runs"] == len(runs_rows)
    unresolved = sum(1 for row in agent_rows if str(row["entity_id"]).startswith("unresolved:"))
    quarantined = sum(
        1
        for row in agent_rows
        if (meta := json.loads(row["metadata_json"] or "{}"))
        and (bool(meta.get("bsg.noise")) or bool(meta.get("bsg.quarantined")))
    )
    assert counts["unresolved_stub_entities"] == unresolved
    assert counts["quarantined_entities"] == quarantined
    assert counts["non_stub_entities"] == len(agent_rows) - unresolved
    assert payload["artifact_generation"] == workspace_generation(built_artifact)
    assert payload["meta"]["artifact_generation"] == payload["artifact_generation"]
    assert payload["meta"]["repo"] == "sample"
    assert payload["meta"]["resolved_via"] == "explicit"

    type_counts: dict[str, int] = {}
    language_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    domain_counts: dict[str, int] = {}
    for row in agent_rows:
        type_counts[row["entity_type"]] = type_counts.get(row["entity_type"], 0) + 1
        meta = json.loads(row["metadata_json"] or "{}")
        language = meta.get("bsg.language")
        if language:
            language_counts[str(language)] = language_counts.get(str(language), 0) + 1
        category = meta.get("bsg.category")
        if category:
            category_counts[str(category)] = category_counts.get(str(category), 0) + 1
        domain = meta.get("bsg.domain")
        if isinstance(domain, list):
            for item in domain:
                domain_counts[str(item)] = domain_counts.get(str(item), 0) + 1
        elif domain:
            domain_counts[str(domain)] = domain_counts.get(str(domain), 0) + 1
    assert payload["entity_types"] == [
        {"type": value, "count": count}
        for value, count in sorted(type_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    assert payload["languages"] == [
        {"language": value, "count": count}
        for value, count in sorted(
            language_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ]
    assert payload["categories"] == [
        {"category": value, "count": count}
        for value, count in sorted(
            category_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ]
    assert payload["domains"]["top"] == [
        {"domain": value, "count": count}
        for value, count in sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    profile_types = await app.call_tool(
        "profile_entities",
        {
            "repo": "sample",
            "group_by": "type",
            "include_quarantined": True,
            "top_n": 100,
        },
    )
    assert not profile_types.is_error
    profile_map = {
        group["value"]: group["count"]
        for group in profile_types.structured_content["groups"]
    }
    assert profile_map == type_counts

    profile_categories = await app.call_tool(
        "profile_entities",
        {
            "repo": "sample",
            "group_by": "metadata:bsg.category",
            "include_quarantined": True,
            "top_n": 100,
        },
    )
    assert not profile_categories.is_error
    category_map = {
        group["value"]: group["count"]
        for group in profile_categories.structured_content["groups"]
        if group["value"] != "(missing)"
    }
    assert category_map == category_counts


def workspace_generation(repo: Path) -> int:
    manifest = json.loads(
        (repo / ".batho" / "artifact" / "meta.json").read_text(encoding="utf-8")
    )
    return int(manifest["generation"])


@pytest.mark.asyncio
async def test_missing_tables_degrade_to_null_and_empty_markers(
    tmp_path: Path, built_artifact: Path
):
    legacy = tmp_path / "legacy_repo"
    shutil.copytree(built_artifact, legacy)
    artifact = legacy / ".batho" / "artifact"
    manifest_path = artifact / "meta.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    active = manifest.get("active_files") or {}
    for table_name in (
        "agent_views",
        "rels_views",
        "file_tracking",
        "runs",
        "communities",
        "run_artifacts",
    ):
        filename = active.pop(table_name, None)
        if filename:
            path = artifact / filename
            if path.exists():
                path.unlink()
    manifest["active_files"] = active
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    app = _register_app(tmp_path, legacy, name="legacy")
    res = await app.call_tool("batho_overview", {"repo": "legacy"})
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["counts"] == {
        "entities": None,
        "relationships": None,
        "files": None,
        "runs": None,
        "unresolved_stub_entities": None,
        "quarantined_entities": None,
        "non_stub_entities": None,
    }
    assert payload["entity_types"] == []
    assert payload["languages"] == []
    assert payload["categories"] == []
    assert payload["domains"] == {
        "total_domains": None,
        "covered_entities": None,
        "top": [],
    }
    assert payload["top_communities"] == []
    assert [w["code"] for w in payload["quality_warnings"]] == [
        "missing_enrich_artifacts"
    ]
    assert payload["meta"]["artifact_generation"] == int(manifest["generation"])


def _snapshot_tree(root: Path) -> dict[str, tuple[int, int, str]]:
    snapshot: dict[str, tuple[int, int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            rel = path.relative_to(root).as_posix()
            snapshot[rel] = (stat.st_size, stat.st_mtime_ns, digest)
    return snapshot


@pytest.mark.asyncio
async def test_read_only_no_write_snapshot(tmp_path: Path, built_artifact: Path):
    app = _register_app(tmp_path, built_artifact, name="sample")
    await app.list_tools()
    before = _snapshot_tree(built_artifact)
    ok = await app.call_tool("batho_overview", {"repo": "sample"})
    assert not ok.is_error
    err = await app.call_tool("batho_overview", {"repo": "sample", "max_tokens": -1})
    assert err.is_error
    await app.call_tool("batho_overview", {"repo": "sample", "response_format": "detailed"})
    after = _snapshot_tree(built_artifact)
    assert after == before


@pytest.mark.asyncio
async def test_root_fallback_meta(tmp_path: Path, golden_repo: Path):
    app = create_app(
        root=str(golden_repo),
        registry_path=tmp_path / "empty-repos.json",
        profile="harness",
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )
    res = await app.call_tool("batho_overview", {})
    assert not res.is_error, res.content
    meta = res.structured_content["meta"]
    assert meta["resolved_via"] == "root_fallback"
    assert meta["repo"] == str(golden_repo.resolve())
    assert meta["artifact_generation"] == 7


def test_profile_registration_harness_all_yes_default_no(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import asyncio

    import batho.core.config as config_mod

    monkeypatch.setattr(config_mod, "get_config_with_root", lambda *a, **k: {})

    def _names(profile: str) -> set[str]:
        app = create_app(
            root=str(tmp_path),
            profile=profile,
            disabled_tools=set(),
            limits={},
            sessions_config={"enabled": False},
        )
        return {tool.name for tool in asyncio.run(app.list_tools())}

    for profile in ("harness", "harness-apply", "all"):
        assert "batho_overview" in _names(profile)
    assert "batho_overview" not in _names("default")
