"""batho/mcp/merged/verify.py — MT-11 merged read-only verification tool.

Deterministically verifies batches of entity references, file/line spans, and
community ids against the current artifact generation without writing to disk.
"""

from __future__ import annotations

import difflib
import re
from typing import TYPE_CHECKING, Annotated, Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations
from pydantic import WithJsonSchema

from batho.mcp._support import (
    REPO_META_SCHEMA,
    artifact_preflight_error,
    community_label,
    file_paths_map,
    manifest_gen,
    mark_schema,
    normalize_file_path,
    resolve_repo_for_ctx,
    result_meta,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.community_summaries import load_communities
from batho.mcp.errors import CLIENT_ERROR, err
from batho.mcp.graph_builder import build_node_dict
from batho.mcp.search_ranking import score_hit
from batho.mcp.status import read_table_or_none, table_rows
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.mcp.merged import MergedToolContext

LOGGER = get_logger(__name__, component="mcp.merged.verify")

TOOL_NAMES: tuple[str, ...] = ("batho_verify",)

MAX_ENTITIES: int = 500
MAX_COMMUNITY_IDS: int = 500
MAX_AMBIGUOUS_MATCHES: int = 10
MAX_NEAREST_MATCHES: int = 5
_NEAREST_CUTOFF: float = 0.45
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9_]+")

VALID_STATUSES: frozenset[str] = frozenset(
    {"verified", "not_found", "ambiguous", "stale_generation", "invalid_span"}
)

_VERIFY_ENTITY_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "name": {"type": "string", "minLength": 1},
        "file": {"type": "string", "minLength": 1},
        "start_line": {"type": "integer"},
        "end_line": {"type": "integer"},
    },
    "anyOf": [{"required": ["id"]}, {"required": ["name"]}],
    "additionalProperties": True,
}
_VERIFY_ENTITY_ITEM = Annotated[Any, WithJsonSchema(_VERIFY_ENTITY_ITEM_SCHEMA)]
_VERIFY_COMMUNITY_ITEM = Annotated[Any, WithJsonSchema({"type": "integer"})]

_MATCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity_id": {"type": "string"},
        "name": {"type": "string"},
        "entity_type": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
    },
    "required": [
        "entity_id",
        "name",
        "entity_type",
        "file",
        "start_line",
        "end_line",
    ],
    "additionalProperties": True,
}

_ENTITY_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "input_index": {"type": "integer"},
        "status": {"type": "string", "enum": sorted(VALID_STATUSES)},
        "canonical_entity_id": {"type": "string"},
        "entity_type": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
        "nearest_matches": {"type": "array", "items": _MATCH_SCHEMA},
    },
    "required": ["input_index", "status", "nearest_matches"],
    "additionalProperties": True,
}

_COMMUNITY_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "input_index": {"type": "integer"},
        "community_id": {"type": "integer"},
        "status": {"type": "string", "enum": sorted(VALID_STATUSES)},
        "absorbed_into": {"type": ["integer", "null"]},
        "label": {"type": ["string", "null"]},
    },
    "required": ["input_index", "community_id", "status"],
    "additionalProperties": True,
}


SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "artifact_generation": {"type": "integer"},
            "entity_results": {
                "type": "array",
                "items": _ENTITY_RESULT_SCHEMA,
            },
            "community_results": {
                "type": "array",
                "items": _COMMUNITY_RESULT_SCHEMA,
            },
            "errors": {"type": "array", "items": {"type": "string"}},
            "details": {"type": "object"},
            "meta": REPO_META_SCHEMA,
        },
        "required": [
            "artifact_generation",
            "entity_results",
            "community_results",
            "errors",
            "meta",
        ],
        "additionalProperties": True,
    }
)


def _is_unresolved_row(row: dict[str, Any]) -> bool:
    return str(row.get("entity_id") or "").startswith("unresolved:")


def _match_dict(row: dict[str, Any], file_paths: dict[int, str]) -> dict[str, Any]:
    return {
        "entity_id": str(row.get("entity_id") or ""),
        "name": str(row.get("name") or ""),
        "entity_type": str(row.get("entity_type") or ""),
        "file": file_paths.get(row.get("file_id", -1), ""),
        "start_line": row.get("start_line"),
        "end_line": row.get("end_line"),
    }


def _match_sort_key(match: dict[str, Any]) -> tuple[Any, ...]:
    start_line = match.get("start_line")
    return (
        str(match.get("file") or ""),
        start_line is None,
        start_line if isinstance(start_line, int) else 0,
        str(match.get("entity_id") or ""),
    )


def _span_status(
    match: dict[str, Any],
    start_line: int | None,
    end_line: int | None,
) -> str:
    if start_line is None and end_line is None:
        return "verified"
    if start_line is None or end_line is None:
        return "invalid_span"
    entity_start = match.get("start_line")
    entity_end = match.get("end_line")
    if (
        isinstance(entity_start, bool)
        or not isinstance(entity_start, int)
        or isinstance(entity_end, bool)
        or not isinstance(entity_end, int)
    ):
        return "invalid_span"
    if not (
        entity_start <= start_line and end_line <= entity_end and start_line <= end_line
    ):
        return "invalid_span"
    return "verified"


def _rank_nearest(
    agent_table: pa.Table,
    file_paths: dict[int, str],
    query: str,
    real_rows: list[dict[str, Any]],
    real_names_sorted: list[str],
) -> list[dict[str, Any]]:
    query = str(query or "").strip()
    if not query or not real_rows:
        return []
    names = set(agent_table.schema.names)
    if "name" not in names:
        return []
    base = agent_table
    if "entity_id" in names:
        try:
            base = base.filter(
                pc.invert(pc.starts_with(base.column("entity_id"), "unresolved:"))
            )
        except Exception:
            base = agent_table

    tail = query.rsplit("::", 1)[-1]
    tail = tail.rsplit(".", 1)[-1]
    rank_query = tail if tail and tail != query else query
    terms: list[str] = []
    for term in (query, tail):
        if term and len(term) >= 2 and term not in terms:
            terms.append(term)
    for token in _TOKEN_SPLIT_RE.split(query):
        if len(token) >= 2 and token not in terms:
            terms.append(token)
    terms = terms[:6]

    candidate_rows: list[dict[str, Any]] = []
    if base.num_rows > 0:
        mask = None
        for term in terms:
            try:
                part = pc.match_substring(base.column("name"), term, ignore_case=True)
            except Exception:
                continue
            mask = part if mask is None else pc.or_(mask, part)
        if mask is not None:
            try:
                candidate_rows = [
                    row
                    for row in base.filter(mask).to_pylist()
                    if isinstance(row, dict) and not _is_unresolved_row(row)
                ]
            except Exception:
                candidate_rows = []

    if not candidate_rows:
        if not real_names_sorted:
            return []
        close = difflib.get_close_matches(
            rank_query,
            real_names_sorted,
            n=20,
            cutoff=_NEAREST_CUTOFF,
        )
        close_lower = {name.lower() for name in close}
        candidate_rows = [
            row
            for row in real_rows
            if str(row.get("name") or "").lower() in close_lower
        ]
        if not candidate_rows:
            return []

    q_lower = rank_query.lower()
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in candidate_rows:
        name = str(row.get("name") or "")
        name_lower = name.lower()
        if name_lower == q_lower:
            base_score = 100.0
        elif name_lower.startswith(q_lower):
            base_score = 70.0
        elif q_lower and q_lower in name_lower:
            base_score = 50.0
        elif name_lower and name_lower in q_lower:
            base_score = 40.0
        else:
            base_score = 0.0
        ratio = difflib.SequenceMatcher(None, q_lower, name_lower).ratio()
        file_path = file_paths.get(row.get("file_id", -1), "")
        try:
            kind_score = score_hit(row, rank_query, file_path)
        except Exception:
            kind_score = 0
        relevance = base_score + ratio * 50.0 + kind_score * 0.05
        scored.append((relevance, row))

    scored.sort(
        key=lambda item: (
            -round(item[0], 6),
            str(item[1].get("entity_id") or ""),
            file_paths.get(item[1].get("file_id", -1), ""),
            (
                item[1].get("start_line")
                if isinstance(item[1].get("start_line"), int)
                else 0
            ),
        )
    )
    seen: set[str] = set()
    nearest: list[dict[str, Any]] = []
    for _score, row in scored:
        candidate = _match_dict(row, file_paths)
        if candidate["entity_id"] in seen:
            continue
        seen.add(candidate["entity_id"])
        nearest.append(candidate)
        if len(nearest) >= MAX_NEAREST_MATCHES:
            break
    return nearest


def _validate_generation(
    artifact_generation: Any,
) -> tuple[int | None, str | None]:
    if artifact_generation is None:
        return None, None
    if isinstance(artifact_generation, bool) or not isinstance(
        artifact_generation, int
    ):
        return None, "artifact_generation must be an integer or omitted."
    return artifact_generation, None


def _validate_entities(
    entities: Any,
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any] | None]:
    if entities is None:
        return [], None, None
    if not isinstance(entities, list):
        return (
            None,
            "entities must be a list of objects.",
            {"code": "MALFORMED_ENTRY"},
        )
    if len(entities) > MAX_ENTITIES:
        return (
            None,
            f"entities must contain at most {MAX_ENTITIES} entries "
            f"({len(entities)} supplied).",
            {"code": "CAP_EXCEEDED", "param": "entities", "limit": MAX_ENTITIES},
        )
    normalized: list[dict[str, Any]] = []
    for index, entry in enumerate(entities):
        if not isinstance(entry, dict):
            return (
                None,
                f"entities[{index}] must be an object with 'id' and/or 'name'.",
                {"code": "MALFORMED_ENTRY", "index": index},
            )
        raw_id = entry.get("id")
        raw_name = entry.get("name")
        raw_file = entry.get("file")
        start_line = entry.get("start_line")
        end_line = entry.get("end_line")

        entity_id: str | None = None
        if raw_id is not None:
            if not isinstance(raw_id, str) or not raw_id.strip():
                return (
                    None,
                    f"entities[{index}].id must be a non-empty string.",
                    {"code": "MALFORMED_ENTRY", "index": index, "field": "id"},
                )
            entity_id = raw_id

        name: str | None = None
        if raw_name is not None:
            if not isinstance(raw_name, str) or not raw_name.strip():
                return (
                    None,
                    f"entities[{index}].name must be a non-empty string.",
                    {"code": "MALFORMED_ENTRY", "index": index, "field": "name"},
                )
            name = raw_name

        if entity_id is None and name is None:
            return (
                None,
                f"entities[{index}] must include at least one of 'id' or 'name'.",
                {"code": "MALFORMED_ENTRY", "index": index},
            )

        file_scope: str | None = None
        if raw_file is not None:
            if not isinstance(raw_file, str) or not raw_file.strip():
                return (
                    None,
                    f"entities[{index}].file must be a non-empty string.",
                    {"code": "MALFORMED_ENTRY", "index": index, "field": "file"},
                )
            file_scope = normalize_file_path(raw_file)

        for field_name, value in (
            ("start_line", start_line),
            ("end_line", end_line),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int)
            ):
                return (
                    None,
                    f"entities[{index}].{field_name} must be an integer.",
                    {
                        "code": "MALFORMED_ENTRY",
                        "index": index,
                        "field": field_name,
                    },
                )

        normalized.append(
            {
                "id": entity_id,
                "name": name,
                "file": file_scope,
                "start_line": start_line,
                "end_line": end_line,
            }
        )
    return normalized, None, None


def _validate_community_ids(
    community_ids: Any,
) -> tuple[list[int] | None, str | None, dict[str, Any] | None]:
    if community_ids is None:
        return [], None, None
    if not isinstance(community_ids, list):
        return (
            None,
            "community_ids must be a list of integers.",
            {"code": "MALFORMED_ENTRY"},
        )
    if len(community_ids) > MAX_COMMUNITY_IDS:
        return (
            None,
            f"community_ids must contain at most {MAX_COMMUNITY_IDS} entries "
            f"({len(community_ids)} supplied).",
            {
                "code": "CAP_EXCEEDED",
                "param": "community_ids",
                "limit": MAX_COMMUNITY_IDS,
            },
        )
    normalized: list[int] = []
    for index, community_id in enumerate(community_ids):
        if isinstance(community_id, bool) or not isinstance(community_id, int):
            return (
                None,
                f"community_ids[{index}] must be an integer.",
                {
                    "code": "MALFORMED_ENTRY",
                    "index": index,
                    "field": "community_ids",
                },
            )
        normalized.append(community_id)
    return normalized, None, None


def _verify_entity(
    index: int,
    spec: dict[str, Any],
    *,
    rows_by_id: dict[str, dict[str, Any]],
    rows_by_name: dict[str, list[dict[str, Any]]],
    agent_table: pa.Table,
    file_paths: dict[int, str],
    real_rows: list[dict[str, Any]],
    real_names_sorted: list[str],
) -> dict[str, Any]:
    entity_id = spec.get("id")
    name = spec.get("name")
    file_scope = spec.get("file")
    start_line = spec.get("start_line")
    end_line = spec.get("end_line")

    row: dict[str, Any] | None = None
    if entity_id is not None:
        row = rows_by_id.get(entity_id)
        if row is not None:
            name_mismatch = name is not None and str(row.get("name") or "") != name
            file_mismatch = (
                file_scope is not None
                and normalize_file_path(file_paths.get(row.get("file_id", -1), ""))
                != file_scope
            )
            if name_mismatch or file_mismatch:
                return {
                    "input_index": index,
                    "status": "not_found",
                    "nearest_matches": [_match_dict(row, file_paths)],
                }
        elif name is None:
            return {
                "input_index": index,
                "status": "not_found",
                "nearest_matches": [],
            }

    if row is None:
        if name is None:
            return {
                "input_index": index,
                "status": "not_found",
                "nearest_matches": [],
            }
        matches = list(rows_by_name.get(name, []))
        if file_scope is not None:
            matches = [
                candidate
                for candidate in matches
                if normalize_file_path(file_paths.get(candidate.get("file_id", -1), ""))
                == file_scope
            ]
        real_matches = [
            candidate for candidate in matches if not _is_unresolved_row(candidate)
        ]
        pool = real_matches if real_matches else matches
        if len(pool) == 1:
            row = pool[0]
        elif len(pool) > 1:
            candidates = sorted(
                (_match_dict(candidate, file_paths) for candidate in pool),
                key=_match_sort_key,
            )[:MAX_AMBIGUOUS_MATCHES]
            return {
                "input_index": index,
                "status": "ambiguous",
                "nearest_matches": candidates,
            }
        else:
            return {
                "input_index": index,
                "status": "not_found",
                "nearest_matches": _rank_nearest(
                    agent_table,
                    file_paths,
                    name,
                    real_rows,
                    real_names_sorted,
                ),
            }

    match = _match_dict(row, file_paths)
    node = build_node_dict(row)
    status = _span_status(match, start_line, end_line)
    return {
        "input_index": index,
        "status": status,
        "canonical_entity_id": str(node.get("id") or match.get("entity_id") or ""),
        "entity_type": str(node.get("type") or match.get("entity_type") or ""),
        "file": match.get("file", ""),
        "start_line": match.get("start_line"),
        "end_line": match.get("end_line"),
        "nearest_matches": [],
    }


def _load_community_rows(reader: Any) -> list[dict[str, Any]]:
    table, table_err = read_table_or_none(reader, "communities")
    if table is None:
        LOGGER.debug(
            "verify_communities_table_unavailable",
            reason=table_err,
        )
        rows: list[dict[str, Any]] = []
    else:
        try:
            rows = table_rows(table)
        except Exception as exc:
            LOGGER.warning(
                "verify_communities_rows_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            rows = []
    if not rows:
        try:
            rows = [
                row
                for row in load_communities(reader.artifact_dir)
                if isinstance(row, dict)
            ]
        except Exception as exc:
            LOGGER.debug(
                "verify_communities_fallback_failed",
                error_type=type(exc).__name__,
            )
            rows = []
    return rows


def _community_label(row: dict[str, Any], community_id: int) -> str:
    label = community_label(row)
    if label is None:
        return f"community-{community_id}"
    return label


def _render_markdown(
    *,
    repo_name: str,
    generation: int,
    entity_results: list[dict[str, Any]],
    community_results: list[dict[str, Any]],
    errors: list[str],
) -> str:
    lines: list[str] = [
        f"## Batho Verify — {repo_name}",
        "",
        f"- Artifact generation: {generation}",
        f"- Entities checked: {len(entity_results)}",
        f"- Communities checked: {len(community_results)}",
    ]
    if errors:
        lines.append("- Errors:")
        lines.extend(f"  - {error}" for error in errors)
    lines.extend(["", "### Entities"])
    if not entity_results:
        lines.append("- (none)")
    else:
        for result in entity_results:
            suffix = ""
            if "canonical_entity_id" in result:
                suffix = (
                    f" — {result['canonical_entity_id']} "
                    f"({result.get('file', '')}:{result.get('start_line')}-"
                    f"{result.get('end_line')})"
                )
            elif result["status"] == "ambiguous":
                ids = ", ".join(
                    match["entity_id"] for match in result.get("nearest_matches", [])
                )
                if ids:
                    suffix = f" — candidates: {ids}"
            elif result["status"] == "not_found":
                ids = ", ".join(
                    match["entity_id"] for match in result.get("nearest_matches", [])
                )
                if ids:
                    suffix = f" — nearest: {ids}"
            lines.append(f"- [{result['input_index']}] {result['status']}{suffix}")
    lines.extend(["", "### Communities"])
    if not community_results:
        lines.append("- (none)")
    else:
        for result in community_results:
            suffix = ""
            if result.get("label"):
                suffix = f" — {result['label']}"
            if result.get("absorbed_into") is not None:
                suffix += f" (absorbed into {result['absorbed_into']})"
            lines.append(
                f"- [{result['input_index']}] community "
                f"{result['community_id']}: {result['status']}{suffix}"
            )
    return "\n".join(lines)


def register(app: FastMCP, ctx: MergedToolContext) -> None:
    if "batho_verify" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Verify",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_verify(
        repo: str | None = None,
        artifact_generation: int | None = None,
        entities: list[_VERIFY_ENTITY_ITEM] | None = None,
        community_ids: list[_VERIFY_COMMUNITY_ITEM] | None = None,
    ) -> ToolResult:
        """Deterministically verify citation entities, spans, and community ids.

        USE to batch-verify ids, exact names (with optional file scope),
        file:line spans, and community ids against the current artifact
        generation in one read-only call. When id is supplied with name or
        file, all supplied fields must match the resolved row; a mismatch
        yields not_found with the canonical row as the nearest match. Returns
        input-ordered results with
        explicit statuses (verified, not_found, ambiguous, stale_generation,
        invalid_span), canonical entity fields, real-only nearest matches (top
        5) or sorted ambiguity candidates (cap 10), community labels and
        absorption targets, and a stale-generation error when the optional
        artifact_generation pin does not match. Nothing is written.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set via batho_repos) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status.
            artifact_generation: Optional expected artifact generation; mismatch marks every result stale_generation and reports a top-level error.
            entities: List (max 500) of {id?, name?, file?, start_line?, end_line?} citation entries; each entry needs at least id or name.
            community_ids: Optional list (max 500) of integer community ids to verify (including absorbed communities).
        """
        expected_generation, gen_err = _validate_generation(artifact_generation)
        if gen_err is not None:
            return err(
                gen_err,
                error_type=CLIENT_ERROR,
                hint="Pass artifact_generation from a previous response, or omit it.",
            )
        normalized_entities, entities_err, entities_details = _validate_entities(
            entities
        )
        if entities_err is not None or normalized_entities is None:
            return err(
                entities_err or "Invalid entities.",
                error_type=CLIENT_ERROR,
                hint=(
                    "Pass entities=[{id?, name?, file?, start_line?, end_line?}] "
                    f"(max {MAX_ENTITIES} entries; each entry needs id or name; "
                    "span values must be integers)."
                ),
                details=entities_details,
            )
        normalized_community_ids, community_err, community_details = (
            _validate_community_ids(community_ids)
        )
        if community_err is not None or normalized_community_ids is None:
            return err(
                community_err or "Invalid community_ids.",
                error_type=CLIENT_ERROR,
                hint=(
                    "Pass community_ids=[<int>, ...] "
                    f"(max {MAX_COMMUNITY_IDS} entries)."
                ),
                details=community_details,
            )

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )

        registry = getattr(ctx, "registry", None)
        entry = registry.get(repo_name) if registry else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err

        try:
            generation = int(manifest_gen(reader))
        except (TypeError, ValueError):
            generation = 0

        meta = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": generation,
        }

        if expected_generation is not None and expected_generation != generation:
            message = (
                f"STALE_GENERATION: requested artifact_generation "
                f"{expected_generation} does not match current generation "
                f"{generation}."
            )
            entity_results = [
                {
                    "input_index": index,
                    "status": "stale_generation",
                    "nearest_matches": [],
                }
                for index in range(len(normalized_entities))
            ]
            community_results = [
                {
                    "input_index": index,
                    "community_id": community_id,
                    "status": "stale_generation",
                }
                for index, community_id in enumerate(normalized_community_ids)
            ]
            errors = [message]
            stale_details = {
                "code": "STALE_GENERATION",
                "error_code": "STALE_GENERATION",
                "artifact_generation": generation,
                "requested_artifact_generation": int(expected_generation),
            }
            structured = {
                "artifact_generation": generation,
                "entity_results": entity_results,
                "community_results": community_results,
                "errors": errors,
                "details": stale_details,
                "meta": meta,
            }
            markdown = _render_markdown(
                repo_name=repo_name,
                generation=generation,
                entity_results=entity_results,
                community_results=community_results,
                errors=errors,
            )
            return ToolResult(
                content=[TextContent(type="text", text=markdown)],
                structured_content=structured,
                meta=result_meta(structured),
            )

        agent_table, agent_err = read_table_or_none(reader, "agent_views")
        if agent_table is None:
            LOGGER.warning(
                "verify_agent_table_unavailable",
                reason=agent_err,
            )
            agent_table = pa.table({})
        try:
            file_paths = file_paths_map(reader)
        except Exception as exc:
            LOGGER.debug(
                "verify_file_paths_unavailable",
                error_type=type(exc).__name__,
            )
            file_paths = {}

        rows = table_rows(agent_table)
        rows_by_id: dict[str, dict[str, Any]] = {}
        rows_by_name: dict[str, list[dict[str, Any]]] = {}
        real_rows: list[dict[str, Any]] = []
        for row in rows:
            entity_id = str(row.get("entity_id") or "")
            if entity_id:
                rows_by_id.setdefault(entity_id, row)
            name = row.get("name")
            if isinstance(name, str) and name:
                rows_by_name.setdefault(name, []).append(row)
            if not _is_unresolved_row(row):
                real_rows.append(row)
        real_names_sorted = sorted(
            {str(row.get("name") or "") for row in real_rows if row.get("name")}
        )

        entity_results = [
            _verify_entity(
                index,
                spec,
                rows_by_id=rows_by_id,
                rows_by_name=rows_by_name,
                agent_table=agent_table,
                file_paths=file_paths,
                real_rows=real_rows,
                real_names_sorted=real_names_sorted,
            )
            for index, spec in enumerate(normalized_entities)
        ]

        community_rows = _load_community_rows(reader)
        community_by_id: dict[int, dict[str, Any]] = {}
        for row in community_rows:
            raw_id = row.get("community_id")
            if isinstance(raw_id, bool):
                continue
            try:
                community_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            community_by_id.setdefault(community_id, row)

        community_results: list[dict[str, Any]] = []
        for index, community_id in enumerate(normalized_community_ids):
            row = community_by_id.get(community_id)
            if row is None:
                community_results.append(
                    {
                        "input_index": index,
                        "community_id": community_id,
                        "status": "not_found",
                    }
                )
                continue
            result: dict[str, Any] = {
                "input_index": index,
                "community_id": community_id,
                "status": "verified",
                "label": _community_label(row, community_id),
            }
            absorbed_raw = row.get("absorbed_into")
            if absorbed_raw is not None and not isinstance(absorbed_raw, bool):
                try:
                    result["absorbed_into"] = int(absorbed_raw)
                except (TypeError, ValueError):
                    LOGGER.debug(
                        "verify_community_absorbed_into_invalid",
                        community_id=community_id,
                        error_type=type(absorbed_raw).__name__,
                    )
            community_results.append(result)

        errors: list[str] = []
        structured = {
            "artifact_generation": generation,
            "entity_results": entity_results,
            "community_results": community_results,
            "errors": errors,
            "meta": meta,
        }
        markdown = _render_markdown(
            repo_name=repo_name,
            generation=generation,
            entity_results=entity_results,
            community_results=community_results,
            errors=errors,
        )
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
            meta=result_meta(structured),
        )
