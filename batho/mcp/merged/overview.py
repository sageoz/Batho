"""batho/mcp/merged/overview.py — MT-1 batho_overview merged read-only orientation tool.

One deterministic read-only call merges whole-repo overview, community summary,
and artifact quality health. Missing tables degrade to null/empty markers; no
raw rows are returned and nothing is written to disk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.core.schemas import metadata_is_quarantined
from batho.mcp._support import (
    artifact_preflight_error,
    mark_schema,
    resolve_repo_for_ctx,
    result_meta,
    safe_int,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import CLIENT_ERROR, err
from batho.mcp.graph_builder import estimate_tokens, truncate_to_budget
from batho.mcp.metadata import parse_metadata
from batho.mcp.status import (
    artifact_identity,
    read_table_or_none,
    reconcile_counts,
    table_rows,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.merged.overview")

TOOL_NAMES: tuple[str, ...] = ("batho_overview",)

VALID_RESPONSE_FORMATS: tuple[str, ...] = ("summary", "concise", "detailed")
TOP_COMMUNITIES_LIMIT = 12
QUARANTINE_RATIO_THRESHOLD = 0.25
STUB_RATIO_THRESHOLD = 0.40
SUMMARY_SECTION_LIMIT = 5
CONCISE_SECTION_LIMIT = 10

COUNT_KEYS: tuple[str, ...] = (
    "entities",
    "relationships",
    "files",
    "runs",
    "unresolved_stub_entities",
    "quarantined_entities",
    "non_stub_entities",
)

SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "artifact_generation": {"type": "integer"},
            "counts": {
                "type": "object",
                "properties": {
                    key: {"type": ["integer", "null"]} for key in COUNT_KEYS
                },
                "required": list(COUNT_KEYS),
                "additionalProperties": True,
            },
            "entity_types": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "count": {"type": "integer"},
                    },
                    "required": ["type", "count"],
                    "additionalProperties": True,
                },
            },
            "languages": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "language": {"type": "string"},
                        "count": {"type": "integer"},
                    },
                    "required": ["language", "count"],
                    "additionalProperties": True,
                },
            },
            "categories": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string"},
                        "count": {"type": "integer"},
                    },
                    "required": ["category", "count"],
                    "additionalProperties": True,
                },
            },
            "domains": {
                "type": "object",
                "properties": {
                    "total_domains": {"type": ["integer", "null"]},
                    "covered_entities": {"type": ["integer", "null"]},
                    "top": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "domain": {"type": "string"},
                                "count": {"type": "integer"},
                            },
                            "required": ["domain", "count"],
                            "additionalProperties": True,
                        },
                    },
                },
                "required": ["total_domains", "top", "covered_entities"],
                "additionalProperties": True,
            },
            "top_communities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "community_id": {"type": "integer"},
                        "label": {"type": "string"},
                        "label_source": {"type": "string"},
                        "entity_count": {"type": "integer"},
                        "file_count": {"type": "integer"},
                    },
                    "required": [
                        "community_id",
                        "label",
                        "label_source",
                        "entity_count",
                        "file_count",
                    ],
                    "additionalProperties": True,
                },
            },
            "quality_warnings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "code": {"type": "string"},
                        "severity": {"type": "string"},
                        "message": {"type": "string"},
                        "count": {"type": "integer"},
                    },
                    "required": ["code", "severity", "message"],
                    "additionalProperties": True,
                },
            },
            "meta": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "resolved_via": {"type": "string"},
                    "artifact_generation": {"type": "integer"},
                    "tokens_used": {"type": "integer"},
                    "token_budget": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                },
                "required": ["repo", "resolved_via", "artifact_generation"],
                "additionalProperties": True,
            },
        },
        "required": [
            "artifact_generation",
            "counts",
            "entity_types",
            "languages",
            "categories",
            "domains",
            "top_communities",
            "quality_warnings",
            "meta",
        ],
        "additionalProperties": True,
    }
)


def _metadata_values(meta: dict[str, Any], key: str) -> list[str]:
    value = meta.get(key)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return sorted({str(item) for item in value if item not in (None, "")})
    if isinstance(value, dict):
        return []
    text = str(value)
    return [text] if text else []


def _entity_languages(meta: dict[str, Any]) -> list[str]:
    values = _metadata_values(meta, "bsg.language")
    if values:
        return values
    return _metadata_values(meta, "language")


def _sorted_breakdown(counts: dict[str, int], key_name: str) -> list[dict[str, Any]]:
    return [
        {key_name: value, "count": count}
        for value, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def _community_entry(row: dict[str, Any]) -> dict[str, Any]:
    llm_label = row.get("llm_label")
    heuristic_label = row.get("heuristic_label")
    name = row.get("name")
    community_id = safe_int(row.get("community_id"), 0)
    if llm_label:
        label = str(llm_label)
        label_source = str(row.get("label_source") or "llm")
    elif heuristic_label:
        label = str(heuristic_label)
        label_source = "heuristic"
    elif name:
        label = str(name)
        label_source = "name"
    else:
        label = f"community-{community_id}"
        label_source = "name"
    return {
        "community_id": community_id,
        "label": label,
        "label_source": label_source,
        "entity_count": safe_int(row.get("entity_count"), 0),
        "file_count": safe_int(row.get("file_count"), 0),
    }


def _overview_top_n(root: str) -> int:
    try:
        from batho.core.config.loader import get_config_for_root

        cfg = get_config_for_root(Path(root)).get("community_detection") or {}
        if hasattr(cfg, "model_dump"):
            cfg = cfg.model_dump()
        if isinstance(cfg, dict):
            value = safe_int(cfg.get("overview_top_n"), TOP_COMMUNITIES_LIMIT)
            if value >= 1:
                return value
    except Exception as exc:
        LOGGER.debug(
            "overview_top_n_config_unavailable",
            error_type=type(exc).__name__,
        )
    return TOP_COMMUNITIES_LIMIT


def _top_communities(
    rows: list[dict[str, Any]], limit: int = TOP_COMMUNITIES_LIMIT
) -> list[dict[str, Any]]:
    live = [row for row in rows if row.get("absorbed_into") is None]
    live.sort(
        key=lambda row: (
            -safe_int(row.get("entity_count"), 0),
            safe_int(row.get("community_id"), 0),
        )
    )
    return [_community_entry(row) for row in live[:limit]]


def _dangling_edge_count(rels_table: Any) -> int | None:
    if rels_table is None:
        return None
    try:
        targets = rels_table.column("target_id").to_pylist()
    except Exception as exc:
        LOGGER.debug(
            "overview_dangling_edges_unreadable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return None
    return sum(
        1
        for target in targets
        if isinstance(target, str) and target.startswith("unresolved:")
    )


def _enrich_artifacts_available(reader: Any) -> bool:
    table, error = read_table_or_none(reader, "run_artifacts")
    if table is None or error is not None:
        return False
    try:
        rows = table_rows(table)
    except Exception:
        return False
    return any(bool(row.get("enrich_profile_json")) for row in rows)


def _quality_warnings(
    *,
    counts: dict[str, Any],
    coverage: dict[str, Any] | None,
    agent_present: bool,
    rels_table: Any,
    reconcile: dict[str, Any],
    enrich_available: bool,
) -> list[dict[str, Any]]:
    warnings: list[dict[str, Any]] = []

    def _add(code: str, message: str, count: int | None = None) -> None:
        entry: dict[str, Any] = {
            "code": code,
            "severity": "warning",
            "message": message,
        }
        if count is not None:
            entry["count"] = int(count)
        warnings.append(entry)

    if reconcile.get("status") == "drift":
        delta = reconcile.get("delta") or {}
        if isinstance(delta, dict) and all(
            isinstance(delta.get(key), int)
            for key in ("entities", "relationships", "files")
        ):
            drift_count = sum(
                abs(delta[key]) for key in ("entities", "relationships", "files")
            )
            _add(
                "count_drift",
                (
                    "Latest completed run counts differ from active views: "
                    f"entities {delta['entities']:+d}, relationships "
                    f"{delta['relationships']:+d}, files {delta['files']:+d}."
                ),
                drift_count,
            )

    entities = counts.get("entities")
    quarantined = counts.get("quarantined_entities")
    stubs = counts.get("unresolved_stub_entities")
    if isinstance(entities, int) and entities > 0:
        if isinstance(quarantined, int):
            ratio = quarantined / entities
            if ratio > QUARANTINE_RATIO_THRESHOLD:
                _add(
                    "high_quarantine_ratio",
                    (
                        f"{quarantined} of {entities} entities are quarantined "
                        f"({ratio * 100:.1f}% > {QUARANTINE_RATIO_THRESHOLD * 100:.0f}%)."
                    ),
                    quarantined,
                )
        if isinstance(stubs, int):
            ratio = stubs / entities
            if ratio > STUB_RATIO_THRESHOLD:
                _add(
                    "high_stub_ratio",
                    (
                        f"{stubs} of {entities} entities are unresolved stubs "
                        f"({ratio * 100:.1f}% > {STUB_RATIO_THRESHOLD * 100:.0f}%)."
                    ),
                    stubs,
                )

    if agent_present and coverage:
        rows_total = safe_int(coverage.get("rows_total"), 0)
        if rows_total > 0:
            domain_pct = float(coverage.get("domain_pct", 0.0) or 0.0)
            if domain_pct < 100.0:
                missing = safe_int(coverage.get("missing_domain"), 0)
                _add(
                    "metadata_gap_domain",
                    (
                        f"bsg.domain coverage is {domain_pct:.1f}% (<100%); "
                        f"{missing} entities lack a domain tag."
                    ),
                    missing,
                )
            category_pct = float(coverage.get("category_pct", 0.0) or 0.0)
            if category_pct < 100.0:
                missing = safe_int(coverage.get("missing_category"), 0)
                _add(
                    "metadata_gap_category",
                    (
                        f"bsg.category coverage is {category_pct:.1f}% (<100%); "
                        f"{missing} entities lack a category tag."
                    ),
                    missing,
                )

    if not enrich_available:
        _add(
            "missing_enrich_artifacts",
            "No enrich profile artifact was found in run_artifacts; run batho build or plugins apply.",
        )

    dangling = _dangling_edge_count(rels_table)
    if dangling is not None and dangling > 0:
        _add(
            "dangling_edges",
            f"{dangling} relationships target unresolved stubs.",
            dangling,
        )

    warnings.sort(key=lambda item: str(item.get("code", "")))
    return warnings


def _format_breakdown(
    entries: list[dict[str, Any]],
    field: str,
    limit: int | None,
) -> list[str]:
    if not entries:
        return ["- (none)"]
    shown = entries if limit is None else entries[:limit]
    lines = [f"- {entry[field]}: {entry['count']}" for entry in shown]
    if limit is not None and len(entries) > len(shown):
        lines.append(f"- ... {len(entries) - len(shown)} more")
    return lines


def _render_markdown(
    *,
    repo_name: str,
    resolved_via: str,
    generation: int,
    counts: dict[str, Any],
    entity_types: list[dict[str, Any]],
    languages: list[dict[str, Any]],
    categories: list[dict[str, Any]],
    domains: dict[str, Any],
    top_communities: list[dict[str, Any]],
    quality_warnings: list[dict[str, Any]],
    response_format: str,
) -> str:
    if response_format == "summary":
        limit: int | None = SUMMARY_SECTION_LIMIT
    elif response_format == "concise":
        limit = CONCISE_SECTION_LIMIT
    else:
        limit = None

    def _value(value: Any) -> str:
        return "n/a" if value is None else str(value)

    lines = [
        f"## Batho Overview — {repo_name}",
        "",
        f"- Artifact generation: {generation} (resolved via: {resolved_via})",
        (
            f"- Entities: {_value(counts.get('entities'))} "
            f"(non-stub: {_value(counts.get('non_stub_entities'))}, "
            f"unresolved stubs: {_value(counts.get('unresolved_stub_entities'))}, "
            f"quarantined: {_value(counts.get('quarantined_entities'))})"
        ),
        f"- Relationships: {_value(counts.get('relationships'))}",
        f"- Files: {_value(counts.get('files'))}",
        f"- Runs: {_value(counts.get('runs'))}",
        "",
        "### Entity Types",
        *_format_breakdown(entity_types, "type", limit),
        "",
        "### Languages",
        *_format_breakdown(languages, "language", limit),
        "",
        "### Categories",
        *_format_breakdown(categories, "category", limit),
        "",
        "### Domains",
        (
            f"- coverage: {_value(domains.get('covered_entities'))} entities across "
            f"{_value(domains.get('total_domains'))} domains"
        ),
        *_format_breakdown(list(domains.get("top") or []), "domain", limit),
        "",
        "### Top Communities",
    ]
    if top_communities:
        for entry in top_communities:
            lines.append(
                f"- [{entry['community_id']}] {entry['label']} "
                f"({entry['label_source']}) — {entry['entity_count']} entities, "
                f"{entry['file_count']} files"
            )
    else:
        lines.append("- (none)")
    lines.extend(["", "### Quality Warnings"])
    if quality_warnings:
        for warning in quality_warnings:
            count_s = f" (count: {warning['count']})" if "count" in warning else ""
            lines.append(
                f"- [{warning['severity']}] {warning['code']}{count_s}: {warning['message']}"
            )
    else:
        lines.append("- (none)")
    return "\n".join(lines)


def register(app: FastMCP, ctx: Any) -> None:
    if "batho_overview" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Overview",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            openWorldHint=False,
            idempotentHint=True,
        ),
    )
    def batho_overview(
        repo: str | None = None,
        response_format: str = "summary",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """One-call read-only orientation: counts, breakdowns, communities, quality warnings.

        USE FIRST in any unfamiliar codebase or workflow to obtain a deterministic
        orientation snapshot without chaining separate status, community,
        and quality queries. DO NOT USE for entity-level detail (use
        batho_entity) or raw artifact rows (use batho_table); nothing is written.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set via batho_repos) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status.
            response_format: Markdown verbosity: 'summary' (default), 'concise', or 'detailed'.
            max_tokens: Maximum tokens for the content field. Default: 25000.
        """
        if response_format not in VALID_RESPONSE_FORMATS:
            return err(
                f"Unknown response_format '{response_format}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed response formats: {list(VALID_RESPONSE_FORMATS)}.",
            )
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens < 1
        ):
            return err(
                "max_tokens must be a positive integer.",
                error_type=CLIENT_ERROR,
                hint="Use max_tokens=25000 (default) or a smaller positive budget.",
            )

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )

        entry = ctx.registry.get(repo_name) if ctx.registry else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err
        root = str(Path(entry.path).resolve()) if entry is not None else repo_name

        identity = artifact_identity(reader)
        generation = safe_int(identity.get("generation"), 0)

        agent_table, agent_err = read_table_or_none(reader, "agent_views")
        rels_table, _rels_err = read_table_or_none(reader, "rels_views")
        files_table, _files_err = read_table_or_none(reader, "file_tracking")
        runs_table, _runs_err = read_table_or_none(reader, "runs")
        communities_table, _comm_err = read_table_or_none(reader, "communities")
        agent_present = agent_table is not None and agent_err is None

        counts: dict[str, Any] = {
            "entities": int(agent_table.num_rows) if agent_table is not None else None,
            "relationships": (
                int(rels_table.num_rows) if rels_table is not None else None
            ),
            "files": int(files_table.num_rows) if files_table is not None else None,
            "runs": int(runs_table.num_rows) if runs_table is not None else None,
            "unresolved_stub_entities": None,
            "quarantined_entities": None,
            "non_stub_entities": None,
        }

        entity_type_counts: dict[str, int] = {}
        language_counts: dict[str, int] = {}
        category_counts: dict[str, int] = {}
        domain_counts: dict[str, int] = {}
        covered_domain_entities = 0
        covered_category_entities = 0
        metadata_coverage_counts: dict[str, Any] | None = None

        if agent_present:
            rows = table_rows(agent_table)
            unresolved_stubs = 0
            quarantined = 0
            rows_scanned = 0
            domain_key_count = 0
            category_key_count = 0
            for row in rows:
                entity_type = str(row.get("entity_type") or "")
                if entity_type:
                    entity_type_counts[entity_type] = (
                        entity_type_counts.get(entity_type, 0) + 1
                    )
                entity_id = str(row.get("entity_id") or "")
                if entity_id.startswith("unresolved:"):
                    unresolved_stubs += 1
                meta = parse_metadata(row.get("metadata_json"))
                is_quarantined = metadata_is_quarantined(meta)
                if is_quarantined:
                    quarantined += 1
                else:
                    rows_scanned += 1
                    if "bsg.domain" in meta:
                        domain_key_count += 1
                    if "bsg.category" in meta:
                        category_key_count += 1
                for language in _entity_languages(meta):
                    language_counts[language] = language_counts.get(language, 0) + 1
                for category in _metadata_values(meta, "bsg.category"):
                    category_counts[category] = category_counts.get(category, 0) + 1
                if meta.get("bsg.category"):
                    covered_category_entities += 1
                if meta.get("bsg.domain"):
                    covered_domain_entities += 1
                for domain in _metadata_values(meta, "bsg.domain"):
                    domain_counts[domain] = domain_counts.get(domain, 0) + 1
            total_entities = int(counts["entities"] or 0)
            counts["unresolved_stub_entities"] = unresolved_stubs
            counts["quarantined_entities"] = quarantined
            counts["non_stub_entities"] = total_entities - unresolved_stubs
            metadata_coverage_counts = {
                "rows_total": total_entities,
                "rows_scanned": rows_scanned,
                "missing_domain": total_entities - covered_domain_entities,
                "missing_category": total_entities - covered_category_entities,
                "domain_pct": (
                    round(domain_key_count / rows_scanned * 100, 1)
                    if rows_scanned
                    else 0.0
                ),
                "category_pct": (
                    round(category_key_count / rows_scanned * 100, 1)
                    if rows_scanned
                    else 0.0
                ),
            }

        entity_types = _sorted_breakdown(entity_type_counts, "type")
        languages = _sorted_breakdown(language_counts, "language")
        categories = _sorted_breakdown(category_counts, "category")

        if agent_present:
            domains: dict[str, Any] = {
                "total_domains": len(domain_counts),
                "covered_entities": covered_domain_entities,
                "top": _sorted_breakdown(domain_counts, "domain"),
            }
        else:
            domains = {
                "total_domains": None,
                "covered_entities": None,
                "top": [],
            }

        communities_rows = (
            table_rows(communities_table) if communities_table is not None else []
        )
        top_communities = _top_communities(
            communities_rows, _overview_top_n(root)
        )

        reconcile = reconcile_counts(reader)
        enrich_available = _enrich_artifacts_available(reader)
        quality_warnings = _quality_warnings(
            counts=counts,
            coverage=metadata_coverage_counts,
            agent_present=agent_present,
            rels_table=rels_table,
            reconcile=reconcile,
            enrich_available=enrich_available,
        )

        markdown = _render_markdown(
            repo_name=repo_name,
            resolved_via=resolved_via,
            generation=generation,
            counts=counts,
            entity_types=entity_types,
            languages=languages,
            categories=categories,
            domains=domains,
            top_communities=top_communities,
            quality_warnings=quality_warnings,
            response_format=response_format,
        )
        markdown, truncated = truncate_to_budget(markdown, max_tokens)
        if truncated:
            markdown += f"\n\n---\nTruncated to fit {max_tokens} token budget."

        structured = {
            "artifact_generation": generation,
            "counts": counts,
            "entity_types": entity_types,
            "languages": languages,
            "categories": categories,
            "domains": domains,
            "top_communities": top_communities,
            "quality_warnings": quality_warnings,
            "meta": {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "artifact_generation": generation,
                "tokens_used": estimate_tokens(markdown),
                "token_budget": max_tokens,
                "truncated": truncated,
            },
        }
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
            meta=result_meta(structured),
        )
