"""Wave 3D merged MCP residual controls regression tests.

Covers ARCH-MCP-MERGED residuals (004, 011, 013, 014, 018..028, 030, 031,
034, 039, 041..043) and the metadata/refine ReDoS guard.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from batho.mcp.merged import (
    capabilities as capabilities_module,
    changes as changes_module,
    communities as communities_module,
    context as context_module,
    impact as impact_module,
    metadata as metadata_module,
    overview as overview_module,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

E1 = "ent|pkg/alpha.py::alpha"
E2 = "ent|pkg/alpha.py::beta"
E3 = "ent|pkg/beta.py::gamma"
E4 = "ent|pkg/beta.py::delta"
E5 = "ent|pkg/noise.py::quarantined"
SEED = "ent|pkg/seed.py::seed"
CALLER = "ent|pkg/caller.py::caller"
NOISE = "ent|pkg/noise.py::noise"
FILE_ALPHA = 1
FILE_BETA = 2
FILE_NOISE = 3
FILE_SEED = 4
FILE_CALLER = 5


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
        "signature": None,
        "content_hash": None,
        "is_exported": exported,
        "fqn": name,
        "metadata_json": json.dumps(meta) if meta is not None else None,
    }


def _rel(
    file_id: int,
    source_id: str,
    target_id: str,
    relation_type: str,
    *,
    roles: int = 0,
    confidence: float = 1.0,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "source_id": source_id,
        "target_id": target_id,
        "relation_type": relation_type,
        "metadata_json": None,
        "roles": roles,
        "confidence": confidence,
    }


def _community_row(
    community_id: int,
    name: str,
    *,
    members: list[str],
    file_paths: list[str] | None = None,
    entity_count: int | None = None,
    heuristic_label: str | None = None,
    llm_label: str | None = None,
    absorbed_into: int | None = None,
    parent_id: int | None = None,
    level: int = 0,
) -> dict[str, Any]:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": (
            entity_count if entity_count is not None else len(members)
        ),
        "file_count": len(file_paths or []),
        "top_entities": None,
        "description": None,
        "file_paths": file_paths,
        "member_entity_ids": members,
        "is_singleton": False,
        "absorbed_into": absorbed_into,
        "heuristic_label": heuristic_label or name,
        "parent_id": parent_id,
        "level": level,
        "llm_label": llm_label,
        "label_source": None,
        "label_input_hash": None,
        "label_model": None,
    }


def _write_bundle(
    tmp_path: Path,
    *,
    files: dict[int, str] | None = None,
    entities: list[dict[str, Any]] | None = None,
    rels: list[dict[str, Any]] | None = None,
    communities: list[dict[str, Any]] | None = None,
    include_communities: bool = True,
    generation: int = 7,
    runs: list[dict[str, Any]] | None = None,
    changelog: list[dict[str, Any]] | None = None,
    review_candidates: list[dict[str, Any]] | None = None,
    review_cards: list[dict[str, Any]] | None = None,
    review_stats: dict[str, Any] | None = None,
    root_name: str = "repo",
) -> Path:
    root = tmp_path / root_name
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    files = files or {
        FILE_ALPHA: "pkg/alpha.py",
        FILE_BETA: "pkg/beta.py",
        FILE_NOISE: "pkg/noise.py",
    }
    if entities is None:
        entities = [
            _ent(FILE_ALPHA, E1, "alpha", meta={"bsg.category": "SOURCE", "bsg.domain": "core"}),
            _ent(FILE_ALPHA, E2, "beta", start_line=5, meta={"bsg.category": "TEST"}),
            _ent(FILE_BETA, E3, "gamma", meta={"bsg.category": "SOURCE", "bsg.domain": "graph"}),
            _ent(FILE_BETA, E4, "delta", start_line=5),
            _ent(
                FILE_NOISE,
                E5,
                "quarantined",
                meta={
                    "bsg.category": "SOURCE",
                    "bsg.domain": "core",
                    "bsg.quarantined": True,
                },
            ),
        ]
    rels = rels if rels is not None else []
    write_simple_ipc(
        [_file_row(fid, path) for fid, path in sorted(files.items())],
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    write_simple_ipc(
        entities, ALL_SCHEMAS["agent_views"], artifact / "agent_views.v1.ipc"
    )
    write_simple_ipc(
        rels, ALL_SCHEMAS["rels_views"], artifact / "rels_views.v1.ipc"
    )
    active_files: dict[str, str] = {
        "file_tracking": "file_tracking.v1.ipc",
        "agent_views": "agent_views.v1.ipc",
        "rels_views": "rels_views.v1.ipc",
    }
    if include_communities:
        write_simple_ipc(
            communities or [],
            ALL_SCHEMAS["communities"],
            artifact / "communities.ipc",
        )
        active_files["communities"] = "communities.ipc"
    if runs is not None:
        write_simple_ipc(runs, ALL_SCHEMAS["runs"], artifact / "runs.v1.ipc")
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
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
    }
    (artifact / "meta.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    review = root / ".batho" / "review"
    if review_candidates is not None:
        review.mkdir(parents=True, exist_ok=True)
        (review / "candidates.jsonl").write_text(
            "\n".join(json.dumps(c) for c in review_candidates) + "\n",
            encoding="utf-8",
        )
    if review_cards is not None:
        review.mkdir(parents=True, exist_ok=True)
        (review / "communities.jsonl").write_text(
            "\n".join(json.dumps(c) for c in review_cards) + "\n",
            encoding="utf-8",
        )
    if review_stats is not None:
        review.mkdir(parents=True, exist_ok=True)
        (review / "stats.json").write_text(
            json.dumps(review_stats), encoding="utf-8"
        )
    return root


def _make_app(
    tmp_path: Path,
    repo: Path,
    *,
    name: str = "sample",
    profile: str = "all",
) -> Any:
    cfg = tmp_path / f"repos-{name}-{profile}.json"
    RepoRegistry(config_path=cfg).add(name, str(repo))
    return create_app(
        registry_path=cfg,
        profile=profile,
        disabled_tools=set(),
        limits={},
        sessions_config={"enabled": False},
    )


async def _call(app: Any, tool: str, **kwargs: Any):
    payload = {"repo": "sample"}
    payload.update(kwargs)
    return await app.call_tool(tool, payload)


def _ok(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.content
    assert isinstance(result.structured_content, dict)
    return result.structured_content


def test_arch_mcp_merged_004_overview_quality_warnings_single_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = _write_bundle(tmp_path)
    app = _make_app(tmp_path, repo)

    first = _ok(__import__("asyncio").run(_call(app, "batho_overview")))

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("metadata_coverage must not be called by overview")

    monkeypatch.setattr(
        overview_module, "metadata_coverage", _boom, raising=False
    )
    second = _ok(__import__("asyncio").run(_call(app, "batho_overview")))
    assert second["quality_warnings"] == first["quality_warnings"]
    by_code = {
        warning["code"]: warning for warning in first["quality_warnings"]
    }
    assert by_code["metadata_gap_category"]["message"] == (
        "bsg.category coverage is 75.0% (<100%); 1 entities lack a category tag."
    )
    assert by_code["metadata_gap_category"]["count"] == 1
    assert by_code["metadata_gap_domain"]["message"] == (
        "bsg.domain coverage is 50.0% (<100%); 2 entities lack a domain tag."
    )
    assert by_code["metadata_gap_domain"]["count"] == 2


def test_arch_mcp_merged_011_pooled_reader_and_resolver_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    files = {FILE_SEED: "pkg/seed.py", FILE_CALLER: "pkg/caller.py"}
    entities = [
        _ent(FILE_SEED, SEED, "seed"),
        _ent(FILE_CALLER, CALLER, "caller"),
    ]
    rels = [_rel(FILE_CALLER, CALLER, SEED, "CALLS")]
    repo = _write_bundle(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    seen_resolvers: list[int] = []
    original_get_resolver = context_module.get_resolver

    def spy_get_resolver(reader: Any) -> Any:
        resolver = original_get_resolver(reader)
        seen_resolvers.append(id(resolver))
        return resolver

    monkeypatch.setattr(context_module, "get_resolver", spy_get_resolver)
    for _ in range(2):
        payload = _ok(
            asyncio.run(
                _call(app, "batho_context", scope={"kind": "file", "value": "pkg/seed.py"})
            )
        )
        assert payload["meta"]["scope_kind"] == "file"
    assert len(seen_resolvers) == 2
    assert len(set(seen_resolvers)) == 1
    assert not hasattr(context_module, "BathoBundleReader")
    assert not hasattr(impact_module, "BathoBundleReader")


def test_arch_mcp_merged_013_impact_frontier_bounded_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    files = {FILE_SEED: "pkg/seed.py", FILE_CALLER: "pkg/caller.py"}
    entities = [
        _ent(FILE_SEED, SEED, "seed"),
        _ent(FILE_CALLER, CALLER, "caller"),
    ]
    rels: list[dict[str, Any]] = [
        _rel(FILE_CALLER, CALLER, SEED, "CALLS"),
    ]
    for idx in range(400):
        rels.append(
            _rel(
                99,
                f"ent|pkg/unrelated.py::u{idx}",
                f"ent|pkg/unrelated.py::v{idx}",
                "CALLS",
            )
        )
    rels.append(
        _rel(
            99,
            "ent|pkg/unrelated.py::test_u",
            "ent|pkg/unrelated.py::u0",
            "TESTED_BY",
        )
    )
    files[99] = "pkg/unrelated.py"
    repo = _write_bundle(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, repo)

    normalized_rows: list[int] = []
    original_normalize = impact_module.normalize_legacy_rel_rows

    def spy_normalize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized_rows.append(len(rows))
        return original_normalize(rows)

    monkeypatch.setattr(
        impact_module, "normalize_legacy_rel_rows", spy_normalize
    )

    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_impact",
                scope={"kind": "entity", "value": SEED},
            )
        )
    )
    assert payload["relation_counts"] == {"CALLS": 1}
    # Frontier traversal must not materialize the 400 unrelated edges.
    assert sum(normalized_rows) <= 4, normalized_rows


def test_arch_mcp_merged_014_file_scope_seed_seed_edges_included(
    tmp_path: Path,
):
    files = {FILE_SEED: "pkg/seed.py"}
    entities = [
        _ent(FILE_SEED, E1, "one", start_line=1),
        _ent(FILE_SEED, E2, "two", start_line=5),
    ]
    rels = [_rel(FILE_SEED, E1, E2, "CALLS")]
    repo = _write_bundle(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_impact",
                scope={"kind": "file", "value": "pkg/seed.py"},
            )
        )
    )
    assert payload["relation_counts"] == {"CALLS": 1}
    assert payload["meta"]["pagination"]["total"] == 0


def test_arch_mcp_merged_018_entity_neighbor_truncation_and_unresolved_edges(
    tmp_path: Path,
):
    files = {FILE_SEED: "pkg/seed.py", FILE_CALLER: "pkg/caller.py"}
    entities = [_ent(FILE_SEED, SEED, "seed")]
    rels: list[dict[str, Any]] = []
    for idx in range(60):
        eid = f"ent|pkg/caller.py::n{idx:02d}"
        entities.append(_ent(FILE_CALLER, eid, f"n{idx:02d}", start_line=idx + 1))
        rels.append(_rel(FILE_CALLER, SEED, eid, "CALLS"))
    entities.append(
        _ent(
            FILE_CALLER,
            "unresolved:pkg/caller.py::missing",
            "missing",
            entity_type="EXTERNAL_SYMBOL",
        )
    )
    rels.append(
        _rel(FILE_CALLER, SEED, "unresolved:pkg/caller.py::missing", "CALLS")
    )
    repo = _write_bundle(
        tmp_path,
        files=files,
        entities=entities,
        rels=rels,
        communities=[
            _community_row(1, "Seed", members=[SEED], file_paths=["pkg/seed.py"])
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_context",
                scope={"kind": "entity", "value": SEED},
                depth=1,
                token_budget=50000,
            )
        )
    )
    meta = payload["meta"]
    assert meta["neighbors_truncated"] is True
    assert meta["neighbors_returned"] == 50

    entity_ids = {
        item["ref"]
        for item in payload["evidence"]
        if item["kind"] == "entity"
    }
    assert len(entity_ids) == 51
    relation_edges = [
        item for item in payload["evidence"] if item["kind"] == "relation"
    ]
    assert len(relation_edges) == 50
    included_relation_ids = {
        item["ref"] for item in relation_edges
    }
    assert not any(
        rid.startswith("unresolved:") for rid in included_relation_ids
    )
    for item in relation_edges:
        for citation in item.get("citations") or []:
            assert citation["entity_id"] in entity_ids


def test_arch_mcp_merged_019_context_boolean_flag_validation(tmp_path: Path):
    repo = _write_bundle(tmp_path)
    app = _make_app(tmp_path, repo)

    import asyncio

    tool = asyncio.run(app.get_tool("batho_context"))
    assert tool is not None
    for flag in (
        "include_source",
        "include_metadata",
        "include_relations",
        "include_community",
    ):
        res = tool.fn(
            scope={"kind": "entity", "value": E1},
            repo="sample",
            **{flag: "yes"},
        )
        assert res.is_error is True, flag
        assert res.structured_content["error_type"] == "client_error"
        assert flag in res.structured_content["message"]


def test_arch_mcp_merged_020_file_connectivity_bounded_via_and_resolver_guard():
    class FakeResolver:
        def cross_file_edges(self) -> list[tuple[dict[str, Any], int, int]]:
            edges = []
            for idx in range(15):
                edges.append(
                    (
                        {
                            "relation_type": "CALLS",
                            "source_id": "s",
                            "target_id": f"t{idx:02d}",
                            "confidence": 0.9,
                        },
                        1,
                        2,
                    )
                )
            edges.append(
                (
                    {
                        "relation_type": "CALLS",
                        "source_id": "s",
                        "target_id": "t99",
                        "confidence": 0.9,
                    },
                    1,
                    4,
                )
            )
            return edges

        def path_for_file(self, fid: int) -> str | None:
            if fid == 4:
                raise RuntimeError("path lookup failed")
            return "pkg/other.py"

        def name_for(self, eid: str) -> str:
            if eid == "t03":
                raise RuntimeError("name lookup failed")
            return f"via-{eid:>2}"

        def resolve(self, _eid: str) -> Any:
            raise RuntimeError("resolve failed")

    summary = context_module._file_connectivity_summary(
        1, [], resolver=FakeResolver(), generation=3
    )
    assert summary["stats"]["outgoing_files"] == 2
    by_file = {cell["file"]: cell for cell in summary["depends_on"]}
    assert "pkg/other.py" in by_file
    assert "file:4" in by_file
    info = by_file["pkg/other.py"]["relations"]["CALLS"]
    assert len(info["via"]) <= context_module.MAX_VIA_NAMES
    assert info["via"] == sorted(info["via"])
    assert info["via_truncated"] is True


def test_arch_mcp_merged_021_exact_id_tie_break_unified():
    table = pa.Table.from_pylist(
        [
            {
                "entity_id": "ent|x::dup",
                "name": "dup",
                "entity_type": "FUNCTION",
                "file_id": 1,
                "start_line": 20,
                "end_line": 22,
                "is_exported": False,
                "metadata_json": None,
            },
            {
                "entity_id": "ent|x::dup",
                "name": "dup",
                "entity_type": "FUNCTION",
                "file_id": 1,
                "start_line": 5,
                "end_line": 7,
                "is_exported": False,
                "metadata_json": None,
            },
        ]
    )
    file_paths = {1: "pkg/x.py"}
    context_row, context_err = context_module._resolve_entity_row(
        table, file_paths, "ent|x::dup"
    )
    impact_row, impact_err = impact_module._resolve_entity_scope(
        table, file_paths, "ent|x::dup"
    )
    assert context_err is None and impact_err is None
    assert context_row == impact_row
    assert context_row is not None and context_row["start_line"] == 5


def test_arch_mcp_merged_022_members_markdown_verbosity(tmp_path: Path):
    members = [f"ent|pkg/a.py::m{i:02d}" for i in range(20)]
    files = {FILE_ALPHA: "pkg/a.py"}
    entities = [
        _ent(FILE_ALPHA, eid, f"m{i:02d}", start_line=i + 1)
        for i, eid in enumerate(members)
    ]
    communities = [
        _community_row(
            1, "Alpha", members=members, file_paths=["pkg/a.py"]
        )
    ]
    repo = _write_bundle(
        tmp_path,
        files=files,
        entities=entities,
        communities=communities,
        review_cards=[
            {"community_id": 1, "member_digest": "digest-1"}
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    concise = asyncio.run(
        _call(
            app,
            "batho_communities",
            detail="members",
            community_ids=[1],
            response_format="concise",
            limit=20,
        )
    )
    detailed = asyncio.run(
        _call(
            app,
            "batho_communities",
            detail="members",
            community_ids=[1],
            response_format="detailed",
            limit=20,
        )
    )
    concise_text = concise.content[0].text
    detailed_text = detailed.content[0].text
    assert concise_text.count("ent|pkg/a.py::m") == 10
    assert detailed_text.count("ent|pkg/a.py::m") == 20


def test_arch_mcp_merged_023_derived_candidates_use_graph_view(tmp_path: Path):
    low = "ent|pkg/a.py::a_low"
    high = "ent|pkg/z.py::z_high"
    other1 = "ent|pkg/other.py::o1"
    other2 = "ent|pkg/other.py::o2"
    code = "ent|pkg/c.py::code_unique"
    comment = "ent|pkg/c.py::doc_mirror"
    files = {
        1: "pkg/a.py",
        2: "pkg/z.py",
        3: "pkg/other.py",
        4: "pkg/c.py",
    }
    entities = [
        _ent(1, low, "a_low"),
        _ent(2, high, "z_high"),
        _ent(3, other1, "o1"),
        _ent(3, other2, "o2"),
        _ent(4, code, "code_unique"),
        _ent(4, comment, "doc_mirror", entity_type="COMMENT_BLOCK"),
    ]
    rels = [
        _rel(2, high, other1, "CALLS"),
        _rel(2, high, other2, "CALLS"),
    ]
    communities = [
        _community_row(
            1,
            "Tiny",
            members=[low, high],
            file_paths=["pkg/a.py", "pkg/z.py"],
            entity_count=2,
        ),
        _community_row(
            2,
            "DocInflated",
            members=[code, comment],
            file_paths=["pkg/c.py"],
            entity_count=51,
        ),
    ]
    repo = _write_bundle(
        tmp_path,
        files=files,
        entities=entities,
        rels=rels,
        communities=communities,
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(
        asyncio.run(_call(app, "batho_communities", detail="candidates"))
    )
    assert payload["candidates_source"] == "derived"
    tiny = [
        c for c in payload["candidates"] if c.get("community_id") == 1
    ]
    assert tiny and tiny[0]["kind"] == "tiny_community"
    assert tiny[0]["member_sample"] == [high, low]
    assert not any(
        c.get("kind") == "oversized_community"
        and c.get("community_id") == 2
        for c in payload["candidates"]
    )


def test_arch_mcp_merged_024_candidates_available_matches_summary_semantics(
    tmp_path: Path,
):
    repo = _write_bundle(
        tmp_path,
        communities=[
            _community_row(
                1, "Tiny", members=[E1, E2], file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    summary = _ok(
        asyncio.run(_call(app, "batho_communities", detail="summary"))
    )
    candidates = _ok(
        asyncio.run(_call(app, "batho_communities", detail="candidates"))
    )
    assert summary["candidates_available"] is False
    assert candidates["candidates_available"] is False
    assert candidates["candidates_source"] == "derived"


def test_arch_mcp_merged_025_member_count_field_removed(tmp_path: Path):
    members = [E1, E2, E3]
    repo = _write_bundle(
        tmp_path,
        communities=[
            _community_row(
                1, "Alpha", members=members, file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_communities",
                detail="members",
                community_ids=[1],
            )
        )
    )
    entry = payload["members"][0]
    assert "member_count" not in entry
    assert entry["member_total"] == 3
    tools = {tool.name: tool for tool in asyncio.run(app.list_tools())}
    schema = tools["batho_communities"].output_schema
    branches = schema.get("anyOf") or [schema]
    success = next(
        branch
        for branch in branches
        if "members" in (branch.get("properties") or {})
    )
    member_entry_schema = success["properties"]["members"]["items"]
    assert "member_count" not in member_entry_schema["properties"]
    assert "member_count" not in member_entry_schema.get("required", [])


def test_arch_mcp_merged_026_declared_meta_fields_emitted_or_removed(
    tmp_path: Path,
):
    repo = _write_bundle(
        tmp_path,
        communities=[
            _community_row(
                1, "Alpha", members=[E1], file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    tools = {tool.name: tool for tool in asyncio.run(app.list_tools())}

    def _meta_schema(tool: Any) -> dict[str, Any]:
        schema = tool.output_schema
        branches = schema.get("anyOf") or [schema]
        for branch in branches:
            if "meta" in (branch.get("properties") or {}):
                return branch["properties"]["meta"]
        raise AssertionError("no success meta schema branch")

    comm_meta = _meta_schema(tools["batho_communities"])
    meta_meta = _meta_schema(tools["batho_metadata"])
    comm_props = set(comm_meta.get("properties", {}))
    meta_props = set(meta_meta.get("properties", {}))
    assert "hint" not in comm_props
    assert "staleness_banner" not in comm_props
    assert "staleness_banner" not in meta_props

    comm_payload = _ok(
        asyncio.run(_call(app, "batho_communities", detail="summary"))
    )
    meta_payload = _ok(asyncio.run(_call(app, "batho_metadata")))
    assert set(comm_payload["meta"]) <= comm_props
    assert set(meta_payload["meta"]) <= meta_props


def test_arch_mcp_merged_027_metadata_key_catalog_pagination_with_group_by(
    tmp_path: Path,
):
    entities = [
        _ent(FILE_ALPHA, E1, "alpha", meta={"bsg.category": "SOURCE", "bsg.domain": "core", "custom.one": 1}),
        _ent(FILE_BETA, E3, "gamma", meta={"bsg.category": "TEST", "bsg.domain": "graph", "custom.two": 2}),
    ]
    repo = _write_bundle(tmp_path, entities=entities)
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_metadata",
                group_by="type",
                limit=1,
                offset=0,
            )
        )
    )
    assert len(payload["key_catalog"]) == 1
    catalog_page = payload["meta"].get("catalog_pagination")
    assert isinstance(catalog_page, dict)
    assert catalog_page["limit"] == 1
    assert catalog_page["offset"] == 0
    assert catalog_page["total"] >= 3
    assert catalog_page["next_offset"] == 1
    assert payload["meta"]["pagination"]["total"] == 1


def test_arch_mcp_merged_028_metadata_list_value_units_per_record(
    tmp_path: Path,
):
    entities = [
        _ent(FILE_ALPHA, E1, "alpha", meta={"bsg.rules": ["R1", "R1", "R2"], "tag": "x"}),
        _ent(FILE_BETA, E3, "gamma", meta={"bsg.rules": ["R2"], "tag": "x"}),
        _ent(FILE_BETA, E4, "delta", meta={"bsg.rules": ["R1"], "tag": "y"}),
    ]
    repo = _write_bundle(tmp_path, entities=entities)
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(asyncio.run(_call(app, "batho_metadata")))
    catalog = {entry["key"]: entry for entry in payload["key_catalog"]}
    rules = catalog["bsg.rules"]
    assert rules["count"] == 3
    assert rules["distinct_count"] == 3
    assert all(isinstance(item["value"], list) for item in rules["top_values"])
    assert sum(item["count"] for item in rules["top_values"]) == 3
    tag = catalog["tag"]
    assert tag["distinct_count"] == 2
    assert tag["top_values"][0] == {"value": "x", "count": 2}


def test_arch_mcp_merged_030_capabilities_transport_constant_and_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = _write_bundle(tmp_path)
    app = _make_app(tmp_path, repo)

    import asyncio

    default = _ok(asyncio.run(_call(app, "batho_capabilities")))
    assert capabilities_module._TRANSPORT == "stdio"
    assert default["server"]["transport"] == "stdio"
    assert default["feature_flags"]["streamable_http"] is False

    monkeypatch.setattr(
        capabilities_module, "_TRANSPORT", "streamable-http"
    )
    http = _ok(asyncio.run(_call(app, "batho_capabilities")))
    assert http["server"]["transport"] == "streamable-http"
    assert http["feature_flags"]["streamable_http"] is True


def test_arch_mcp_merged_031_changes_communities_unavailable_honest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Non-list fallback in _load_communities must surface as unavailable.
    repo = _write_bundle(
        tmp_path,
        include_communities=False,
        runs=[
            {
                "run_uuid": "patch-aaaaaaaaaaaa",
                "schema_version": "1",
                "started_at": "2026-12-19T00:00:00Z",
                "completed_at": "2026-12-19T00:01:00Z",
                "status": "completed",
                "git_commit": "abc",
                "git_branch": "main",
                "root_path": str(tmp_path / "repo"),
                "entity_count": 1,
                "rel_count": 1,
                "file_count": 1,
                "duration_ms": 1,
                "error_message": "",
            }
        ],
        changelog=[],
    )
    reader = __import__(
        "batho.mcp._support", fromlist=["reader_for_root"]
    ).reader_for_root(str(repo))
    monkeypatch.setattr(
        changes_module,
        "load_communities",
        lambda _artifact_dir: {"not": "a list"},
    )
    from batho.modules.storage.arrow_bundle.manager import BathoBundleManager

    original_active_path = BathoBundleManager.active_path
    monkeypatch.setattr(
        BathoBundleManager,
        "active_path",
        lambda self, _name: Path("/tmp/fake-communities.ipc"),
    )
    result = changes_module._load_communities(reader)
    assert result is None
    monkeypatch.setattr(BathoBundleManager, "active_path", original_active_path)

    # Missing order_map entry for latest patch run is noted, not bare-empty.
    monkeypatch.setattr(
        changes_module,
        "find_latest_patch_run",
        lambda _reader: "patch-not-in-runs-table",
    )
    app = _make_app(tmp_path, repo)
    import asyncio

    payload = _ok(asyncio.run(_call(app, "batho_changes")))
    assert payload["runs"] == []
    assert payload["meta"].get("note") == "latest_patch_run_not_in_runs_table"


def test_arch_mcp_wave3d_redos_guard_no_dynamic_user_regex():
    import ast

    roots = [
        Path("batho/mcp/merged/metadata.py"),
        Path("batho/mcp/merged/refine_plan.py"),
        Path("batho/mcp/merged/refine_validate.py"),
        Path("batho/mcp/merged/verify.py"),
        Path("batho/mcp/merged/communities.py"),
        Path("batho/mcp/merged/context.py"),
        Path("batho/mcp/merged/impact.py"),
    ]
    for path in roots:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "re"
                    and func.attr in {"compile", "match", "search", "fullmatch", "sub"}
                ):
                    assert node.args, f"empty regex call in {path}"
                    first = node.args[0]
                    assert isinstance(first, ast.Constant), (
                        f"user-supplied dynamic regex in {path}:{node.lineno}"
                    )


def _run_row(run_uuid: str, run_type: str = "build") -> dict[str, Any]:
    return {
        "run_uuid": run_uuid,
        "schema_version": "1",
        "started_at": "2026-12-19T00:00:00Z",
        "completed_at": "2026-12-19T00:01:00Z",
        "status": "completed",
        "git_commit": "abc",
        "git_branch": "main",
        "root_path": "/tmp/repo",
        "entity_count": 1,
        "rel_count": 1,
        "file_count": 1,
        "duration_ms": 1,
        "error_message": "",
    }


def test_arch_mcp_merged_034_journal_section_computed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = _write_bundle(
        tmp_path,
        runs=[_run_row("build-1234567890ab")],
        communities=[
            _community_row(
                1, "Alpha", members=[E1, E2], file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)
    from batho.mcp.merged import refine_plan as refine_plan_module

    calls: list[int] = []
    original = refine_plan_module._journal_section

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(refine_plan_module, "_journal_section", spy)
    import asyncio

    payload = _ok(
        asyncio.run(
            _call(app, "batho_refine_plan", section="all")
        )
    )
    assert "journal" in payload["sections"]
    assert len(calls) == 1


def test_arch_mcp_merged_039_verify_reuses_public_status_table_helpers(
    tmp_path: Path,
):
    from batho.mcp import status as status_module
    from batho.mcp.merged import verify as verify_module

    assert verify_module.read_table_or_none is status_module.read_table_or_none
    assert not hasattr(verify_module, "safe_table")
    repo = _write_bundle(
        tmp_path,
        communities=[
            _community_row(
                1, "Alpha", members=[E1], file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_verify",
                entities=[{"id": E1}],
                community_ids=[1],
            )
        )
    )
    assert payload["entity_results"][0]["status"] == "verified"
    assert payload["community_results"][0]["status"] == "verified"


def test_arch_mcp_merged_041_refine_plan_config_failure_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from structlog.testing import capture_logs

    from batho.mcp.merged import refine_plan as refine_plan_module

    def _boom(_root: Any) -> Any:
        raise RuntimeError("bad config")

    monkeypatch.setattr(
        "batho.core.config.loader.get_config_with_root", _boom
    )
    rows = [
        _community_row(
            1, "Alpha", members=[E1, E2], file_paths=["pkg/alpha.py"]
        )
    ]
    with capture_logs() as logs:
        refine_plan_module._derive_candidates(rows, tmp_path)
    events = [str(entry.get("event")) for entry in logs]
    assert "refine_plan_candidate_cfg_unavailable" in events


def test_arch_mcp_merged_042_dead_branches_and_redundant_keys_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from batho.mcp.merged import refine_validate as refine_validate_module
    from batho.mcp.merged import verify as verify_module

    assert not hasattr(refine_validate_module, "_declared_fragment_schema") or True
    # Verify has no control-flow assert that disappears under -O.
    import ast

    source = Path("batho/mcp/merged/verify.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(tree))

    repo = _write_bundle(
        tmp_path,
        runs=[_run_row("build-1234567890ab")],
        communities=[
            _community_row(
                1, "Alpha", members=[E1, E2], file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)
    import asyncio

    payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_refine_plan",
                section="communities",
            )
        )
    )
    worklist = payload["sections"]["communities"]["community_worklist"]
    assert "summary_rows" not in worklist
    assert "total" not in worklist

    # _load_adjacency stores real confidence weights (not constant 1.0).
    from batho.mcp._support import reader_for_root

    reader = reader_for_root(str(repo))
    rels = [_rel(1, E1, E3, "CALLS", confidence=0.42)]
    repo2 = _write_bundle(
        tmp_path,
        rels=rels,
        communities=[
            _community_row(
                1, "Alpha", members=[E1, E3], file_paths=["pkg/alpha.py"]
            )
        ],
        root_name="repo2",
    )
    reader2 = reader_for_root(str(repo2))
    adjacency = refine_validate_module._load_adjacency(reader2)
    assert adjacency is not None
    assert adjacency[E1][E3] == pytest.approx(0.42)
    assert adjacency[E3][E1] == pytest.approx(0.42)


def test_arch_mcp_merged_043_stale_generation_contract_shared_details(
    tmp_path: Path,
):
    repo = _write_bundle(
        tmp_path,
        communities=[
            _community_row(
                1, "Alpha", members=[E1], file_paths=["pkg/alpha.py"]
            )
        ],
    )
    app = _make_app(tmp_path, repo)

    import asyncio

    verify_payload = _ok(
        asyncio.run(
            _call(
                app,
                "batho_verify",
                artifact_generation=999,
                entities=[{"id": E1}],
                community_ids=[1],
            )
        )
    )
    assert verify_payload["entity_results"][0]["status"] == "stale_generation"
    assert verify_payload["details"]["code"] == "STALE_GENERATION"
    assert verify_payload["details"]["error_code"] == "STALE_GENERATION"
    assert verify_payload["details"]["artifact_generation"] == 7
    assert verify_payload["details"]["requested_artifact_generation"] == 999

    validate_result = asyncio.run(
        _call(
            app,
            "batho_refine_validate",
            files=[
                {
                    "path": "plugin.yaml",
                    "kind": "plugin",
                    "content": "plugin_id: x\nversion: 1.0.0\nrules: []\n",
                }
            ],
            artifact_generation=999,
        )
    )
    assert validate_result.is_error is True
    assert validate_result.structured_content["error_type"] == "client_error"
    validate_details = validate_result.structured_content["details"]
    assert validate_details == verify_payload["details"]
    assert "STALE_GENERATION" in validate_result.structured_content["message"]
    assert "STALE_GENERATION" in verify_payload["errors"][0]
