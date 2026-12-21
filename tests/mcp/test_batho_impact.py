"""Tests for the merged batho_impact tool (task-63 / MT-5)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.merged import impact as impact_module
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

SEED = "ent|pkg/seed.py::seed"
CALLER_A = "ent|pkg/caller_a.py::caller_a"
CALLER_B = "ent|pkg/caller_b.py::caller_b"
DEEP = "ent|pkg/deep.py::deep_fn"
QUARANTINED = "ent|pkg/noise.py::noise_fn"
STUB = "unresolved:pkg/noise.py::missing_fn"

FILE_SEED = 1
FILE_CALLER_A = 2
FILE_CALLER_B = 3
FILE_DEEP = 4
FILE_NOISE = 5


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
        "end_line": end_line if end_line is not None else start_line + 2,
        "signature": None,
        "content_hash": None,
        "is_exported": exported,
        "fqn": None,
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
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "source_id": source_id,
        "target_id": target_id,
        "relation_type": relation_type,
        "metadata_json": json.dumps(metadata) if metadata is not None else None,
        "roles": roles,
        "confidence": confidence,
    }


def _community_row(
    community_id: int,
    name: str,
    *,
    members: list[str] | None = None,
    heuristic_label: str | None = None,
    llm_label: str | None = None,
    parent_id: int | None = None,
    absorbed_into: int | None = None,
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
        "level": 1 if parent_id is not None else 0,
        "llm_label": llm_label,
        "label_source": None,
        "label_input_hash": None,
        "label_model": None,
    }


def _write_artifact(
    tmp_path: Path,
    *,
    files: dict[int, str],
    entities: list[dict[str, Any]],
    rels: list[dict[str, Any]],
    communities: list[dict[str, Any]] | None = None,
    include_communities: bool = True,
    generation: int = 7,
) -> Path:
    root = tmp_path / "repo"
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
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


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        data = path.read_bytes()
        result[str(path.relative_to(root))] = (
            len(data),
            hashlib.sha256(data).hexdigest(),
        )
    return result


async def _call_impact(
    app: Any,
    scope: dict[str, Any],
    **kwargs: Any,
):
    payload: dict[str, Any] = {"repo": "sample", "scope": scope}
    payload.update(kwargs)
    return await app.call_tool("batho_impact", payload)


def _base_entities() -> list[dict[str, Any]]:
    return [
        _ent(
            FILE_SEED,
            SEED,
            "seed_fn",
            start_line=1,
            end_line=3,
            exported=True,
            meta={"bsg.domain": "core", "bsg.category": "SERVICE"},
        ),
        _ent(
            FILE_CALLER_A,
            CALLER_A,
            "caller_a",
            start_line=10,
            end_line=12,
            meta={"bsg.domain": "api"},
        ),
        _ent(
            FILE_CALLER_B,
            CALLER_B,
            "caller_b",
            start_line=20,
            end_line=22,
            meta={"bsg.domain": "worker"},
        ),
        _ent(
            FILE_DEEP,
            DEEP,
            "deep_fn",
            start_line=5,
            end_line=7,
            meta={"bsg.domain": "worker"},
        ),
        _ent(
            FILE_NOISE,
            QUARANTINED,
            "noise_fn",
            start_line=1,
            end_line=2,
            exported=True,
            meta={"bsg.noise": True, "bsg.domain": "noise"},
        ),
        _ent(
            FILE_NOISE,
            STUB,
            "missing_fn",
            entity_type="EXTERNAL_SYMBOL",
            start_line=30,
            end_line=30,
        ),
    ]


def _base_files() -> dict[int, str]:
    return {
        FILE_SEED: "pkg/seed.py",
        FILE_CALLER_A: "pkg/caller_a.py",
        FILE_CALLER_B: "pkg/caller_b.py",
        FILE_DEEP: "pkg/deep.py",
        FILE_NOISE: "pkg/noise.py",
    }


def _base_rels() -> list[dict[str, Any]]:
    return [
        _rel(FILE_CALLER_A, CALLER_A, SEED, "CALLS"),
        _rel(FILE_CALLER_B, CALLER_B, CALLER_A, "CALLS"),
        _rel(FILE_DEEP, DEEP, CALLER_B, "CALLS"),
        _rel(FILE_NOISE, QUARANTINED, SEED, "CALLS"),
        _rel(FILE_NOISE, STUB, SEED, "CALLS"),
    ]


@pytest.mark.asyncio
async def test_entity_scope_incoming_depth_exclusions_and_meta(tmp_path: Path):
    root = _write_artifact(
        tmp_path,
        files=_base_files(),
        entities=_base_entities(),
        rels=_base_rels(),
        communities=[],
    )
    app = _make_app(tmp_path, root)
    res = await _call_impact(app, {"kind": "entity", "value": SEED})
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["scope"] == {
        "kind": "entity",
        "value": SEED,
        "resolved_entity_id": SEED,
    }
    ids = [e["entity_id"] for e in payload["affected_entities"]]
    assert ids == [CALLER_A, CALLER_B]
    assert [e["depth"] for e in payload["affected_entities"]] == [1, 2]
    assert payload["affected_entities"][0] == {
        "entity_id": CALLER_A,
        "name": "caller_a",
        "entity_type": "FUNCTION",
        "file": "pkg/caller_a.py",
        "start_line": 10,
        "end_line": 12,
        "depth": 1,
    }
    assert SEED not in ids
    assert QUARANTINED not in ids
    assert STUB not in ids
    assert DEEP not in ids
    assert payload["affected_files"] == [
        {
            "file_path": "pkg/caller_a.py",
            "entity_count": 1,
            "relation_types": ["CALLS"],
        },
        {
            "file_path": "pkg/caller_b.py",
            "entity_count": 1,
            "relation_types": ["CALLS"],
        },
    ]
    assert payload["relation_counts"] == {"CALLS": 2}
    hints = {h["code"]: h for h in payload["risk_hints"]}
    assert [h["code"] for h in payload["risk_hints"]] == sorted(hints)
    assert set(hints) == {"cross_domain", "no_test_coverage", "public_api"}
    assert hints["public_api"]["evidence_entity_ids"] == [SEED]
    assert hints["no_test_coverage"]["evidence_entity_ids"] == [SEED]
    assert hints["cross_domain"]["evidence_entity_ids"] == sorted(
        [CALLER_A, CALLER_B]
    )
    assert payload["meta"]["repo"] == "sample"
    assert payload["meta"]["resolved_via"] == "explicit"
    assert payload["meta"]["artifact_generation"] == 7
    assert payload["meta"]["truncated"] is False
    assert payload["meta"]["pagination"] == {
        "limit": 100,
        "offset": 0,
        "total": 2,
        "next_offset": None,
        "truncated": False,
    }
    assert "Batho Impact" in res.content[0].text


@pytest.mark.asyncio
async def test_unique_name_resolution_and_detailed_markdown(tmp_path: Path):
    root = _write_artifact(
        tmp_path,
        files=_base_files(),
        entities=_base_entities(),
        rels=_base_rels(),
    )
    app = _make_app(tmp_path, root)
    res = await _call_impact(
        app,
        {"kind": "entity", "value": "seed_fn"},
        response_format="detailed",
    )
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["scope"]["value"] == "seed_fn"
    assert payload["scope"]["resolved_entity_id"] == SEED
    assert [e["entity_id"] for e in payload["affected_entities"]] == [
        CALLER_A,
        CALLER_B,
    ]
    assert CALLER_A in res.content[0].text


@pytest.mark.asyncio
async def test_direction_depth_and_bounds(tmp_path: Path):
    files = {1: "pkg/seed.py", 2: "pkg/out.py", 3: "pkg/in.py", 4: "pkg/deep.py"}
    entities = [
        _ent(1, SEED, "seed_fn", start_line=1),
        _ent(2, "ent|out", "out_fn", start_line=10),
        _ent(3, "ent|in", "in_fn", start_line=20),
        _ent(4, "ent|out2", "out_fn_2", start_line=30),
    ]
    rels = [
        _rel(1, SEED, "ent|out", "CALLS"),
        _rel(1, "ent|out", "ent|out2", "CALLS"),
        _rel(1, "ent|in", SEED, "CALLS"),
    ]
    root = _write_artifact(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, root)
    scope = {"kind": "entity", "value": SEED}

    out1 = await _call_impact(app, scope, direction="outgoing", max_depth=1)
    assert not out1.is_error, out1.content
    assert [e["entity_id"] for e in out1.structured_content["affected_entities"]] == [
        "ent|out"
    ]

    inc1 = await _call_impact(app, scope, direction="incoming", max_depth=1)
    assert [e["entity_id"] for e in inc1.structured_content["affected_entities"]] == [
        "ent|in"
    ]

    both1 = await _call_impact(app, scope, direction="both", max_depth=1)
    assert [
        e["entity_id"] for e in both1.structured_content["affected_entities"]
    ] == ["ent|in", "ent|out"]

    out4 = await _call_impact(app, scope, direction="outgoing", max_depth=4)
    assert [
        (e["entity_id"], e["depth"])
        for e in out4.structured_content["affected_entities"]
    ] == [("ent|out", 1), ("ent|out2", 2)]

    clamped_hi = await _call_impact(app, scope, direction="outgoing", max_depth=99)
    assert [
        e["entity_id"] for e in clamped_hi.structured_content["affected_entities"]
    ] == ["ent|out", "ent|out2"]
    clamped_lo = await _call_impact(app, scope, direction="outgoing", max_depth=0)
    assert [
        e["entity_id"] for e in clamped_lo.structured_content["affected_entities"]
    ] == ["ent|out"]


@pytest.mark.asyncio
async def test_relation_role_and_confidence_filters(tmp_path: Path):
    files = {1: "pkg/seed.py", 2: "pkg/a.py", 3: "pkg/b.py", 4: "pkg/c.py"}
    entities = [
        _ent(1, SEED, "seed_fn", exported=False),
        _ent(2, "ent|a", "a_fn", start_line=10),
        _ent(3, "ent|b", "b_fn", start_line=20),
        _ent(4, "ent|c", "c_fn", start_line=30),
    ]
    rels = [
        _rel(1, "ent|a", SEED, "CALLS", roles=8, confidence=0.95),
        _rel(1, "ent|b", SEED, "WRITES", roles=4, confidence=0.5),
        _rel(1, "ent|c", SEED, "IMPORTS", roles=2, confidence=0.95),
    ]
    root = _write_artifact(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, root)
    scope = {"kind": "entity", "value": SEED}

    calls = await _call_impact(app, scope, relation_types=["calls"])
    assert not calls.is_error, calls.content
    assert [
        e["entity_id"] for e in calls.structured_content["affected_entities"]
    ] == ["ent|a"]
    assert calls.structured_content["relation_counts"] == {"CALLS": 1}

    legacy_inverse = await _call_impact(
        app, scope, relation_types=["CALLED_BY"]
    )
    assert [
        e["entity_id"]
        for e in legacy_inverse.structured_content["affected_entities"]
    ] == ["ent|a"]

    writes = await _call_impact(app, scope, symbol_roles=["WriteAccess"])
    assert not writes.is_error, writes.content
    assert [
        e["entity_id"] for e in writes.structured_content["affected_entities"]
    ] == ["ent|b"]
    assert writes.structured_content["relation_counts"] == {"WRITES": 1}
    write_codes = [h["code"] for h in writes.structured_content["risk_hints"]]
    assert "write_access" in write_codes

    high_conf = await _call_impact(app, scope, confidence_threshold=0.9)
    assert not high_conf.is_error, high_conf.content
    assert [
        e["entity_id"] for e in high_conf.structured_content["affected_entities"]
    ] == ["ent|a", "ent|c"]

    nontraversable = await _call_impact(
        app, scope, relation_types=["RATIONALE_FOR"]
    )
    assert nontraversable.is_error
    assert nontraversable.structured_content["error_type"] == "client_error"

    bad_role = await _call_impact(app, scope, symbol_roles=["Bogus"])
    assert bad_role.is_error
    assert bad_role.structured_content["error_type"] == "client_error"

    bad_conf = await _call_impact(app, scope, confidence_threshold=1.5)
    assert bad_conf.is_error
    assert bad_conf.structured_content["error_type"] == "client_error"

    bad_direction = await _call_impact(app, scope, direction="sideways")
    assert bad_direction.is_error
    assert bad_direction.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_file_scope_and_file_errors(tmp_path: Path):
    files = {1: "pkg/seed.py", 2: "pkg/caller.py", 3: "pkg/other.py"}
    entities = [
        _ent(1, "ent|seed1", "seed_one", start_line=1),
        _ent(1, "ent|seed2", "seed_two", start_line=10),
        _ent(1, "unresolved:stub", "stub_fn", entity_type="EXTERNAL_SYMBOL", start_line=20),
        _ent(2, "ent|caller", "caller_fn", start_line=5),
        _ent(3, "ent|other", "other_fn", start_line=5),
    ]
    rels = [
        _rel(2, "ent|caller", "ent|seed1", "CALLS"),
        _rel(3, "ent|other", "ent|caller", "CALLS"),
        _rel(3, "ent|seed2", "ent|other", "USES"),
    ]
    root = _write_artifact(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, root)

    incoming = await _call_impact(
        app, {"kind": "file", "value": "pkg/seed.py"}, max_depth=1
    )
    assert not incoming.is_error, incoming.content
    payload = incoming.structured_content
    assert payload["scope"] == {"kind": "file", "value": "pkg/seed.py"}
    assert "resolved_entity_id" not in payload["scope"]
    assert [e["entity_id"] for e in payload["affected_entities"]] == ["ent|caller"]
    assert payload["affected_files"] == [
        {
            "file_path": "pkg/caller.py",
            "entity_count": 1,
            "relation_types": ["CALLS"],
        }
    ]
    assert all(e["entity_id"] not in {"ent|seed1", "ent|seed2", "unresolved:stub"} for e in payload["affected_entities"])

    outgoing = await _call_impact(
        app,
        {"kind": "file", "value": "pkg/seed.py"},
        direction="outgoing",
        max_depth=1,
    )
    assert [
        e["entity_id"] for e in outgoing.structured_content["affected_entities"]
    ] == ["ent|other"]

    missing = await _call_impact(app, {"kind": "file", "value": "seed.py"})
    assert missing.is_error
    assert missing.structured_content["error_type"] == "client_error"
    details = missing.structured_content["details"]
    assert details["code"] == "FILE_NOT_FOUND"
    assert details["matches"] == ["pkg/seed.py"]

    traversal = await _call_impact(
        app, {"kind": "file", "value": "../../etc/passwd"}
    )
    assert traversal.is_error
    assert traversal.structured_content["error_type"] == "client_error"

    absolute = await _call_impact(
        app, {"kind": "file", "value": "/etc/passwd"}
    )
    assert absolute.is_error
    assert absolute.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_aggregation_files_communities_and_relation_counts(tmp_path: Path):
    files = {1: "pkg/seed.py", 2: "pkg/a.py", 3: "pkg/b.py"}
    entities = [
        _ent(1, SEED, "seed_fn", start_line=1),
        _ent(2, "ent|e2", "e2_fn", start_line=10),
        _ent(3, "ent|e3", "e3_fn", start_line=20),
        _ent(3, "ent|e4", "e4_fn", start_line=30),
    ]
    rels = [
        _rel(2, "ent|e2", SEED, "CALLS"),
        _rel(3, "ent|e3", "ent|e2", "CALLS"),
        _rel(3, "ent|e3", SEED, "IMPORTS"),
    ]
    communities = [
        _community_row(0, "Root", members=[SEED, "ent|e2", "ent|e3"]),
        _community_row(
            1,
            "Leaf One",
            members=["ent|e2", "ent|e3"],
            parent_id=0,
            llm_label="LLM Leaf",
            heuristic_label="Heuristic One",
        ),
        _community_row(
            2,
            "Leaf Two",
            members=["ent|e2"],
            parent_id=0,
            heuristic_label="Heuristic Only",
        ),
        _community_row(3, "Name Only", members=["ent|e3"]),
        _community_row(
            4,
            "Absorbed",
            members=["ent|e2"],
            absorbed_into=1,
        ),
        _community_row(5, "Unrelated", members=["ent|e4"]),
        _community_row(6, "Seed Only", members=[SEED]),
    ]
    root = _write_artifact(
        tmp_path,
        files=files,
        entities=entities,
        rels=rels,
        communities=communities,
    )
    app = _make_app(tmp_path, root)
    res = await _call_impact(app, {"kind": "entity", "value": SEED})
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["relation_counts"] == {"CALLS": 2, "IMPORTS": 1}
    assert payload["affected_files"] == [
        {
            "file_path": "pkg/a.py",
            "entity_count": 1,
            "relation_types": ["CALLS"],
        },
        {
            "file_path": "pkg/b.py",
            "entity_count": 1,
            "relation_types": ["CALLS", "IMPORTS"],
        },
    ]
    assert payload["affected_communities"] == [
        {
            "community_id": 1,
            "label": "LLM Leaf",
            "affected_entity_count": 2,
        },
        {
            "community_id": 2,
            "label": "Heuristic Only",
            "affected_entity_count": 1,
        },
        {
            "community_id": 3,
            "label": "Name Only",
            "affected_entity_count": 1,
        },
    ]

    excluded = await _call_impact(
        app, {"kind": "entity", "value": SEED}, include_communities=False
    )
    assert excluded.structured_content["affected_communities"] == []
    assert "communities_unavailable" not in excluded.structured_content["meta"]


@pytest.mark.asyncio
async def test_missing_communities_table_degrades(tmp_path: Path):
    root = _write_artifact(
        tmp_path,
        files=_base_files(),
        entities=_base_entities(),
        rels=_base_rels(),
        include_communities=False,
    )
    app = _make_app(tmp_path, root)
    res = await _call_impact(app, {"kind": "entity", "value": SEED})
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["affected_communities"] == []
    assert payload["meta"]["communities_unavailable"] is True
    assert "unavailable" in res.content[0].text

    excluded = await _call_impact(
        app, {"kind": "entity", "value": SEED}, include_communities=False
    )
    assert not excluded.is_error
    assert excluded.structured_content["affected_communities"] == []
    assert "communities_unavailable" not in excluded.structured_content["meta"]


@pytest.mark.asyncio
async def test_risk_hints_all_rules_and_evidence(tmp_path: Path):
    files = {
        1: "pkg/seed.py",
        2: "pkg/entry.py",
        3: "pkg/api.py",
        4: "pkg/writer.py",
    }
    entities = [
        _ent(
            1,
            SEED,
            "seed_fn",
            start_line=1,
            exported=True,
            meta={"bsg.domain": "core"},
        ),
        _ent(
            2,
            "ent|entry",
            "main",
            entity_type="ENTRY_POINT",
            start_line=2,
            meta={"bsg.domain": "core"},
        ),
        _ent(
            3,
            "ent|api",
            "api_fn",
            start_line=3,
            exported=True,
            meta={"bsg.domain": "api"},
        ),
        _ent(
            4,
            "ent|writer",
            "write_fn",
            start_line=4,
            meta={"bsg.domain": "core"},
        ),
    ]
    rels = [
        _rel(2, "ent|entry", SEED, "CALLS"),
        _rel(3, "ent|api", SEED, "USES"),
        _rel(4, "ent|writer", SEED, "WRITES"),
    ]
    root = _write_artifact(
        tmp_path, files=files, entities=entities, rels=rels
    )
    app = _make_app(tmp_path, root)
    res = await _call_impact(
        app,
        {"kind": "entity", "value": SEED},
        direction="incoming",
        max_depth=1,
        limit=4,
    )
    assert not res.is_error, res.content
    hints = res.structured_content["risk_hints"]
    assert [h["code"] for h in hints] == [
        "cross_domain",
        "entry_point",
        "high_fanout",
        "no_test_coverage",
        "public_api",
        "write_access",
    ]
    by_code = {h["code"]: h for h in hints}
    assert by_code["public_api"]["evidence_entity_ids"] == sorted(
        [SEED, "ent|api"]
    )
    assert by_code["entry_point"]["evidence_entity_ids"] == ["ent|entry"]
    assert by_code["high_fanout"]["evidence_entity_ids"] == sorted(
        ["ent|entry", "ent|api", "ent|writer"]
    )
    assert by_code["cross_domain"]["evidence_entity_ids"] == sorted(
        ["ent|entry", "ent|api", "ent|writer"]
    )
    assert by_code["no_test_coverage"]["evidence_entity_ids"] == [SEED]
    assert by_code["write_access"]["evidence_entity_ids"] == sorted(
        [SEED, "ent|writer"]
    )
    for hint in hints:
        evidence = hint["evidence_entity_ids"]
        assert evidence == sorted(set(evidence))
        assert len(evidence) <= 10


@pytest.mark.asyncio
async def test_no_test_coverage_cleared_by_tested_by_or_test_entity(tmp_path: Path):
    files = {1: "pkg/seed.py", 2: "pkg/caller.py", 3: "pkg/test_seed.py"}
    entities = [
        _ent(1, SEED, "seed_fn", start_line=1),
        _ent(2, "ent|caller", "caller_fn", start_line=5),
        _ent(
            3,
            "ent|test",
            "test_seed_fn",
            start_line=5,
            meta={"bsg.category": "TEST"},
        ),
    ]
    rels_with_tested = [
        _rel(2, "ent|caller", SEED, "CALLS"),
        _rel(3, SEED, "ent|test", "TESTED_BY"),
    ]
    root1 = _write_artifact(
        tmp_path / "with_tested",
        files=files,
        entities=entities,
        rels=rels_with_tested,
    )
    app1 = _make_app(tmp_path / "with_tested", root1)
    res1 = await _call_impact(app1, {"kind": "entity", "value": SEED})
    assert not res1.is_error, res1.content
    assert "no_test_coverage" not in {
        h["code"] for h in res1.structured_content["risk_hints"]
    }

    entities_with_test_affected = [
        _ent(1, SEED, "seed_fn", start_line=1),
        _ent(
            2,
            "ent|test",
            "test_seed_fn",
            start_line=5,
            meta={"bsg.category": "TEST"},
        ),
    ]
    rels_test_affected = [_rel(2, "ent|test", SEED, "CALLS")]
    root2 = _write_artifact(
        tmp_path / "with_test_affected",
        files={1: "pkg/seed.py", 2: "pkg/test_seed.py"},
        entities=entities_with_test_affected,
        rels=rels_test_affected,
    )
    app2 = _make_app(tmp_path / "with_test_affected", root2)
    res2 = await _call_impact(app2, {"kind": "entity", "value": SEED})
    assert not res2.is_error, res2.content
    assert "no_test_coverage" not in {
        h["code"] for h in res2.structured_content["risk_hints"]
    }


@pytest.mark.asyncio
async def test_risk_evidence_cap_and_sorting(tmp_path: Path):
    files = {1: "pkg/seed.py"}
    entities = [_ent(1, SEED, "seed_fn", start_line=1, exported=True)]
    rels: list[dict[str, Any]] = []
    for idx in range(12):
        fid = 10 + idx
        files[fid] = f"pkg/f{idx:02d}.py"
        eid = f"ent|caller_{idx:02d}"
        entities.append(
            _ent(fid, eid, f"caller_{idx:02d}", start_line=idx + 1, exported=True)
        )
        rels.append(_rel(fid, eid, SEED, "CALLS"))
    root = _write_artifact(tmp_path, files=files, entities=entities, rels=rels)
    app = _make_app(tmp_path, root)
    res = await _call_impact(app, {"kind": "entity", "value": SEED})
    assert not res.is_error, res.content
    hints = {h["code"]: h for h in res.structured_content["risk_hints"]}
    assert "public_api" in hints
    evidence = hints["public_api"]["evidence_entity_ids"]
    expected = sorted([SEED] + [f"ent|caller_{idx:02d}" for idx in range(12)])[:10]
    assert evidence == expected
    assert len(evidence) == 10


@pytest.mark.asyncio
async def test_truncation_pagination_limit_cap_and_determinism(tmp_path: Path):
    files = {1: "pkg/seed.py"}
    entities = [_ent(1, SEED, "seed_fn", start_line=1)]
    rels: list[dict[str, Any]] = []
    for idx in range(5):
        fid = 20 + idx
        files[fid] = f"pkg/c{idx}.py"
        eid = f"ent|c{idx}"
        entities.append(
            _ent(fid, eid, f"c{idx}", start_line=(idx + 1) * 10)
        )
        rels.append(_rel(fid, eid, SEED, "CALLS"))
    root = _write_artifact(tmp_path, files=files, entities=entities, rels=rels)
    app = _make_app(tmp_path, root)
    scope = {"kind": "entity", "value": SEED}
    first = await _call_impact(app, scope, limit=2)
    second = await _call_impact(app, scope, limit=2)
    assert not first.is_error, first.content
    payload = first.structured_content
    assert len(payload["affected_entities"]) == 2
    assert [e["depth"] for e in payload["affected_entities"]] == [1, 1]
    assert [e["file"] for e in payload["affected_entities"]] == [
        "pkg/c0.py",
        "pkg/c1.py",
    ]
    assert payload["meta"]["truncated"] is True
    assert payload["meta"]["pagination"] == {
        "limit": 2,
        "offset": 0,
        "total": 5,
        "next_offset": 2,
        "truncated": True,
    }
    assert payload == second.structured_content
    assert first.content[0].text == second.content[0].text
    assert json.dumps(payload, sort_keys=True) == json.dumps(
        second.structured_content, sort_keys=True
    )

    zero = await _call_impact(app, scope, limit=0)
    assert zero.structured_content["meta"]["pagination"]["limit"] == 1
    assert len(zero.structured_content["affected_entities"]) == 1

    files_many = {1: "pkg/seed.py"}
    entities_many = [_ent(1, SEED, "seed_fn", start_line=1)]
    rels_many: list[dict[str, Any]] = []
    for idx in range(505):
        fid = 1000 + idx
        files_many[fid] = f"pkg/m{idx:03d}.py"
        eid = f"ent|m{idx:03d}"
        entities_many.append(_ent(fid, eid, f"m{idx:03d}", start_line=1))
        rels_many.append(_rel(fid, eid, SEED, "CALLS"))
    root_many = _write_artifact(
        tmp_path / "many",
        files=files_many,
        entities=entities_many,
        rels=rels_many,
    )
    app_many = _make_app(tmp_path / "many", root_many)
    capped = await _call_impact(app_many, scope, limit=1000)
    assert not capped.is_error, capped.content
    capped_payload = capped.structured_content
    assert len(capped_payload["affected_entities"]) == 500
    assert capped_payload["meta"]["truncated"] is True
    assert capped_payload["meta"]["pagination"] == {
        "limit": 500,
        "offset": 0,
        "total": 505,
        "next_offset": 500,
        "truncated": True,
    }


@pytest.mark.asyncio
async def test_ambiguous_missing_and_invalid_scope_errors(tmp_path: Path):
    files = {1: "pkg/seed.py"}
    entities = [_ent(1, SEED, "seed_fn", start_line=1)]
    rels: list[dict[str, Any]] = []
    for idx in range(12):
        fid = 30 + idx
        files[fid] = f"pkg/dup_{idx:02d}.py"
        eid = f"ent|dup_{idx:02d}"
        entities.append(
            _ent(
                fid,
                eid,
                "dup_name",
                start_line=100 - idx,
            )
        )
    entities.append(_ent(99, "ent|unique", "unique_fn", start_line=1))
    files[99] = "pkg/unique.py"
    root = _write_artifact(tmp_path, files=files, entities=entities, rels=rels)
    app = _make_app(tmp_path, root)

    ambiguous = await _call_impact(
        app, {"kind": "entity", "value": "dup_name"}
    )
    assert ambiguous.is_error
    assert ambiguous.structured_content["error_type"] == "client_error"
    details = ambiguous.structured_content["details"]
    assert details["code"] == "AMBIGUOUS_ENTITY"
    assert details["error_code"] == "AMBIGUOUS_ENTITY"
    candidates = details["candidates"]
    assert len(candidates) == 10
    assert [c["file"] for c in candidates] == sorted(
        c["file"] for c in candidates
    )
    for candidate in candidates:
        assert set(candidate) == {
            "entity_id",
            "entity_type",
            "file",
            "start_line",
            "end_line",
        }

    missing = await _call_impact(
        app, {"kind": "entity", "value": "totally_missing_entity"}
    )
    assert missing.is_error
    assert missing.structured_content["error_type"] == "client_error"
    missing_details = missing.structured_content["details"]
    assert missing_details["code"] == "ENTITY_NOT_FOUND"
    assert missing_details["nearest_matches"] == []
    assert missing_details["nearest"] == []

    invalid_kind = await _call_impact(app, {"kind": "method", "value": "x"})
    assert invalid_kind.is_error
    assert invalid_kind.structured_content["details"]["code"] == "INVALID_SCOPE"

    empty_value = await _call_impact(app, {"kind": "entity", "value": "  "})
    assert empty_value.is_error
    assert empty_value.structured_content["details"]["code"] == "INVALID_SCOPE"

    bad_scope = await _call_impact(app, {})
    assert bad_scope.is_error
    assert bad_scope.structured_content["details"]["code"] == "INVALID_SCOPE"


@pytest.mark.asyncio
async def test_descriptor_schema_profile_registration_and_no_writes(
    tmp_path: Path,
):
    root = _write_artifact(
        tmp_path,
        files=_base_files(),
        entities=_base_entities(),
        rels=_base_rels(),
    )
    before = _snapshot(root)
    app = _make_app(tmp_path, root)
    tools = {tool.name: tool for tool in await app.list_tools()}
    assert "batho_impact" in tools
    tool = tools["batho_impact"]
    assert tool.title == "Batho Impact"
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "retrieval"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    input_props = tool.parameters["properties"]
    for key in (
        "repo",
        "scope",
        "direction",
        "max_depth",
        "relation_types",
        "symbol_roles",
        "confidence_threshold",
        "limit",
        "include_communities",
        "response_format",
        "max_tokens",
    ):
        assert key in input_props
    validator = Draft202012Validator(tool.output_schema)

    res = await _call_impact(app, {"kind": "entity", "value": SEED})
    assert not res.is_error, res.content
    validator.validate(res.structured_content)

    tiny = await _call_impact(
        app, {"kind": "entity", "value": SEED}, max_tokens=1
    )
    assert not tiny.is_error
    assert tiny.structured_content["meta"]["truncated"] is False
    assert tiny.structured_content["meta"]["content_truncated"] is True

    err = await _call_impact(
        app, {"kind": "entity", "value": "totally_missing_entity"}
    )
    assert err.is_error
    validator.validate(err.structured_content)

    after = _snapshot(root)
    assert before == after

    for profile in ("harness-apply", "all"):
        profile_app = _make_app(tmp_path, root, profile=profile)
        profile_names = {tool.name for tool in await profile_app.list_tools()}
        assert "batho_impact" in profile_names

    default_app = _make_app(tmp_path, root, profile="default")
    default_names = {tool.name for tool in await default_app.list_tools()}
    assert "batho_impact" not in default_names

    assert impact_module.TOOL_NAMES == ("batho_impact",)


def test_tool_names_contract():
    assert impact_module.TOOL_NAMES == ("batho_impact",)
