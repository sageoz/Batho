"""batho/mcp/merged/communities.py — MT-9 merged read-only communities tool.

Exposes summary, cards, candidates, members, and full-detail community views
with deterministic ordering, bounded pagination, provenance fields, and
review-bundle fallbacks. Labels come only from the communities table; nothing
is written to disk and no ``.batho/agent`` decisions are merged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp._support import (
    PAGINATION_SCHEMA,
    SCHEMA_CITATION,
    artifact_preflight_error,
    manifest_gen,
    pagination_block,
    resolve_repo_for_ctx,
    result_meta,
    safe_int,
    safe_table,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.graph_builder import estimate_tokens, truncate_to_budget
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.modules.graph.community_decisions import compute_member_digest
from batho.modules.storage.arrow_bundle.paths import review_dir
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.merged.communities")

TOOL_NAMES: tuple[str, ...] = ("batho_communities",)

DEFAULT_LIMIT: int = 200
MAX_LIMIT: int = 1000
MAX_COMMUNITY_IDS: int = 100
MAX_CITATIONS: int = 1000
DEFAULT_MIN_COMMUNITY_ENTITIES: int = 3
DEFAULT_MAX_CLUSTER_SIZE: int = 50

ALLOWED_DETAILS: tuple[str, ...] = (
    "summary",
    "cards",
    "candidates",
    "members",
    "detail",
)
VALID_RESPONSE_FORMATS: tuple[str, ...] = ("concise", "detailed")

DETAIL_ROW_FIELDS: tuple[str, ...] = (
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
)

_SUMMARY_ROW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "label": {"type": ["string", "null"]},
        "level": {"type": ["integer", "null"]},
        "parent": {"type": ["string", "null"]},
        "entity_count": {"type": "integer"},
        "file_count": {"type": "integer"},
        "dominant_dirs": {"type": "array", "items": {"type": "string"}},
        "member_digest": {"type": "string"},
    },
    "required": [
        "community_id",
        "entity_count",
        "file_count",
        "dominant_dirs",
        "member_digest",
    ],
    "additionalProperties": True,
}

_DETAIL_ROW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "name": {"type": ["string", "null"]},
        "entity_count": {"type": "integer"},
        "file_count": {"type": "integer"},
        "top_entities": {
            "type": ["array", "null"],
            "items": {"type": "string"},
        },
        "description": {"type": ["string", "null"]},
        "file_paths": {
            "type": ["array", "null"],
            "items": {"type": "string"},
        },
        "is_singleton": {"type": "boolean"},
        "absorbed_into": {"type": ["integer", "null"]},
        "heuristic_label": {"type": ["string", "null"]},
        "parent_id": {"type": ["integer", "null"]},
        "level": {"type": ["integer", "null"]},
        "llm_label": {"type": ["string", "null"]},
        "label_source": {"type": ["string", "null"]},
        "label_input_hash": {"type": ["string", "null"]},
        "label_model": {"type": ["string", "null"]},
        "label": {"type": ["string", "null"]},
        "member_digest": {"type": "string"},
    },
    "required": ["community_id", "member_digest"],
    "additionalProperties": True,
}

_MEMBER_ENTRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "members": {"type": "array", "items": {"type": "string"}},
        "member_total": {"type": "integer"},
        "pagination": PAGINATION_SCHEMA,
    },
    "required": [
        "community_id",
        "members",
        "member_total",
        "pagination",
    ],
    "additionalProperties": True,
}




_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
        "total_live": {"type": "integer"},
        "detail": {"type": "string"},
        "section": {"type": "string"},
        "response_truncated": {"type": "boolean"},
        "pagination": PAGINATION_SCHEMA,
    },
    "required": ["repo", "resolved_via", "artifact_generation", "pagination"],
    "additionalProperties": True,
}


SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "artifact_generation": {"type": "integer"},
        "communities": {
            "type": "array",
            "items": {
                "anyOf": [_SUMMARY_ROW_SCHEMA, _DETAIL_ROW_SCHEMA],
            },
        },
        "rows": {"type": "array", "items": _DETAIL_ROW_SCHEMA},
        "cards": {"type": "array", "items": {"type": "object"}},
        "cards_source": {"type": "string"},
        "candidates": {"type": "array", "items": {"type": "object"}},
        "members": {
            "type": "array",
            "items": _MEMBER_ENTRY_SCHEMA,
        },
        "citations": {"type": "array", "items": SCHEMA_CITATION},
        "total": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "bundle_hash": {"type": ["string", "null"]},
        "config": {"type": "object"},
        "candidate_counts": {"type": "object"},
        "candidates_available": {"type": "boolean"},
        "candidates_source": {"type": "string"},
        "meta": _META_SCHEMA,
    },
    "required": ["artifact_generation", "meta"],
    "additionalProperties": True,
}








def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _community_id(row: dict[str, Any]) -> int:
    return safe_int(row.get("community_id"), 0)


def _parent_label(row: dict[str, Any], by_id: dict[int, dict[str, Any]]) -> str | None:
    pid = row.get("parent_id")
    if pid is None:
        return None
    parent = by_id.get(safe_int(pid))
    if not parent:
        return None
    return parent.get("llm_label") or parent.get("heuristic_label")


def _dominant_dirs(row: dict[str, Any], root: Path, top: int = 3) -> list[str]:
    counts: dict[str, int] = {}
    root_str = str(root)
    for fp in row.get("file_paths") or []:
        normalized = str(fp).replace("\\", "/")
        d = normalized.rsplit("/", 1)[0]
        if d.startswith(root_str):
            d = d[len(root_str):] or "/"
        counts[d] = counts.get(d, 0) + 1
    return [d for d, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]]


def _bundle_file(root: Path, name: str) -> list[dict[str, Any]] | None:
    path = review_dir(root) / name
    if not path.is_file():
        return None
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                item = json.loads(line)
                if isinstance(item, dict):
                    out.append(item)
    except (OSError, ValueError):
        return None
    return out or None


def _digest_map(root: Path) -> dict[int, str]:
    cards = _bundle_file(root, "communities.jsonl")
    if not cards:
        return {}
    out: dict[int, str] = {}
    for card in cards:
        cid = card.get("community_id")
        digest = card.get("member_digest")
        if cid is None or not isinstance(digest, str) or not digest:
            continue
        out[safe_int(cid)] = digest
    return out


def _member_digest(
    row: dict[str, Any],
    bundle_digests: dict[int, str],
) -> str:
    cid = _community_id(row)
    digest = bundle_digests.get(cid)
    if digest:
        return digest
    members = row.get("member_entity_ids") or []
    return compute_member_digest(list(members))


def _community_config(root: Path) -> dict[str, Any]:
    try:
        from batho.core.config.loader import get_config_with_root

        cfg = get_config_with_root(root)
        cd = cfg.get("community_detection") or {}
        if hasattr(cd, "model_dump"):
            cd = cd.model_dump()
        if isinstance(cd, dict):
            return cd
    except Exception as exc:
        LOGGER.debug(
            "communities_config_read_failed",
            error_type=type(exc).__name__,
        )
    return {}


def _config_echo(root: Path) -> dict[str, Any]:
    cd = _community_config(root)
    return {
        "algorithm": cd.get("algorithm"),
        "seed": cd.get("seed"),
        "max_cluster_size": cd.get("max_cluster_size"),
        "min_community_entities": cd.get("min_community_entities"),
        "domain_grouping": cd.get("domain_grouping"),
    }


def _bundle_hash(reader: Any, root: Path) -> str | None:
    bundle_hash = None
    try:
        runs = reader.get_all_runs()
    except Exception as exc:
        LOGGER.debug(
            "communities_runs_read_failed",
            error_type=type(exc).__name__,
        )
        runs = []
    if runs:
        try:
            cr_row = reader.get_run_artifacts(runs[-1].get("run_uuid") or "") or {}
            cr_raw = cr_row.get("community_review_json")
            cr = json.loads(cr_raw) if cr_raw else None
        except (ValueError, TypeError):
            cr = None
        except Exception as exc:
            LOGGER.debug(
                "communities_run_artifacts_read_failed",
                error_type=type(exc).__name__,
            )
            cr = None
        bundle_hash = (cr or {}).get("bundle_hash")
    if not bundle_hash:
        stats_path = review_dir(root) / "stats.json"
        if stats_path.is_file():
            try:
                stats = json.loads(stats_path.read_text(encoding="utf-8"))
                bundle_hash = stats.get("bundle_hash")
            except (OSError, ValueError):
                bundle_hash = None
    return bundle_hash


def _file_paths_by_id(reader: Any) -> dict[int, str]:
    tracking: dict[str, Any] = {}
    try:
        tracking = reader.get_all_file_tracking() or {}
    except Exception as exc:
        LOGGER.debug(
            "communities_file_tracking_read_failed",
            error_type=type(exc).__name__,
        )
        tracking = {}
    out: dict[int, str] = {}
    for file_path, row in tracking.items():
        if not isinstance(row, dict):
            continue
        try:
            file_id = int(row.get("file_id", -1))
        except (TypeError, ValueError):
            continue
        out[file_id] = str(file_path).replace("\\", "/")
    if out:
        return out
    table = safe_table(reader, "file_tracking")
    if table.num_rows == 0 or "file_path" not in table.schema.names:
        return {}
    try:
        for row in table.to_pylist():
            if not isinstance(row, dict):
                continue
            file_id = row.get("file_id")
            file_path = row.get("file_path")
            if file_id is None or file_path is None:
                continue
            try:
                out[int(file_id)] = str(file_path).replace("\\", "/")
            except (TypeError, ValueError):
                continue
    except Exception:
        return out
    return out


def _citations_for_member_ids(
    reader: Any,
    member_ids: list[str],
) -> tuple[list[dict[str, Any]], bool]:
    if not member_ids:
        return [], False
    unique_ids = sorted({str(member_id) for member_id in member_ids if member_id})
    table = safe_table(reader, "agent_views")
    if table.num_rows == 0 or "entity_id" not in table.schema.names:
        return [], False
    try:
        mask = pc.is_in(
            table.column("entity_id"),
            value_set=pa.array(unique_ids, type=pa.string()),
        )
        rows = table.filter(mask).to_pylist()
    except Exception as exc:
        LOGGER.debug(
            "communities_citation_lookup_failed",
            error_type=type(exc).__name__,
        )
        return [], False
    file_paths = _file_paths_by_id(reader)
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        entity_id = str(row.get("entity_id") or "")
        if not entity_id or entity_id in seen:
            continue
        seen.add(entity_id)
        file_path = file_paths.get(row.get("file_id", -1), "")
        citations.append(
            {
                "entity_id": entity_id,
                "file": file_path,
                "start_line": row.get("start_line"),
                "end_line": row.get("end_line"),
            }
        )
    citations.sort(
        key=lambda item: (
            str(item.get("file") or ""),
            item.get("start_line") is None,
            safe_int(item.get("start_line"), 0),
            item.get("end_line") is None,
            safe_int(item.get("end_line"), 0),
            str(item.get("entity_id") or ""),
        )
    )
    truncated = len(citations) > MAX_CITATIONS
    return citations[:MAX_CITATIONS], truncated


def _tok_guard(
    items: list[dict[str, Any]],
    max_tokens: int,
) -> tuple[list[dict[str, Any]], bool]:
    budget = max(1000, max_tokens)
    kept: list[dict[str, Any]] = []
    used = 0
    for item in items:
        cost = estimate_tokens(json.dumps(item, default=str))
        if kept and used + cost > budget:
            return kept, True
        kept.append(item)
        used += cost
    return kept, False


def _pagination_for(
    *,
    limit: int,
    offset: int,
    total: int,
    returned: int,
    legacy_default: bool = False,
) -> dict[str, Any]:
    effective_limit = limit
    if (
        legacy_default
        and limit == DEFAULT_LIMIT
        and offset == 0
        and returned == total
    ):
        effective_limit = total
    return pagination_block(
        limit=effective_limit,
        offset=offset,
        total=total,
        returned=returned,
    )


def _validate_community_ids(
    community_ids: Any,
    by_id: dict[int, dict[str, Any]],
) -> tuple[list[int] | None, str | None]:
    if community_ids is None:
        return None, None
    if not isinstance(community_ids, (list, tuple)):
        return None, "Parameter 'community_ids' must be a list of integer ids."
    if len(community_ids) > MAX_COMMUNITY_IDS:
        return None, (
            f"Parameter 'community_ids' exceeds cap of {MAX_COMMUNITY_IDS} "
            f"({len(community_ids)} supplied)."
        )
    parsed: list[int] = []
    for raw in community_ids:
        if isinstance(raw, bool) or not isinstance(raw, int):
            return None, "Parameter 'community_ids' must contain only integers."
        parsed.append(raw)
    if parsed:
        unknown = sorted({cid for cid in parsed if cid not in by_id})
        if unknown:
            valid = sorted(by_id)
            if valid:
                hint = (
                    f"Valid ids are 0..{max(valid)} (live rows; pass "
                    "include_absorbed=true for absorbed ones)."
                )
            else:
                hint = (
                    "No live communities are available; pass "
                    "include_absorbed=true to include absorbed rows."
                )
            return None, (
                f"Unknown community ids: {unknown}. {hint}"
            )
    return parsed, None


def _derive_cards(
    rows: list[dict[str, Any]],
    by_id: dict[int, dict[str, Any]],
    root: Path,
    community_ids: list[int] | None,
) -> list[dict[str, Any]]:
    wanted = set(community_ids) if community_ids else None
    cards: list[dict[str, Any]] = []
    for row in rows:
        cid = _community_id(row)
        if wanted is not None and cid not in wanted:
            continue
        cards.append(
            {
                "community_id": cid,
                "heuristic_label": row.get("heuristic_label"),
                "level": row.get("level"),
                "parent_label": _parent_label(row, by_id),
                "entity_count": safe_int(row.get("entity_count"), 0),
                "file_count": safe_int(row.get("file_count"), 0),
                "dominant_dirs": _dominant_dirs(row, root, top=6),
                "file_names": [
                    str(fp).rsplit("/", 1)[-1]
                    for fp in (row.get("file_paths") or [])[:10]
                ],
                "top_entities": [
                    {"name": name, "type": None}
                    for name in (row.get("top_entities") or [])[:12]
                ],
                "edge_profile": None,
                "member_digest": compute_member_digest(
                    list(row.get("member_entity_ids") or [])
                ),
                "derived": True,
            }
        )
    return cards


def _load_cards(
    root: Path,
    rows: list[dict[str, Any]],
    by_id: dict[int, dict[str, Any]],
    community_ids: list[int] | None,
) -> tuple[list[dict[str, Any]], str]:
    bundle_cards = _bundle_file(root, "communities.jsonl")
    if bundle_cards is not None:
        wanted = set(community_ids) if community_ids else None
        selected = [
            card
            for card in bundle_cards
            if wanted is None
            or safe_int(card.get("community_id"), -1) in wanted
        ]
        return selected, "bundle"
    return _derive_cards(rows, by_id, root, community_ids), "derived"


class _CandidateEntity:
    __slots__ = ("type",)

    def __init__(self, entity_type: str) -> None:
        self.type = entity_type


class _CandidateGraphView:
    __slots__ = ("entities", "_degrees")

    def __init__(
        self,
        entities: dict[str, _CandidateEntity],
        degrees: dict[str, int],
    ) -> None:
        self.entities = entities
        self._degrees = degrees

    def degree_by_endpoint(self, entity_id: str) -> int:
        return self._degrees.get(entity_id, 0)


def build_candidate_graph_view(
    reader: Any,
    rows: list[dict[str, Any]],
) -> Any:
    if reader is None:
        return None
    member_ids: set[str] = set()
    for row in rows:
        for member in row.get("member_entity_ids") or []:
            if member is not None:
                member_ids.add(str(member))
    entities: dict[str, _CandidateEntity] = {}
    degrees: dict[str, int] = {}
    try:
        agent_table = safe_table(reader, "agent_views")
        if (
            agent_table.num_rows > 0
            and {"entity_id", "entity_type"} <= set(agent_table.schema.names)
        ):
            ids = agent_table.column("entity_id")
            types = agent_table.column("entity_type").to_pylist()
            ids_list = ids.to_pylist()
            for eid, etype in zip(ids_list, types):
                if eid is None:
                    continue
                eid_str = str(eid)
                if member_ids and eid_str not in member_ids:
                    continue
                entities[eid_str] = _CandidateEntity(str(etype or ""))
        rels_table = safe_table(reader, "rels_views")
        if (
            rels_table.num_rows > 0
            and {"source_id", "target_id"} <= set(rels_table.schema.names)
        ):
            sources = rels_table.column("source_id").to_pylist()
            targets = rels_table.column("target_id").to_pylist()
            for sid, tid in zip(sources, targets):
                if sid is not None:
                    key = str(sid)
                    degrees[key] = degrees.get(key, 0) + 1
                if tid is not None:
                    key = str(tid)
                    degrees[key] = degrees.get(key, 0) + 1
    except Exception as exc:
        LOGGER.warning(
            "communities_candidate_graph_unavailable",
            error_type=type(exc).__name__,
        )
        return None
    return _CandidateGraphView(entities, degrees)


def _derive_candidates(
    rows: list[dict[str, Any]],
    root: Path,
    *,
    reader: Any = None,
) -> list[dict[str, Any]]:
    try:
        from batho.modules.graph.community_decisions import build_candidates
    except Exception as exc:
        LOGGER.warning(
            "communities_candidate_import_failed",
            error_type=type(exc).__name__,
        )
        return []
    cfg = _community_config(root)
    min_entities = safe_int(
        cfg.get("min_community_entities", DEFAULT_MIN_COMMUNITY_ENTITIES),
        DEFAULT_MIN_COMMUNITY_ENTITIES,
    )
    max_cluster = safe_int(
        cfg.get("max_cluster_size", DEFAULT_MAX_CLUSTER_SIZE),
        DEFAULT_MAX_CLUSTER_SIZE,
    )
    graph = build_candidate_graph_view(reader, rows)
    try:
        return list(
            build_candidates(
                rows,
                graph,
                min_community_entities=min_entities,
                max_cluster_size=max_cluster,
            )
        )
    except Exception as exc:
        LOGGER.warning(
            "communities_candidate_derivation_failed",
            error_type=type(exc).__name__,
        )
        return []


def _load_candidates(
    root: Path,
    rows: list[dict[str, Any]],
    *,
    reader: Any = None,
) -> tuple[list[dict[str, Any]], str]:
    bundle_candidates = _bundle_file(root, "candidates.jsonl")
    if bundle_candidates is not None:
        return bundle_candidates, "bundle"
    return _derive_candidates(rows, root, reader=reader), "derived"


def _detail_row(
    row: dict[str, Any],
    bundle_digests: dict[int, str],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field in DETAIL_ROW_FIELDS:
        out[field] = row.get(field)
    out["community_id"] = _community_id(row)
    out["entity_count"] = safe_int(row.get("entity_count"), 0)
    out["file_count"] = safe_int(row.get("file_count"), 0)
    out["is_singleton"] = bool(row.get("is_singleton", False))
    out["parent_id"] = _optional_int(row.get("parent_id"))
    out["absorbed_into"] = _optional_int(row.get("absorbed_into"))
    out["level"] = _optional_int(row.get("level"))
    out["label"] = (
        row.get("llm_label")
        or row.get("heuristic_label")
        or row.get("name")
    )
    out["member_digest"] = _member_digest(row, bundle_digests)
    return out


def _render_markdown(
    *,
    repo_name: str,
    detail: str,
    payload: dict[str, Any],
    response_format: str,
) -> str:
    limit = 12 if response_format == "concise" else None
    lines = [f"## Communities — {repo_name} ({detail})", ""]
    if detail == "summary":
        rows = payload.get("communities") or []
        shown = rows if limit is None else rows[:limit]
        for row in shown:
            lines.append(
                f"- #{row['community_id']} {row.get('label')} — "
                f"{row.get('entity_count', 0)} entities / "
                f"{row.get('file_count', 0)} files (L{row.get('level')})"
            )
        if limit is not None and len(rows) > len(shown):
            lines.append(f"- … {len(rows) - len(shown)} more")
        lines.append(
            f"- bundle: `{payload.get('bundle_hash') or '—'}` · "
            f"candidates: {payload.get('candidate_counts') or 'none'}"
        )
    elif detail == "detail":
        rows = payload.get("communities") or []
        shown = rows if limit is None else rows[:limit]
        for row in shown:
            lines.append(
                f"- #{row['community_id']} {row.get('label')} "
                f"(source={row.get('label_source') or '—'}, "
                f"model={row.get('label_model') or '—'}, "
                f"level={row.get('level')}, parent={row.get('parent_id')}) — "
                f"{row.get('entity_count', 0)} entities / "
                f"{row.get('file_count', 0)} files · digest {row.get('member_digest')}"
            )
        if limit is not None and len(rows) > len(shown):
            lines.append(f"- … {len(rows) - len(shown)} more")
    elif detail == "cards":
        cards = payload.get("cards") or []
        shown = cards if limit is None else cards[:limit]
        lines.append(
            f"- {len(shown)} of {payload.get('total', len(cards))} cards "
            f"(truncated: {payload.get('truncated', False)})"
        )
        for card in shown:
            lines.append(
                f"- #{card.get('community_id')} "
                f"{card.get('heuristic_label') or '—'} — "
                f"{card.get('entity_count', 0)} entities"
            )
    elif detail == "candidates":
        candidates = payload.get("candidates") or []
        shown = candidates if limit is None else candidates[:limit]
        lines.append(
            f"- {len(shown)} of {payload.get('total', len(candidates))} candidates "
            f"(source: {payload.get('candidates_source', 'bundle')})"
        )
        for candidate in shown:
            lines.append(
                f"- {candidate.get('kind')}: "
                f"{candidate.get('community_id', candidate.get('a'))}"
            )
    else:
        entries = payload.get("members") or []
        for entry in entries:
            slice_members = entry.get("members") or []
            lines.append(
                f"- #{entry['community_id']}: {len(slice_members)} of "
                f"{entry.get('member_total', 0)} members "
                f"(offset {entry.get('pagination', {}).get('offset', 0)})"
            )
            shown_members = (
                slice_members if limit is None else slice_members[:10]
            )
            for member_id in shown_members:
                lines.append(f"  - {member_id}")
            if limit is not None and len(slice_members) > len(shown_members):
                lines.append(
                    f"  - … {len(slice_members) - len(shown_members)} more"
                )
    return "\n".join(lines)


def register(app: FastMCP, ctx: Any) -> None:
    if "batho_communities" not in ctx.allowed_names:
        return

    registry = ctx.registry
    default_root = ctx.default_root

    @app.tool(
        title="Batho Communities",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_communities(
        repo: str | None = None,
        detail: str = "summary",
        community_ids: list[int] | None = None,
        include_absorbed: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        response_format: str = "concise",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Read community views: summary, cards, candidates, members, or full detail.

        USE in refinement and harness workflows for deterministic community
        worklists, evidence cards with member_digest anchors, merge/split
        candidates, paginated member lists, and full provenance rows
        (labels, label_source/model, parentage, absorption, digests).
        DO NOT USE for entity lookup (use batho_entity) or raw table reads
        (use read_artifact_table). Labels come only from the communities
        table; nothing is written.

        Args:
            repo: Registered repo name; omitted resolves via the artifact-aware ladder.
            detail: View: 'summary' (default), 'cards', 'candidates', 'members', or 'detail'.
            community_ids: Optional community-id filter (max 100). Required for detail='members'.
            include_absorbed: Include communities absorbed by merges (default false).
            limit: Page size (default 200, max 1000).
            offset: Zero-based offset (default 0).
            response_format: Markdown verbosity: 'concise' (default) or 'detailed'.
            max_tokens: Maximum tokens for markdown content. Default 25000.
        """
        if detail not in ALLOWED_DETAILS:
            return err(
                f"Unknown detail '{detail}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed details: {list(ALLOWED_DETAILS)}.",
            )
        if response_format not in VALID_RESPONSE_FORMATS:
            return err(
                f"Unknown response_format '{response_format}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed response formats: {list(VALID_RESPONSE_FORMATS)}.",
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return err(
                f"limit must be an integer between 1 and {MAX_LIMIT}.",
                error_type=CLIENT_ERROR,
                hint=f"Use limit={DEFAULT_LIMIT} (default, max {MAX_LIMIT}).",
            )
        limit = min(limit, MAX_LIMIT)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return err(
                "offset must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint="Use offset=0 for the first page.",
            )
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens < 1
        ):
            return err(
                "max_tokens must be a positive integer.",
                error_type=CLIENT_ERROR,
                hint="Use e.g. max_tokens=25000.",
            )
        if not isinstance(include_absorbed, bool):
            return err(
                "include_absorbed must be a boolean.",
                error_type=CLIENT_ERROR,
                hint="Use include_absorbed=true or false.",
            )
        if community_ids is not None:
            if not isinstance(community_ids, (list, tuple)):
                return err(
                    "Parameter 'community_ids' must be a list of integer ids.",
                    error_type=CLIENT_ERROR,
                    hint=f"Pass at most {MAX_COMMUNITY_IDS} integer community ids.",
                )
            if len(community_ids) > MAX_COMMUNITY_IDS:
                return err(
                    f"Parameter 'community_ids' exceeds cap of {MAX_COMMUNITY_IDS} "
                    f"({len(community_ids)} supplied).",
                    error_type=CLIENT_ERROR,
                    hint=(
                        f"Reduce 'community_ids' to at most {MAX_COMMUNITY_IDS} entries "
                        "or paginate with limit/offset."
                    ),
                )
            for raw in community_ids:
                if isinstance(raw, bool) or not isinstance(raw, int):
                    return err(
                        "Parameter 'community_ids' must contain only integers.",
                        error_type=CLIENT_ERROR,
                        hint="Pass community_ids as a list of integer ids.",
                    )
        if detail == "members" and not community_ids:
            return err(
                "detail='members' requires community_ids.",
                error_type=CLIENT_ERROR,
                hint="Pass the community ids to partition (never request all members at once).",
            )

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )

        entry = registry.get(repo_name) if registry else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err
        root = Path(entry.path).resolve() if entry is not None else Path(repo_name)

        table = safe_table(reader, "communities")
        if table.num_rows == 0:
            return err(
                "No communities found in the artifact.",
                error_type=EXTERNAL_ERROR,
                hint=(
                    "Run 'batho build --root <path>' first — communities are "
                    "detected at build time."
                ),
            )
        rows = table.to_pylist()
        if not include_absorbed:
            rows = [row for row in rows if row.get("absorbed_into") is None]
        rows.sort(
            key=lambda row: (
                -safe_int(row.get("entity_count"), 0),
                _community_id(row),
            )
        )
        by_id = {_community_id(row): row for row in rows}

        parsed_ids, ids_error = _validate_community_ids(community_ids, by_id)
        if ids_error is not None:
            return err(
                ids_error,
                error_type=CLIENT_ERROR,
                hint=(
                    "Pass live community ids (max 100) or include_absorbed=true "
                    "for absorbed rows."
                ),
            )

        generation = safe_int(manifest_gen(reader), 0)
        meta_base: dict[str, Any] = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": generation,
            "total_live": len(rows),
            "detail": detail,
            "section": detail,
        }

        if detail == "summary":
            bundle_digests = _digest_map(root)
            all_rows: list[dict[str, Any]] = []
            for row in rows:
                cid = _community_id(row)
                label = (
                    row.get("llm_label")
                    or row.get("heuristic_label")
                    or row.get("name")
                )
                all_rows.append(
                    {
                        "community_id": cid,
                        "label": label,
                        "level": row.get("level"),
                        "parent": _parent_label(row, by_id),
                        "entity_count": safe_int(row.get("entity_count"), 0),
                        "file_count": safe_int(row.get("file_count"), 0),
                        "dominant_dirs": _dominant_dirs(row, root),
                        "member_digest": _member_digest(row, bundle_digests),
                    }
                )
            page = all_rows[offset : offset + limit]
            pagination = _pagination_for(
                limit=limit,
                offset=offset,
                total=len(all_rows),
                returned=len(page),
                legacy_default=True,
            )
            candidate_files = _bundle_file(root, "candidates.jsonl")
            candidate_counts: dict[str, int] = {}
            for candidate in candidate_files or []:
                kind = str(candidate.get("kind", "?"))
                candidate_counts[kind] = candidate_counts.get(kind, 0) + 1
            page_member_ids: list[str] = []
            for summary_row in page:
                raw_row = by_id.get(summary_row["community_id"])
                if raw_row is not None:
                    page_member_ids.extend(
                        str(m) for m in (raw_row.get("member_entity_ids") or [])
                    )
            citations, citations_truncated = _citations_for_member_ids(
                reader, page_member_ids
            )
            structured: dict[str, Any] = {
                "artifact_generation": generation,
                "communities": page,
                "total": len(all_rows),
                "bundle_hash": _bundle_hash(reader, root),
                "config": _config_echo(root),
                "candidate_counts": candidate_counts,
                "candidates_available": candidate_files is not None,
                "citations": citations,
                "meta": {**meta_base, "pagination": pagination},
            }
            if citations_truncated:
                structured["meta"]["citations_truncated"] = True
        elif detail == "detail":
            bundle_digests = _digest_map(root)
            wanted = set(parsed_ids or [])
            matched = [
                row
                for row in rows
                if not wanted or _community_id(row) in wanted
            ]
            matched.sort(key=_community_id)
            page_rows = matched[offset : offset + limit]
            detail_rows = [
                _detail_row(row, bundle_digests) for row in page_rows
            ]
            page_member_ids: list[str] = []
            for row in page_rows:
                page_member_ids.extend(
                    str(m) for m in (row.get("member_entity_ids") or [])
                )
            citations, citations_truncated = _citations_for_member_ids(
                reader, page_member_ids
            )
            pagination = pagination_block(
                limit=limit,
                offset=offset,
                total=len(matched),
                returned=len(detail_rows),
            )
            structured = {
                "artifact_generation": generation,
                "communities": detail_rows,
                "rows": detail_rows,
                "total": len(matched),
                "citations": citations,
                "meta": {**meta_base, "pagination": pagination},
            }
            if citations_truncated:
                structured["meta"]["citations_truncated"] = True
        elif detail == "cards":
            selected, source = _load_cards(root, rows, by_id, parsed_ids)
            matched_total = len(selected)
            page = selected[offset : offset + limit]
            kept, token_truncated = _tok_guard(page, max_tokens)
            pagination = pagination_block(
                limit=limit,
                offset=offset,
                total=matched_total,
                returned=len(kept),
            )
            if (
                not token_truncated
                and limit == DEFAULT_LIMIT
                and offset == 0
                and len(kept) == matched_total
            ):
                pagination = pagination_block(
                    limit=matched_total,
                    offset=0,
                    total=matched_total,
                    returned=len(kept),
                )
            page_member_ids = []
            raw_by_id = {
                _community_id(row): row for row in rows
            }
            for card in kept:
                raw_row = raw_by_id.get(safe_int(card.get("community_id"), -1))
                if raw_row is not None:
                    page_member_ids.extend(
                        str(m) for m in (raw_row.get("member_entity_ids") or [])
                    )
            citations, citations_truncated = _citations_for_member_ids(
                reader, page_member_ids
            )
            structured = {
                "artifact_generation": generation,
                "cards": kept,
                "cards_source": source,
                "total": matched_total,
                "truncated": bool(pagination["truncated"]),
                "citations": citations,
                "meta": {
                    **meta_base,
                    "section": "cards",
                    "pagination": pagination,
                },
            }
            if citations_truncated:
                structured["meta"]["citations_truncated"] = True
        elif detail == "candidates":
            all_candidates, source = _load_candidates(
                root, rows, reader=reader
            )
            page = all_candidates[offset : offset + limit]
            pagination = _pagination_for(
                limit=limit,
                offset=offset,
                total=len(all_candidates),
                returned=len(page),
                legacy_default=True,
            )
            raw_by_id = {_community_id(row): row for row in rows}
            referenced_ids: set[int] = set()
            for candidate in page:
                for key in ("community_id", "a", "b"):
                    value = candidate.get(key)
                    if value is not None:
                        referenced_ids.add(safe_int(value, -1))
                for value in candidate.get("community_ids") or []:
                    referenced_ids.add(safe_int(value, -1))
            page_member_ids = []
            for cid in sorted(referenced_ids):
                raw_row = raw_by_id.get(cid)
                if raw_row is not None:
                    page_member_ids.extend(
                        str(m) for m in (raw_row.get("member_entity_ids") or [])
                    )
            citations, citations_truncated = _citations_for_member_ids(
                reader, page_member_ids
            )
            structured = {
                "artifact_generation": generation,
                "candidates": page,
                "total": len(all_candidates),
                "candidates_available": source == "bundle",
                "candidates_source": source,
                "truncated": bool(pagination["truncated"]),
                "citations": citations,
                "meta": {
                    **meta_base,
                    "section": "candidates",
                    "pagination": pagination,
                },
            }
            if citations_truncated:
                structured["meta"]["citations_truncated"] = True
        else:
            requested_ids = sorted(set(parsed_ids or []))
            member_entries: list[dict[str, Any]] = []
            page_member_ids = []
            any_truncated = False
            for cid in requested_ids:
                raw_row = by_id[cid]
                members = list(raw_row.get("member_entity_ids") or [])
                slice_members = members[offset : offset + limit]
                entry_pagination = pagination_block(
                    limit=limit,
                    offset=offset,
                    total=len(members),
                    returned=len(slice_members),
                )
                if entry_pagination["truncated"]:
                    any_truncated = True
                page_member_ids.extend(str(m) for m in slice_members)
                member_entries.append(
                    {
                        "community_id": cid,
                        "members": slice_members,
                        "member_total": len(members),
                        "pagination": entry_pagination,
                    }
                )
            top_pagination = pagination_block(
                limit=len(member_entries),
                offset=0,
                total=len(member_entries),
                returned=len(member_entries),
            )
            citations, citations_truncated = _citations_for_member_ids(
                reader, page_member_ids
            )
            structured = {
                "artifact_generation": generation,
                "members": member_entries,
                "total": len(member_entries),
                "truncated": any_truncated,
                "citations": citations,
                "meta": {
                    **meta_base,
                    "section": "members",
                    "pagination": top_pagination,
                },
            }
            if citations_truncated:
                structured["meta"]["citations_truncated"] = True

        markdown = _render_markdown(
            repo_name=repo_name,
            detail=detail,
            payload=structured,
            response_format=response_format,
        )
        markdown, content_truncated = truncate_to_budget(markdown, max_tokens)
        if content_truncated:
            structured["meta"]["response_truncated"] = True
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
            meta=result_meta(structured),
        )
