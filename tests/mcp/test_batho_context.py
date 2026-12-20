"""Tests for the merged batho_context tool (task-64 / MT-6)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.merged import context as context_module
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

SEED = "ent|pkg/seed.py::seed_fn"
HELPER_A = "ent|pkg/seed.py::helper_a"
NEIGHBOR = "ent|pkg/neighbor.py::neighbor_fn"
FAR = "ent|pkg/far.py::far_fn"
QUARANTINED = "ent|pkg/far.py::noise_fn"

FILE_SEED = 1
FILE_NEIGHBOR = 2
FILE_FAR = 3

SEED_SOURCE = (
    "def seed_fn(value):\n"
    "    total = value + 1\n"
    "    return helper_a(total)\n"
)
HELPER_SOURCE = "def helper_a(total):\n    return total * 2\n"
NEIGHBOR_SOURCE = "def neighbor_fn():\n    return seed_fn(1)\n"


def _file_row(file_id: int, file_path: str) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "file_path": file_path,
        "content_hash": f"hash-{file_id}",
        "mtime_ns": None,
        "inode": None,
        "size": 100,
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
        "signature": f"def {name}():",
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


def _storage_row(
    file_id: int,
    entity_id: str,
    content: str,
    *,
    start_byte: int = 0,
) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "entity_id": entity_id,
        "raw_content": content,
        "raw_bytes": None,
        "leading_ws": "",
        "trailing_ws": "",
        "ast_node_type": "function_definition",
        "parent_id": None,
        "start_byte": start_byte,
        "end_byte": start_byte + len(content.encode("utf-8")),
    }


def _community_row(
    community_id: int,
    name: str,
    *,
    members: list[str] | None = None,
    file_paths: list[str] | None = None,
    top_entities: list[str] | None = None,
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
        "top_entities": top_entities,
        "description": f"description for {name}",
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


def _write_artifact(
    tmp_path: Path,
    *,
    files: dict[int, str] | None = None,
    entities: list[dict[str, Any]] | None = None,
    rels: list[dict[str, Any]] | None = None,
    storage: list[dict[str, Any]] | None = None,
    communities: list[dict[str, Any]] | None = None,
    include_communities: bool = True,
    generation: int = 7,
) -> Path:
    root = tmp_path / "repo"
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    files = files if files is not None else _base_files()
    entities = entities if entities is not None else _base_entities()
    rels = rels if rels is not None else _base_rels()
    storage = storage if storage is not None else _base_storage()
    communities = communities if communities is not None else _base_communities()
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
    write_simple_ipc(
        storage,
        ALL_SCHEMAS["storage_views"],
        artifact / "storage_views.v1.ipc",
    )
    active_files: dict[str, str] = {
        "file_tracking": "file_tracking.v1.ipc",
        "agent_views": "agent_views.v1.ipc",
        "rels_views": "rels_views.v1.ipc",
        "storage_views": "storage_views.v1.ipc",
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


def _base_files() -> dict[int, str]:
    return {
        FILE_SEED: "pkg/seed.py",
        FILE_NEIGHBOR: "pkg/neighbor.py",
        FILE_FAR: "pkg/far.py",
    }


def _base_entities() -> list[dict[str, Any]]:
    return [
        _ent(
            FILE_SEED,
            SEED,
            "seed_fn",
            start_line=1,
            end_line=8,
            exported=True,
            meta={"bsg.category": "code", "bsg.domain": "core", "tag": "seed"},
        ),
        _ent(
            FILE_SEED,
            HELPER_A,
            "helper_a",
            start_line=10,
            end_line=12,
            meta={"bsg.category": "code", "tag": "helper"},
        ),
        _ent(
            FILE_NEIGHBOR,
            NEIGHBOR,
            "neighbor_fn",
            start_line=3,
            end_line=6,
            meta={"bsg.category": "code", "tag": "neighbor"},
        ),
        _ent(
            FILE_FAR,
            FAR,
            "far_fn",
            start_line=1,
            end_line=2,
            meta={"bsg.category": "code"},
        ),
        _ent(
            FILE_FAR,
            QUARANTINED,
            "noise_fn",
            start_line=5,
            end_line=6,
            meta={"bsg.noise": True, "bsg.category": "noise"},
        ),
    ]


def _base_rels() -> list[dict[str, Any]]:
    return [
        _rel(FILE_SEED, SEED, HELPER_A, "CALLS"),
        _rel(FILE_NEIGHBOR, NEIGHBOR, SEED, "CALLS"),
        _rel(FILE_NEIGHBOR, NEIGHBOR, FAR, "CALLS"),
        _rel(FILE_FAR, QUARANTINED, SEED, "CALLS"),
    ]


def _base_storage() -> list[dict[str, Any]]:
    return [
        _storage_row(FILE_SEED, SEED, SEED_SOURCE),
        _storage_row(FILE_SEED, HELPER_A, HELPER_SOURCE, start_byte=50),
        _storage_row(FILE_NEIGHBOR, NEIGHBOR, NEIGHBOR_SOURCE),
    ]


def _base_communities() -> list[dict[str, Any]]:
    return [
        _community_row(
            0,
            "root-community",
            members=[SEED, HELPER_A],
            file_paths=["pkg/seed.py"],
            level=1,
        ),
        _community_row(
            1,
            "seed-helpers",
            members=[SEED, HELPER_A],
            file_paths=["pkg/seed.py"],
            top_entities=["seed_fn", "helper_a"],
            heuristic_label="Seed Helpers",
            parent_id=0,
        ),
        _community_row(
            3,
            "shared-util",
            members=[NEIGHBOR, SEED, HELPER_A],
            file_paths=["pkg/neighbor.py", "pkg/seed.py"],
            top_entities=["neighbor_fn", "seed_fn", "helper_a"],
            llm_label="Shared Utilities",
        ),
        _community_row(
            4,
            "absorbed-old",
            members=[SEED],
            file_paths=["pkg/seed.py"],
            absorbed_into=1,
        ),
    ]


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


async def _call_context(
    app: Any,
    scope: dict[str, Any],
    **kwargs: Any,
):
    payload: dict[str, Any] = {"repo": "sample", "scope": scope}
    payload.update(kwargs)
    return await app.call_tool("batho_context", payload)


def _structured(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.content
    structured = result.structured_content
    assert isinstance(structured, dict)
    return structured


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def _recompute_digest(payload: dict[str, Any]) -> str:
    digest_payload = {
        "artifact_generation": payload["artifact_generation"],
        "evidence_ids": [item["evidence_id"] for item in payload["evidence"]],
        "scope": payload["scope"],
    }
    return hashlib.sha256(
        _canonical_json(digest_payload).encode("utf-8")
    ).hexdigest()


@pytest.fixture
def fixture_root(tmp_path: Path) -> Path:
    return _write_artifact(tmp_path)


@pytest.mark.asyncio
async def test_entity_scope_depth_community_source_metadata_and_relations(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)

    res = await _call_context(app, {"kind": "entity", "value": SEED})
    payload = _structured(res)
    assert payload["scope"] == {
        "kind": "entity",
        "value": SEED,
        "resolved": SEED,
    }
    assert payload["artifact_generation"] == 7
    kinds = {item["kind"] for item in payload["evidence"]}
    assert kinds == {"entity", "community", "relation", "source"}

    entity_ids = [
        item["ref"] for item in payload["evidence"] if item["kind"] == "entity"
    ]
    assert set(entity_ids) == {SEED, HELPER_A, NEIGHBOR}
    assert FAR not in entity_ids
    assert QUARANTINED not in entity_ids

    seed_item = next(
        item for item in payload["evidence"] if item["evidence_id"] == f"ent:{SEED}"
    )
    assert seed_item["data"]["metadata"] == {
        "bsg.category": "code",
        "bsg.domain": "core",
        "tag": "seed",
    }
    assert seed_item["data"]["file"] == "pkg/seed.py"
    assert seed_item["citations"] == [
        {
            "entity_id": SEED,
            "file": "pkg/seed.py",
            "start_line": 1,
            "end_line": 8,
        }
    ]

    community_item = next(
        item for item in payload["evidence"] if item["kind"] == "community"
    )
    assert community_item["evidence_id"] == "com:1"
    assert community_item["data"]["label"] == "Seed Helpers"
    assert community_item["data"]["parent_id"] == 0

    source_item = next(
        item for item in payload["evidence"] if item["kind"] == "source"
    )
    assert source_item["evidence_id"] == f"src:{SEED}"
    assert source_item["data"]["raw_content"] == SEED_SOURCE

    relation_ids = {
        item["evidence_id"]
        for item in payload["evidence"]
        if item["kind"] == "relation"
    }
    assert f"rel:{SEED}->{HELPER_A}:CALLS" in relation_ids
    assert f"rel:{NEIGHBOR}->{SEED}:CALLS" in relation_ids
    assert f"rel:{QUARANTINED}->{SEED}:CALLS" not in relation_ids

    depth_two = _structured(
        await _call_context(
            app, {"kind": "entity", "value": SEED}, depth=2
        )
    )
    depth_two_entities = {
        item["ref"]
        for item in depth_two["evidence"]
        if item["kind"] == "entity"
    }
    assert {SEED, HELPER_A, NEIGHBOR, FAR} <= depth_two_entities
    assert QUARANTINED not in depth_two_entities

    depth_zero = _structured(
        await _call_context(
            app, {"kind": "entity", "value": SEED}, depth=0
        )
    )
    depth_zero_entities = {
        item["ref"]
        for item in depth_zero["evidence"]
        if item["kind"] == "entity"
    }
    assert depth_zero_entities == {SEED}

    no_source = _structured(
        await _call_context(
            app,
            {"kind": "entity", "value": SEED},
            include_source=False,
            include_community=False,
            include_relations=False,
        )
    )
    assert {item["kind"] for item in no_source["evidence"]} == {"entity"}

    no_meta = _structured(
        await _call_context(
            app,
            {"kind": "entity", "value": SEED},
            include_metadata=False,
        )
    )
    for item in no_meta["evidence"]:
        if item["kind"] == "entity":
            assert item["data"]["metadata"] == {}

    selected_meta = _structured(
        await _call_context(
            app,
            {"kind": "entity", "value": SEED},
            metadata_keys=["tag"],
        )
    )
    seed_selected = next(
        item
        for item in selected_meta["evidence"]
        if item["evidence_id"] == f"ent:{SEED}"
    )
    assert seed_selected["data"]["metadata"] == {"tag": "seed"}

    by_name = _structured(
        await _call_context(app, {"kind": "entity", "value": "seed_fn"})
    )
    assert by_name["scope"]["resolved"] == SEED

    no_relations = _structured(
        await _call_context(
            app,
            {"kind": "entity", "value": SEED},
            include_relations=False,
        )
    )
    assert "relation" not in {item["kind"] for item in no_relations["evidence"]}


@pytest.mark.asyncio
async def test_file_scope_dossier_connectivity_errors_and_no_embedded_source(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    payload = _structured(
        await _call_context(app, {"kind": "file", "value": "pkg/seed.py"})
    )
    assert payload["scope"] == {
        "kind": "file",
        "value": "pkg/seed.py",
        "resolved": "pkg/seed.py",
    }
    kinds = [item["kind"] for item in payload["evidence"]]
    assert "file" in kinds
    assert "relation" in kinds
    assert "source" not in kinds

    file_item = next(
        item for item in payload["evidence"] if item["kind"] == "file"
    )
    assert file_item["evidence_id"] == "file:pkg/seed.py"
    assert file_item["data"]["file_path"] == "pkg/seed.py"
    assert file_item["data"]["entity_count"] == 2
    assert file_item["data"]["entities_truncated"] is False
    assert file_item["data"]["internal_edges_count"] == 1
    connectivity = file_item["data"]["connectivity"]
    assert {
        "depends_on",
        "depended_on_by",
        "external",
        "stats",
    } <= set(connectivity)
    assert [
        entry["file"] for entry in connectivity["depended_on_by"]
    ] == ["pkg/far.py", "pkg/neighbor.py"]
    assert connectivity["stats"]["artifact_generation"] == 7

    entity_ids = {
        item["ref"]
        for item in payload["evidence"]
        if item["kind"] == "entity"
    }
    assert entity_ids == {SEED, HELPER_A}
    relation_ids = {
        item["evidence_id"]
        for item in payload["evidence"]
        if item["kind"] == "relation"
    }
    assert relation_ids == {f"rel:{SEED}->{HELPER_A}:CALLS"}

    missing = await _call_context(
        app, {"kind": "file", "value": "pkg/missing.py"}
    )
    assert missing.is_error
    assert missing.structured_content["error_type"] == "client_error"
    assert (
        missing.structured_content["details"]["code"] == "FILE_NOT_FOUND"
    )

    traversal = await _call_context(
        app, {"kind": "file", "value": "../secret.py"}
    )
    assert traversal.is_error
    assert traversal.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_community_scope_members_sorted_bounded_and_sources(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    payload = _structured(
        await _call_context(app, {"kind": "community", "value": 3})
    )
    assert payload["scope"] == {
        "kind": "community",
        "value": 3,
        "resolved": 3,
    }
    community_item = next(
        item for item in payload["evidence"] if item["kind"] == "community"
    )
    data = community_item["data"]
    assert community_item["evidence_id"] == "com:3"
    assert data["label"] == "Shared Utilities"
    assert data["llm_label"] == "Shared Utilities"
    assert data["member_count"] == 3
    assert data["members_truncated"] is False
    assert data["member_entity_ids"] == sorted([NEIGHBOR, SEED, HELPER_A])
    assert data["file_paths"] == ["pkg/neighbor.py", "pkg/seed.py"]

    entity_ids = {
        item["ref"]
        for item in payload["evidence"]
        if item["kind"] == "entity"
    }
    assert entity_ids == {NEIGHBOR, SEED, HELPER_A}
    source_ids = {
        item["ref"]
        for item in payload["evidence"]
        if item["kind"] == "source"
    }
    assert source_ids == {SEED, HELPER_A, NEIGHBOR}

    no_source = _structured(
        await _call_context(
            app,
            {"kind": "community", "value": "3"},
            include_source=False,
        )
    )
    assert "source" not in {item["kind"] for item in no_source["evidence"]}
    assert no_source["scope"]["resolved"] == 3

    missing = await _call_context(
        app, {"kind": "community", "value": 999}
    )
    assert missing.is_error
    assert missing.structured_content["error_type"] == "client_error"
    assert (
        missing.structured_content["details"]["code"]
        == "COMMUNITY_NOT_FOUND"
    )


@pytest.mark.asyncio
async def test_query_scope_results_and_internal_edges(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    payload = _structured(
        await _call_context(app, {"kind": "query", "value": "fn"})
    )
    assert payload["scope"] == {
        "kind": "query",
        "value": "fn",
        "resolved": "fn",
    }
    entity_ids = [
        item["ref"]
        for item in payload["evidence"]
        if item["kind"] == "entity"
    ]
    assert set(entity_ids) == {SEED, NEIGHBOR, FAR}
    assert QUARANTINED not in entity_ids
    relation_ids = {
        item["evidence_id"]
        for item in payload["evidence"]
        if item["kind"] == "relation"
    }
    assert relation_ids == {
        f"rel:{NEIGHBOR}->{SEED}:CALLS",
        f"rel:{NEIGHBOR}->{FAR}:CALLS",
    }
    assert "source" not in {item["kind"] for item in payload["evidence"]}

    no_relations = _structured(
        await _call_context(
            app,
            {"kind": "query", "value": "fn"},
            include_relations=False,
        )
    )
    assert "relation" not in {
        item["kind"] for item in no_relations["evidence"]
    }

    no_meta = _structured(
        await _call_context(
            app,
            {"kind": "query", "value": "fn"},
            include_metadata=False,
        )
    )
    for item in no_meta["evidence"]:
        if item["kind"] == "entity":
            assert item["data"]["metadata"] == {}


@pytest.mark.asyncio
async def test_determinism_ordering_and_fixed_digest(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    scope = {"kind": "entity", "value": SEED}
    first = await _call_context(app, scope)
    second = await _call_context(app, scope)
    first_payload = _structured(first)
    second_payload = _structured(second)
    assert first_payload == second_payload
    assert first.content[0].text == second.content[0].text
    assert _canonical_json(first_payload) == _canonical_json(second_payload)

    evidence = first_payload["evidence"]
    priority = context_module.KIND_PRIORITY
    ordered_keys = [
        (
            priority[item["kind"]],
            item["citations"][0]["file"] if item["citations"] else "",
            item["citations"][0]["start_line"] is None
            if item["citations"]
            else True,
            item["citations"][0]["start_line"]
            if item["citations"]
            and item["citations"][0]["start_line"] is not None
            else 0,
            item["evidence_id"],
        )
        for item in evidence
    ]
    assert ordered_keys == sorted(ordered_keys)

    assert first_payload["ordering_digest"] == _recompute_digest(first_payload)
    assert (
        first_payload["ordering_digest"]
        == "e1b99c57acc526abebb8e0bb56d44dd835dfe4555ace03c6443f5053c20d371d"
    )


@pytest.mark.asyncio
async def test_citations_deduped_in_evidence_order(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    payload = _structured(
        await _call_context(app, {"kind": "entity", "value": SEED})
    )
    citations = payload["citations"]
    keys = [
        (
            cite["entity_id"],
            cite["file"],
            cite["start_line"],
            cite["end_line"],
        )
        for cite in citations
    ]
    assert len(keys) == len(set(keys))

    expected_order: list[tuple[Any, ...]] = []
    seen: set[tuple[Any, ...]] = set()
    for item in payload["evidence"]:
        for cite in item["citations"]:
            key = (
                cite["entity_id"],
                cite["file"],
                cite["start_line"],
                cite["end_line"],
            )
            if key not in seen:
                seen.add(key)
                expected_order.append(key)
    assert keys == expected_order

    source_item = next(
        item for item in payload["evidence"] if item["kind"] == "source"
    )
    assert source_item["citations"] == [
        {
            "entity_id": SEED,
            "file": "pkg/seed.py",
            "start_line": 1,
            "end_line": 8,
        }
    ]
    relation_items = [
        item for item in payload["evidence"] if item["kind"] == "relation"
    ]
    for item in relation_items:
        assert item["citations"]
        cs = item["citations"]
        assert len(cs) == len(
            {
                (
                    c["entity_id"],
                    c["file"],
                    c["start_line"],
                    c["end_line"],
                )
                for c in cs
            }
        )


@pytest.mark.asyncio
async def test_budget_truncation_and_offset_continuation(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    scope = {"kind": "entity", "value": SEED}
    full = _structured(
        await _call_context(app, scope, token_budget=50000)
    )
    full_ids = [item["evidence_id"] for item in full["evidence"]]
    assert full["truncated"] is False
    assert full["next_offset"] is None
    assert len(full_ids) >= 6

    budget = 256
    first = _structured(
        await _call_context(app, scope, token_budget=budget)
    )
    assert first["truncated"] is True
    assert first["next_offset"] == len(first["evidence"])
    assert 0 < first["next_offset"] < len(full_ids)
    assert first["token_estimate"] <= budget
    assert first["meta"]["token_budget"] == budget
    assert first["meta"]["total_evidence"] == len(full_ids)
    assert first["meta"]["returned_evidence"] == len(first["evidence"])
    assert first["ordering_digest"] == full["ordering_digest"]
    assert [item["evidence_id"] for item in first["evidence"]] == full_ids[
        : first["next_offset"]
    ]

    collected: list[str] = [item["evidence_id"] for item in first["evidence"]]
    offset = first["next_offset"]
    page = first
    while offset is not None:
        page = _structured(
            await _call_context(
                app, scope, token_budget=budget, offset=offset
            )
        )
        assert page["ordering_digest"] == full["ordering_digest"]
        page_ids = [item["evidence_id"] for item in page["evidence"]]
        assert page_ids
        assert page_ids == full_ids[offset : offset + len(page_ids)]
        assert page["token_estimate"] <= budget
        collected.extend(page_ids)
        offset = page["next_offset"]
    assert collected == full_ids
    assert len(collected) == len(set(collected))

    beyond = _structured(
        await _call_context(
            app, scope, token_budget=budget, offset=len(full_ids) + 5
        )
    )
    assert beyond["evidence"] == []
    assert beyond["citations"] == []
    assert beyond["truncated"] is False
    assert beyond["next_offset"] is None
    assert beyond["token_estimate"] == 0
    assert beyond["ordering_digest"] == full["ordering_digest"]


@pytest.mark.asyncio
async def test_stale_generation_client_error(
    tmp_path: Path, fixture_root: Path
):
    app = _make_app(tmp_path, fixture_root)
    ok = _structured(
        await _call_context(
            app,
            {"kind": "entity", "value": SEED},
            artifact_generation=7,
        )
    )
    assert ok["artifact_generation"] == 7

    stale = await _call_context(
        app,
        {"kind": "entity", "value": SEED},
        artifact_generation=6,
    )
    assert stale.is_error
    envelope = stale.structured_content
    assert envelope["error"] is True
    assert envelope["error_type"] == "client_error"
    assert envelope["details"]["code"] == "STALE_GENERATION"
    assert envelope["details"]["error_code"] == "STALE_GENERATION"
    assert envelope["details"]["requested_generation"] == 6
    assert envelope["details"]["artifact_generation"] == 7


@pytest.mark.asyncio
async def test_validation_errors(tmp_path: Path, fixture_root: Path):
    app = _make_app(tmp_path, fixture_root)
    cases = [
        ({"kind": "method", "value": "x"}, {}),
        ({"kind": "entity", "value": "  "}, {}),
        ({"kind": "file", "value": "pkg/seed.py"}, {"depth": 4}),
        ({"kind": "file", "value": "pkg/seed.py"}, {"token_budget": 100}),
        ({"kind": "file", "value": "pkg/seed.py"}, {"offset": -1}),
        (
            {"kind": "file", "value": "pkg/seed.py"},
            {"metadata_keys": ["", " "]},
        ),
    ]
    for scope, kwargs in cases:
        result = await _call_context(app, scope, **kwargs)
        assert result.is_error, (scope, kwargs)
        assert result.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_descriptor_schema_profile_registration_and_no_writes(
    tmp_path: Path, fixture_root: Path
):
    before = _snapshot(fixture_root)
    app = _make_app(tmp_path, fixture_root)
    tools = {tool.name: tool for tool in await app.list_tools()}
    assert "batho_context" in tools
    tool = tools["batho_context"]
    assert tool.title == "Batho Context"
    assert tool.annotations is not None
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
        "artifact_generation",
        "scope",
        "depth",
        "token_budget",
        "include_source",
        "include_metadata",
        "metadata_keys",
        "include_relations",
        "include_community",
        "offset",
    ):
        assert key in input_props

    validator = Draft202012Validator(tool.output_schema)
    for scope in (
        {"kind": "entity", "value": SEED},
        {"kind": "file", "value": "pkg/seed.py"},
        {"kind": "community", "value": 3},
        {"kind": "query", "value": "fn"},
    ):
        result = await _call_context(app, scope)
        assert not result.is_error, result.content
        validator.validate(result.structured_content)

    stale = await _call_context(
        app,
        {"kind": "entity", "value": SEED},
        artifact_generation=6,
    )
    assert stale.is_error
    validator.validate(stale.structured_content)

    for profile in ("harness", "harness-apply", "all"):
        profile_app = _make_app(tmp_path, fixture_root, profile=profile)
        profile_names = {t.name for t in await profile_app.list_tools()}
        assert "batho_context" in profile_names

    default_app = _make_app(tmp_path, fixture_root, profile="default")
    default_names = {t.name for t in await default_app.list_tools()}
    assert "batho_context" not in default_names

    after = _snapshot(fixture_root)
    assert before == after
    assert context_module.TOOL_NAMES == ("batho_context",)


def test_tool_names_contract():
    assert context_module.TOOL_NAMES == ("batho_context",)
