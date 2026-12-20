"""Tests for the merged batho_communities tool (task-67 / MT-9)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp.profiles import PROFILE_TOOLS
from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.modules.graph.community_decisions import compute_member_digest
from batho.modules.storage.arrow_bundle.schemas import (
    ALL_SCHEMAS,
    BUNDLE_SCHEMA_VERSION,
)
from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

A1 = "ent|pkg/alpha.py::a1"
A2 = "ent|pkg/alpha.py::a2"
A3 = "ent|pkg/alpha.py::a3"
B1 = "ent|pkg/beta.py::b1"
B2 = "ent|pkg/beta.py::b2"
G1 = "ent|pkg/gamma.py::g1"
D1 = "ent|pkg/delta.py::d1"
D2 = "ent|pkg/delta.py::d2"
D3 = "ent|pkg/delta.py::d3"
D4 = "ent|pkg/delta.py::d4"

FILE_ALPHA = 1
FILE_BETA = 2
FILE_GAMMA = 3
FILE_DELTA = 4

DETAIL_FIELDS = (
    "community_id",
    "name",
    "entity_count",
    "file_count",
    "top_entities",
    "description",
    "file_paths",
    "is_singleton",
    "absorbed_into",
    "heuristic_label",
    "parent_id",
    "level",
    "llm_label",
    "label_source",
    "label_input_hash",
    "label_model",
    "member_digest",
)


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
    start_line: int,
    end_line: int | None = None,
    entity_type: str = "FUNCTION",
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
        "is_exported": False,
        "fqn": None,
        "metadata_json": None,
    }


def _community_row(
    community_id: int,
    name: str,
    *,
    members: list[str],
    file_paths: list[str],
    entity_count: int | None = None,
    file_count: int | None = None,
    top_entities: list[str] | None = None,
    description: str | None = None,
    is_singleton: bool = False,
    absorbed_into: int | None = None,
    heuristic_label: str | None = None,
    parent_id: int | None = None,
    level: int | None = 0,
    llm_label: str | None = None,
    label_source: str | None = None,
    label_input_hash: str | None = None,
    label_model: str | None = None,
) -> dict[str, Any]:
    return {
        "community_id": community_id,
        "name": name,
        "entity_count": entity_count if entity_count is not None else len(members),
        "file_count": file_count if file_count is not None else len(file_paths),
        "top_entities": top_entities,
        "description": description,
        "file_paths": file_paths,
        "member_entity_ids": members,
        "is_singleton": is_singleton,
        "absorbed_into": absorbed_into,
        "heuristic_label": heuristic_label,
        "parent_id": parent_id,
        "level": level,
        "llm_label": llm_label,
        "label_source": label_source,
        "label_input_hash": label_input_hash,
        "label_model": label_model,
    }


def _write_artifact(
    tmp_path: Path,
    *,
    include_review_bundle: bool = True,
    generation: int = 7,
) -> Path:
    root = tmp_path / "repo"
    artifact = root / ".batho" / "artifact"
    artifact.mkdir(parents=True, exist_ok=True)
    files = {
        FILE_ALPHA: "pkg/alpha.py",
        FILE_BETA: "pkg/beta.py",
        FILE_GAMMA: "pkg/gamma.py",
        FILE_DELTA: "pkg/delta.py",
    }
    entities = [
        _ent(FILE_ALPHA, A1, "a1", start_line=1, end_line=3),
        _ent(FILE_ALPHA, A2, "a2", start_line=5, end_line=7),
        _ent(FILE_ALPHA, A3, "a3", start_line=9, end_line=11),
        _ent(FILE_BETA, B1, "b1", start_line=1, end_line=4),
        _ent(FILE_BETA, B2, "b2", start_line=6, end_line=9),
        _ent(FILE_GAMMA, G1, "g1", start_line=1, end_line=2),
        _ent(FILE_DELTA, D1, "d1", start_line=1, end_line=2),
        _ent(FILE_DELTA, D2, "d2", start_line=3, end_line=4),
        _ent(FILE_DELTA, D3, "d3", start_line=5, end_line=6),
        _ent(FILE_DELTA, D4, "d4", start_line=7, end_line=8),
    ]
    communities = [
        _community_row(
            1,
            "Alpha",
            members=[A1, A2, A3],
            file_paths=[str(root / "pkg" / "alpha.py")],
            top_entities=["a1", "a2", "a3"],
            description="Alpha description",
            heuristic_label="Alpha H",
            llm_label="Applied Alpha",
            label_source="agent:test",
            label_input_hash="hash-alpha",
            label_model="model-x",
            level=0,
        ),
        _community_row(
            2,
            "Beta",
            members=[B1, B2],
            file_paths=[str(root / "pkg" / "beta.py")],
            top_entities=["b1", "b2"],
            heuristic_label="Beta H",
            level=0,
        ),
        _community_row(
            3,
            "Gamma Absorbed",
            members=[G1],
            file_paths=[str(root / "pkg" / "gamma.py")],
            heuristic_label="Gamma H",
            absorbed_into=1,
            level=0,
        ),
        _community_row(
            4,
            "Delta",
            members=[D1, D2, D3, D4],
            file_paths=[str(root / "pkg" / "delta.py")],
            top_entities=["d1", "d2", "d3", "d4"],
            heuristic_label="Delta H",
            level=0,
        ),
    ]
    write_simple_ipc(
        [_file_row(fid, path) for fid, path in sorted(files.items())],
        ALL_SCHEMAS["file_tracking"],
        artifact / "file_tracking.v1.ipc",
    )
    write_simple_ipc(
        entities, ALL_SCHEMAS["agent_views"], artifact / "agent_views.v1.ipc"
    )
    write_simple_ipc([], ALL_SCHEMAS["rels_views"], artifact / "rels_views.v1.ipc")
    write_simple_ipc(
        communities, ALL_SCHEMAS["communities"], artifact / "communities.ipc"
    )
    write_simple_ipc([], ALL_SCHEMAS["runs"], artifact / "runs.v1.ipc")
    manifest = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "generation": generation,
        "active_files": {
            "file_tracking": "file_tracking.v1.ipc",
            "agent_views": "agent_views.v1.ipc",
            "rels_views": "rels_views.v1.ipc",
            "communities": "communities.ipc",
            "runs": "runs.v1.ipc",
        },
        "last_run_uuid": None,
        "updated_at": "2026-12-19T00:00:00+00:00",
    }
    (artifact / "meta.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    if include_review_bundle:
        review = root / ".batho" / "review"
        review.mkdir(parents=True, exist_ok=True)
        cards = [
            {
                "community_id": 1,
                "heuristic_label": "Alpha H",
                "level": 0,
                "parent_label": None,
                "entity_count": 3,
                "file_count": 1,
                "member_digest": "bundle-digest-alpha",
                "derived": False,
            },
            {
                "community_id": 2,
                "heuristic_label": "Beta H",
                "level": 0,
                "parent_label": None,
                "entity_count": 2,
                "file_count": 1,
                "derived": False,
            },
            {
                "community_id": 4,
                "heuristic_label": "Delta H",
                "level": 0,
                "parent_label": None,
                "entity_count": 4,
                "file_count": 1,
                "member_digest": "bundle-digest-delta",
                "derived": False,
            },
        ]
        (review / "communities.jsonl").write_text(
            "\n".join(json.dumps(card, sort_keys=True) for card in cards) + "\n",
            encoding="utf-8",
        )
        candidates = [
            {"kind": "tiny_community", "community_id": 2, "entity_count": 2},
            {
                "kind": "name_affinity_pair",
                "a": 1,
                "b": 2,
                "shared_affix": "a",
                "names": ["Alpha", "Beta"],
            },
        ]
        (review / "candidates.jsonl").write_text(
            "\n".join(
                json.dumps(candidate, sort_keys=True) for candidate in candidates
            )
            + "\n",
            encoding="utf-8",
        )
        (review / "stats.json").write_text(
            json.dumps({"bundle_hash": "bundle-hash-abc"}), encoding="utf-8"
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


async def _call(app: Any, **kwargs: Any):
    payload: dict[str, Any] = {"repo": "sample"}
    payload.update(kwargs)
    return await app.call_tool("batho_communities", payload)


@pytest.fixture
def communities_repo(tmp_path: Path) -> Path:
    return _write_artifact(tmp_path)


@pytest.fixture
def communities_repo_no_bundle(tmp_path: Path) -> Path:
    return _write_artifact(tmp_path, include_review_bundle=False)


@pytest.mark.asyncio
async def test_detail_fields_provenance_digest_and_labels(
    tmp_path: Path, communities_repo: Path
):
    decisions_dir = communities_repo / ".batho" / "agent" / "decisions"
    decisions_dir.mkdir(parents=True, exist_ok=True)
    (decisions_dir / "decisions.json").write_text(
        json.dumps(
            {
                "schema": "batho.community_decisions.v2",
                "entries": [
                    {
                        "op": "label",
                        "community_id": 2,
                        "name": "UNMERGED DECISION LABEL",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    app = _make_app(tmp_path, communities_repo)
    res = await _call(
        app, detail="detail", community_ids=[2, 1], include_absorbed=False
    )
    assert not res.is_error, res.content
    payload = res.structured_content
    assert payload["artifact_generation"] == 7
    assert payload["meta"]["artifact_generation"] == 7
    assert payload["meta"]["repo"] == "sample"
    assert payload["meta"]["detail"] == "detail"
    assert payload["meta"]["section"] == "detail"
    assert [row["community_id"] for row in payload["communities"]] == [1, 2]
    assert payload["total"] == 2
    row1, row2 = payload["communities"]
    for field in DETAIL_FIELDS:
        assert field in row1
        assert field in row2
    assert "member_entity_ids" not in row1
    assert "member_entity_ids" not in row2
    assert row1["label"] == "Applied Alpha"
    assert row1["heuristic_label"] == "Alpha H"
    assert row1["llm_label"] == "Applied Alpha"
    assert row1["label_source"] == "agent:test"
    assert row1["label_model"] == "model-x"
    assert row1["label_input_hash"] == "hash-alpha"
    assert row1["parent_id"] is None
    assert row1["level"] == 0
    assert row1["absorbed_into"] is None
    assert row1["is_singleton"] is False
    assert row1["top_entities"] == ["a1", "a2", "a3"]
    assert row1["description"] == "Alpha description"
    assert row1["member_digest"] == "bundle-digest-alpha"
    assert row2["label"] == "Beta H"
    assert row2["member_digest"] == compute_member_digest([B1, B2])
    dumped = json.dumps(payload, sort_keys=True)
    assert "UNMERGED DECISION LABEL" not in dumped
    assert payload["citations"]
    assert any(
        citation["entity_id"] == A1
        and citation["file"] == "pkg/alpha.py"
        and citation["start_line"] == 1
        and citation["end_line"] == 3
        for citation in payload["citations"]
    )


@pytest.mark.asyncio
async def test_detail_pagination_and_include_absorbed(
    tmp_path: Path, communities_repo: Path
):
    app = _make_app(tmp_path, communities_repo)
    first = await _call(app, detail="detail", limit=1, offset=0)
    assert not first.is_error
    p1 = first.structured_content
    assert [row["community_id"] for row in p1["communities"]] == [1]
    assert p1["total"] == 3
    assert p1["meta"]["pagination"] == {
        "limit": 1,
        "offset": 0,
        "total": 3,
        "next_offset": 1,
        "truncated": True,
    }
    second = await _call(app, detail="detail", limit=1, offset=1)
    p2 = second.structured_content
    assert [row["community_id"] for row in p2["communities"]] == [2]
    assert p2["meta"]["pagination"]["next_offset"] == 2

    absorbed = await _call(app, detail="detail", include_absorbed=True)
    assert not absorbed.is_error
    ids = [row["community_id"] for row in absorbed.structured_content["communities"]]
    assert ids == [1, 2, 3, 4]
    by_id = {
        row["community_id"]: row
        for row in absorbed.structured_content["communities"]
    }
    assert by_id[3]["absorbed_into"] == 1


@pytest.mark.asyncio
async def test_members_requires_ids_and_per_community_pagination(
    tmp_path: Path, communities_repo: Path
):
    app = _make_app(tmp_path, communities_repo)
    missing = await _call(app, detail="members")
    assert missing.is_error
    assert missing.structured_content["error_type"] == "client_error"
    assert "community_ids" in missing.structured_content["message"]
    empty = await _call(app, detail="members", community_ids=[])
    assert empty.is_error
    assert empty.structured_content["error_type"] == "client_error"

    res = await _call(
        app,
        detail="members",
        community_ids=[2, 1],
        limit=1,
        offset=1,
    )
    assert not res.is_error, res.content
    payload = res.structured_content
    entries = payload["members"]
    assert [entry["community_id"] for entry in entries] == [1, 2]
    assert payload["total"] == 2
    assert payload["truncated"] is True
    first, second = entries
    assert first["member_count"] == 3
    assert first["member_total"] == 3
    assert first["members"] == [A2]
    assert first["pagination"] == {
        "limit": 1,
        "offset": 1,
        "total": 3,
        "next_offset": 2,
        "truncated": True,
    }
    assert second["member_count"] == 2
    assert second["member_total"] == 2
    assert second["members"] == [B2]
    assert second["pagination"] == {
        "limit": 1,
        "offset": 1,
        "total": 2,
        "next_offset": None,
        "truncated": False,
    }
    assert payload["meta"]["pagination"]["total"] == 2
    assert {c["entity_id"] for c in payload["citations"]} == {A2, B2}

    tail = await _call(
        app, detail="members", community_ids=[1], limit=2, offset=2
    )
    assert not tail.is_error
    tail_entry = tail.structured_content["members"][0]
    assert tail_entry["members"] == [A3]
    assert tail_entry["pagination"]["next_offset"] is None
    assert tail_entry["pagination"]["truncated"] is False


@pytest.mark.asyncio
async def test_summary_parity_with_legacy_get_communities(
    tmp_path: Path, communities_repo: Path
):
    app = _make_app(tmp_path, communities_repo)
    parity_app = _make_app(tmp_path, communities_repo, profile="all")
    legacy = await parity_app.call_tool("get_communities", {"repo": "sample"})
    assert not legacy.is_error, legacy.content
    merged = await _call(app)
    assert not merged.is_error, merged.content
    legacy_sc = legacy.structured_content
    merged_sc = merged.structured_content
    assert merged_sc["communities"] == legacy_sc["communities"]
    for key in (
        "total",
        "bundle_hash",
        "config",
        "candidate_counts",
        "candidates_available",
    ):
        assert merged_sc[key] == legacy_sc[key]
    assert merged_sc["artifact_generation"] == 7
    assert merged_sc["meta"]["artifact_generation"] == 7
    for key in ("repo", "resolved_via", "total_live", "detail", "section", "pagination"):
        assert merged_sc["meta"][key] == legacy_sc["meta"][key]
    assert merged_sc["bundle_hash"] == "bundle-hash-abc"
    assert merged_sc["candidate_counts"] == {
        "tiny_community": 1,
        "name_affinity_pair": 1,
    }

    paged = await _call(app, detail="summary", limit=1, offset=1)
    assert not paged.is_error
    assert len(paged.structured_content["communities"]) == 1
    assert paged.structured_content["total"] == 3
    assert paged.structured_content["meta"]["pagination"] == {
        "limit": 1,
        "offset": 1,
        "total": 3,
        "next_offset": 2,
        "truncated": True,
    }


@pytest.mark.asyncio
async def test_cards_and_candidates_from_review_bundle(
    tmp_path: Path, communities_repo: Path
):
    app = _make_app(tmp_path, communities_repo)
    cards = await _call(app, detail="cards")
    assert not cards.is_error, cards.content
    card_sc = cards.structured_content
    assert card_sc["cards_source"] == "bundle"
    assert [card["community_id"] for card in card_sc["cards"]] == [1, 2, 4]
    assert card_sc["cards"][0]["member_digest"] == "bundle-digest-alpha"
    assert card_sc["total"] == 3
    assert card_sc["truncated"] is False

    filtered = await _call(app, detail="cards", community_ids=[2])
    assert [c["community_id"] for c in filtered.structured_content["cards"]] == [2]

    paged_cards = await _call(app, detail="cards", limit=1, offset=1)
    assert [c["community_id"] for c in paged_cards.structured_content["cards"]] == [2]
    assert paged_cards.structured_content["total"] == 3
    assert paged_cards.structured_content["meta"]["pagination"] == {
        "limit": 1,
        "offset": 1,
        "total": 3,
        "next_offset": 2,
        "truncated": True,
    }
    assert paged_cards.structured_content["truncated"] is True

    candidates = await _call(app, detail="candidates")
    assert not candidates.is_error, candidates.content
    cand_sc = candidates.structured_content
    assert cand_sc["candidates_source"] == "bundle"
    assert cand_sc["candidates_available"] is True
    assert [c["kind"] for c in cand_sc["candidates"]] == [
        "tiny_community",
        "name_affinity_pair",
    ]
    assert cand_sc["total"] == 2

    paged_candidates = await _call(
        app, detail="candidates", limit=1, offset=1
    )
    paged_sc = paged_candidates.structured_content
    assert [c["kind"] for c in paged_sc["candidates"]] == ["name_affinity_pair"]
    assert paged_sc["total"] == 2
    assert paged_sc["truncated"] is False
    assert paged_sc["meta"]["pagination"]["next_offset"] is None

    start_candidates = await _call(app, detail="candidates", limit=1, offset=0)
    start_sc = start_candidates.structured_content
    assert start_sc["truncated"] is True
    assert start_sc["meta"]["pagination"]["next_offset"] == 1
    assert {c["entity_id"] for c in paged_sc["citations"]} >= {A1, A2, A3, B1, B2}


@pytest.mark.asyncio
async def test_missing_bundle_falls_back_to_derived_cards_and_candidates(
    tmp_path: Path, communities_repo_no_bundle: Path
):
    app = _make_app(tmp_path, communities_repo_no_bundle)
    cards = await _call(app, detail="cards")
    assert not cards.is_error, cards.content
    card_sc = cards.structured_content
    assert card_sc["cards_source"] == "derived"
    assert card_sc["cards"]
    assert all(card.get("derived") is True for card in card_sc["cards"])
    assert {card["community_id"] for card in card_sc["cards"]} == {1, 2, 4}
    by_id = {card["community_id"]: card for card in card_sc["cards"]}
    assert by_id[1]["member_digest"] == compute_member_digest([A1, A2, A3])
    assert by_id[1]["dominant_dirs"] == ["/pkg"]

    candidates = await _call(app, detail="candidates")
    assert not candidates.is_error, candidates.content
    cand_sc = candidates.structured_content
    assert cand_sc["candidates_source"] == "derived"
    assert cand_sc["candidates_available"] is True
    kinds = {candidate["kind"] for candidate in cand_sc["candidates"]}
    assert "tiny_community" in kinds
    assert any(
        candidate.get("community_id") == 2
        and candidate.get("kind") == "tiny_community"
        for candidate in cand_sc["candidates"]
    )

    summary = await _call(app)
    assert not summary.is_error, summary.content
    assert summary.structured_content["candidates_available"] is False
    detail = await _call(app, detail="detail", community_ids=[1])
    assert not detail.is_error
    assert detail.structured_content["communities"][0]["member_digest"] == (
        compute_member_digest([A1, A2, A3])
    )


@pytest.mark.asyncio
async def test_invalid_ids_caps_and_parameter_errors(
    tmp_path: Path, communities_repo: Path
):
    app = _make_app(tmp_path, communities_repo)
    unknown = await _call(app, detail="detail", community_ids=[999])
    assert unknown.is_error
    assert unknown.structured_content["error_type"] == "client_error"
    assert "Unknown community ids" in unknown.structured_content["message"]
    assert "include_absorbed" in unknown.structured_content["hint"]

    absorbed = await _call(app, detail="detail", community_ids=[3])
    assert absorbed.is_error
    assert absorbed.structured_content["error_type"] == "client_error"
    assert "Unknown community ids" in absorbed.structured_content["message"]

    too_many = await _call(
        app, detail="detail", community_ids=list(range(101))
    )
    assert too_many.is_error
    assert too_many.structured_content["error_type"] == "client_error"
    assert "community_ids" in too_many.structured_content["message"]
    assert "100" in too_many.structured_content["message"]

    bad_detail = await _call(app, detail="bogus")
    assert bad_detail.is_error
    assert bad_detail.structured_content["error_type"] == "client_error"

    bad_format = await _call(app, response_format="verbose")
    assert bad_format.is_error
    assert bad_format.structured_content["error_type"] == "client_error"

    bad_limit = await _call(app, detail="detail", limit=0)
    assert bad_limit.is_error
    assert bad_limit.structured_content["error_type"] == "client_error"

    bad_offset = await _call(app, detail="detail", offset=-1)
    assert bad_offset.is_error
    assert bad_offset.structured_content["error_type"] == "client_error"

    bad_tokens = await _call(app, max_tokens=0)
    assert bad_tokens.is_error
    assert bad_tokens.structured_content["error_type"] == "client_error"

    capped = await _call(app, detail="detail", limit=5000)
    assert not capped.is_error
    assert capped.structured_content["meta"]["pagination"]["limit"] == 1000


@pytest.mark.asyncio
async def test_determinism_schema_no_writes_and_profile_registration(
    tmp_path: Path, communities_repo: Path
):
    assert "batho_communities" in PROFILE_TOOLS["harness"]
    assert "batho_communities" in PROFILE_TOOLS["harness-apply"]
    assert "batho_communities" in PROFILE_TOOLS["all"]
    assert "batho_communities" not in PROFILE_TOOLS["default"]

    harness = _make_app(tmp_path, communities_repo, profile="harness")
    tools = await harness.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_communities" in tool_map
    tool = tool_map["batho_communities"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.title != "batho_communities"
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.openWorldHint is False
    assert tool.annotations.idempotentHint is True
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    assert tool.output_schema["x-batho-schema-version"] == 1
    Draft202012Validator.check_schema(tool.output_schema)
    input_props = tool.parameters["properties"]
    for key in (
        "repo",
        "detail",
        "community_ids",
        "include_absorbed",
        "limit",
        "offset",
        "response_format",
        "max_tokens",
    ):
        assert key in input_props

    validator = Draft202012Validator(tool.output_schema)
    before = _snapshot(communities_repo)
    args_list = [
        {},
        {"detail": "detail", "community_ids": [1, 2]},
        {"detail": "cards"},
        {"detail": "candidates"},
        {"detail": "members", "community_ids": [1], "limit": 1, "offset": 1},
    ]
    for args in args_list:
        first = await _call(harness, **args)
        assert not first.is_error, first.content
        errors = sorted(
            validator.iter_errors(first.structured_content),
            key=lambda e: list(e.path),
        )
        assert not errors, "\n".join(
            f"{list(e.path)}: {e.message}" for e in errors
        )
        second = await _call(harness, **args)
        assert not second.is_error
        assert second.structured_content == first.structured_content
        assert second.content[0].text == first.content[0].text
        assert json.dumps(
            second.structured_content, sort_keys=True, ensure_ascii=False
        ) == json.dumps(
            first.structured_content, sort_keys=True, ensure_ascii=False
        )
    after = _snapshot(communities_repo)
    assert after == before

    for profile in ("harness-apply", "all"):
        app = _make_app(tmp_path, communities_repo, profile=profile)
        names = {t.name for t in await app.list_tools()}
        assert "batho_communities" in names

    default_app = _make_app(tmp_path, communities_repo, profile="default")
    default_names = {t.name for t in await default_app.list_tools()}
    assert "batho_communities" not in default_names

    error_res = await _call(harness, detail="bogus")
    assert error_res.is_error
    assert not list(validator.iter_errors(error_res.structured_content))

    copy_root = tmp_path / "repo-copy"
    shutil.copytree(communities_repo, copy_root)
    fresh = _make_app(tmp_path, copy_root, repo_name="sample-copy")
    res = await _call(fresh, repo="sample-copy", detail="detail", community_ids=[1])
    assert not res.is_error
    assert res.structured_content["communities"][0]["community_id"] == 1
