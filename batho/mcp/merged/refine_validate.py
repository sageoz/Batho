"""batho/mcp/merged/refine_validate.py — MT-13 merged read-only inline validation tool.

Validates inline plugin YAML and community decision JSON content against the
current artifact without any filesystem writes: no plugin staging, decision
archiving, journal append, cache write, review regeneration, or publication.
Results preserve input order and are deterministic.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp.status import (
    _read_table,
    _table_rows,
    artifact_identity,
)
from batho.mcp.errors import err
from batho.mcp.tools import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    _check_artifact_for_repo,
    _mark_schema,
    _resolve_repo,
    _resolve_repo_target,
    _tool_meta,
    _tool_output_schema,
)
from batho.modules.agent_layer.decision_fragments import (
    merge_and_validate_documents,
)
from batho.modules.enrich.plugin_validation import validate_plugin_contents
from batho.modules.graph.community_decisions import validate_decisions_document
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.merged.refine_validate")

TOOL_NAMES: tuple[str, ...] = ("batho_refine_validate",)

MAX_FILES = 50
MAX_FILE_BYTES = 1024 * 1024
MAX_PATH_CHARS = 512
VALID_KINDS = frozenset({"plugin", "community_decisions"})
_ABSOLUTE_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_RULE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rule": {"type": "string"},
        "verdict": {"type": "string"},
        "hits": {"type": "integer"},
        "hit_pct": {"type": "number"},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["rule", "verdict", "hits", "hit_pct", "reasons"],
    "additionalProperties": True,
}

_FIXTURE_RESULT_SCHEMA: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "passed": {"type": "boolean"},
        "sample_size": {"type": "integer"},
        "selectivity_pct": {"type": "number"},
        "selectivity_passed": {"type": "boolean"},
        "rules": {"type": "array", "items": _RULE_SCHEMA},
        "errors": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "passed",
        "sample_size",
        "selectivity_pct",
        "selectivity_passed",
        "rules",
        "errors",
    ],
    "additionalProperties": True,
}

_SELECTIVITY_SCHEMA: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "sample_size": {"type": "integer"},
        "selectivity_pct": {"type": "number"},
        "passed": {"type": "boolean"},
    },
    "required": ["sample_size", "selectivity_pct", "passed"],
    "additionalProperties": True,
}

_FILE_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "kind": {"type": "string", "enum": sorted(VALID_KINDS)},
        "valid": {"type": "boolean"},
        "errors": {"type": "array", "items": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "estimated_hits": {
            "type": "object",
            "additionalProperties": {"type": "integer"},
        },
        "fixture_result": _FIXTURE_RESULT_SCHEMA,
        "selectivity": _SELECTIVITY_SCHEMA,
        "degraded": {"type": "boolean"},
        "schema_version": {"type": ["string", "null"]},
        "rule_count": {"type": "integer"},
        "drift_entries": {
            "type": "array",
            "items": {"type": "object", "additionalProperties": True},
        },
        "skipped_entries": {
            "type": "array",
            "items": {"type": "object", "additionalProperties": True},
        },
        "counts": {
            "type": "object",
            "additionalProperties": {"type": "integer"},
        },
    },
    "required": [
        "path",
        "kind",
        "valid",
        "errors",
        "warnings",
        "estimated_hits",
        "degraded",
    ],
    "additionalProperties": True,
}

_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
    },
    "required": ["repo", "resolved_via", "artifact_generation"],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "artifact_generation": {"type": "integer"},
        "valid": {"type": "boolean"},
        "file_results": {"type": "array", "items": _FILE_RESULT_SCHEMA},
        "journal_written": {"type": "boolean", "const": False},
        "published": {"type": "boolean", "const": False},
        "meta": _META_SCHEMA,
    },
    "required": [
        "artifact_generation",
        "valid",
        "file_results",
        "journal_written",
        "published",
        "meta",
    ],
    "additionalProperties": True,
})


def _resolve_repo_for_ctx(
    repo: str | None,
    ctx: Any,
) -> tuple[str, Any, str]:
    try:
        return _resolve_repo(repo, ctx.default_root)
    except ValueError:
        registry = getattr(ctx, "registry", None)
        if registry is None:
            raise
        target, resolved_via = _resolve_repo_target(
            repo, registry, ctx.default_root
        )
        entry = registry.get(target)
        if entry is not None:
            return target, BathoBundleReader(entry.artifact_dir), resolved_via
        artifact_dir = resolve_bundle_dir(target)
        return target, BathoBundleReader(artifact_dir), resolved_via


def _validate_path_identifier(path: Any, index: int) -> str | None:
    if not isinstance(path, str) or not path.strip():
        return f"files[{index}].path must be a non-empty string."
    if len(path) > MAX_PATH_CHARS:
        return (
            f"files[{index}].path exceeds {MAX_PATH_CHARS} characters."
        )
    if "\x00" in path:
        return f"files[{index}].path must not contain NUL bytes."
    normalized = path.replace("\\", "/")
    if (
        normalized.startswith("/")
        or _ABSOLUTE_DRIVE_RE.match(path) is not None
    ):
        return f"files[{index}].path must be a relative identifier, not absolute."
    if any(part == ".." for part in normalized.split("/")):
        return f"files[{index}].path must not contain '..' segments."
    return None


def _validate_inputs(
    files: Any,
    selectivity: Any,
    validate_fixtures: Any,
    artifact_generation: Any,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    if isinstance(artifact_generation, bool) or (
        artifact_generation is not None
        and not isinstance(artifact_generation, int)
    ):
        return None, "artifact_generation must be an integer or omitted."
    if not isinstance(validate_fixtures, bool):
        return None, "validate_fixtures must be a boolean."
    if (
        isinstance(selectivity, bool)
        or not isinstance(selectivity, (int, float))
        or not math.isfinite(float(selectivity))
        or float(selectivity) <= 0.0
        or float(selectivity) > 100.0
    ):
        return None, "selectivity must be a number greater than 0 and at most 100."
    if not isinstance(files, list) or not files:
        return None, "files must be a non-empty list."
    if len(files) > MAX_FILES:
        return None, f"files must contain at most {MAX_FILES} entries."

    seen_paths: set[str] = set()
    normalized_files: list[dict[str, Any]] = []
    for index, entry in enumerate(files):
        if not isinstance(entry, dict):
            return None, f"files[{index}] must be an object with path, kind, content."
        path_error = _validate_path_identifier(entry.get("path"), index)
        if path_error is not None:
            return None, path_error
        path = entry["path"]
        if path in seen_paths:
            return None, f"files[{index}].path '{path}' is duplicated; paths must be unique."
        seen_paths.add(path)
        kind = entry.get("kind")
        if kind not in VALID_KINDS:
            return None, (
                f"files[{index}].kind must be one of {sorted(VALID_KINDS)}."
            )
        content = entry.get("content")
        if not isinstance(content, str):
            return None, f"files[{index}].content must be a UTF-8 string."
        try:
            size_bytes = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            return None, f"files[{index}].content must be valid UTF-8."
        if size_bytes > MAX_FILE_BYTES:
            return None, (
                f"files[{index}].content exceeds the 1 MiB UTF-8 limit "
                f"({size_bytes} bytes)."
            )
        normalized_files.append({
            "path": path,
            "kind": kind,
            "content": content,
        })
    return normalized_files, None


def _gate_output(gate: dict[str, Any]) -> dict[str, Any]:
    rules: list[dict[str, Any]] = []
    for rule in gate.get("rules") or []:
        rules.append({
            "rule": str(rule.get("rule") or ""),
            "verdict": str(rule.get("verdict") or ""),
            "hits": int(rule.get("hits") or 0),
            "hit_pct": float(rule.get("hit_pct") or 0.0),
            "reasons": [str(reason) for reason in (rule.get("reasons") or [])],
        })
    return {
        "passed": bool(gate.get("passed")),
        "sample_size": int(gate.get("sample_size") or 0),
        "selectivity_pct": float(gate.get("selectivity_pct") or 0.0),
        "selectivity_passed": bool(gate.get("selectivity_passed")),
        "rules": rules,
        "errors": [str(error) for error in (gate.get("errors") or [])],
    }


def _plugin_file_result(
    path: str,
    raw: dict[str, Any],
    *,
    validate_fixtures: bool,
) -> dict[str, Any]:
    stage_valid = bool(raw.get("valid"))
    errors = [str(error) for error in (raw.get("errors") or [])]
    warnings = [str(warning) for warning in (raw.get("warnings") or [])]
    gate = raw.get("fixture_result")
    fixture_result: dict[str, Any] | None = None
    selectivity: dict[str, Any] | None = None
    estimated_hits: dict[str, int] = {}
    degraded = bool(raw.get("degraded", False))

    if gate is not None:
        fixture_result = _gate_output(gate)
        selectivity = {
            "sample_size": fixture_result["sample_size"],
            "selectivity_pct": fixture_result["selectivity_pct"],
            "passed": fixture_result["selectivity_passed"],
        }
        for rule in fixture_result["rules"]:
            estimated_hits[rule["rule"]] = int(rule["hits"])
            reasons = "; ".join(rule["reasons"]) or "zero sampled hits"
            if rule["verdict"] == "warn":
                warnings.append(f"{rule['rule']}: {reasons}")
            elif rule["verdict"] == "fail":
                errors.append(f"fixture gate — {rule['rule']}: {reasons}")
        errors.extend(fixture_result["errors"])
        if not fixture_result["passed"] and not errors:
            errors.append("fixture gate failed without a detailed reason.")

    if validate_fixtures:
        valid = (
            stage_valid
            and fixture_result is not None
            and bool(fixture_result["passed"])
        )
    else:
        valid = stage_valid
        degraded = True
        fixture_result = None
        selectivity = None
        estimated_hits = {}

    result: dict[str, Any] = {
        "path": path,
        "kind": "plugin",
        "valid": valid,
        "errors": errors,
        "warnings": warnings,
        "estimated_hits": estimated_hits,
        "fixture_result": fixture_result,
        "selectivity": selectivity,
        "degraded": degraded,
        "schema_version": raw.get("schema_version"),
        "rule_count": int(raw.get("rule_count") or 0),
    }
    return result


def _empty_decisions_result(path: str) -> dict[str, Any]:
    return {
        "path": path,
        "kind": "community_decisions",
        "valid": False,
        "errors": [],
        "warnings": [],
        "estimated_hits": {},
        "fixture_result": None,
        "selectivity": None,
        "degraded": False,
        "schema_version": None,
        "drift_entries": [],
        "skipped_entries": [],
        "counts": {"labels": 0, "merges": 0, "splits": 0},
    }


def _declared_fragment_schema(doc: dict[str, Any]) -> str | None:
    value = doc.get("schema_version", doc.get("schema"))
    return value if isinstance(value, str) else None


def _is_fragment_document(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    if "schema" in doc or "schema_id" in doc:
        return False
    return "schema_version" in doc or "entries" in doc


def _load_adjacency(reader: Any) -> dict[str, dict[str, float]] | None:
    table, _err_reason = _read_table(reader, "rels_views")
    if table is None:
        return None
    try:
        rows = _table_rows(table)
    except Exception:
        return None
    from batho.modules.graph.community import _CLUSTERING_RELATIONS

    cluster_types = {str(rel.name).upper() for rel in _CLUSTERING_RELATIONS}
    adjacency: dict[str, dict[str, float]] = {}
    for row in rows:
        rel_type = row.get("relation_type")
        if rel_type is None:
            rel_type = row.get("type")
        if str(rel_type).upper() not in cluster_types:
            continue
        confidence = row.get("confidence")
        try:
            confidence_value = 1.0 if confidence is None else float(confidence)
        except (TypeError, ValueError):
            confidence_value = 1.0
        if confidence_value <= 0:
            continue
        source = row.get("source_id")
        target = row.get("target_id")
        if not source or not target or source == target:
            continue
        adjacency.setdefault(source, {})[target] = 1.0
        adjacency.setdefault(target, {})[source] = 1.0
    return adjacency


def _decisions_file_result(
    path: str,
    content: str,
    *,
    community_rows: list[dict[str, Any]] | None,
    adjacency: dict[str, dict[str, float]] | None,
) -> dict[str, Any]:
    result = _empty_decisions_result(path)
    if community_rows is None:
        result["errors"].append(
            f"{path}: communities table is missing from the artifact; "
            "cannot validate community decisions"
        )
        return result

    doc: Any = None
    parse_failed: str | None = None
    try:
        doc = json.loads(content)
    except (ValueError, TypeError) as exc:
        parse_failed = str(exc)

    if parse_failed is not None:
        validated = validate_decisions_document(
            content,
            community_rows,
            source_name=path,
            adjacency=adjacency,
        )
        return _apply_decisions_validation(result, validated)

    if _is_fragment_document(doc):
        merge_result = merge_and_validate_documents(None, [(path, doc)])
        errors = [str(error) for error in (merge_result.get("errors") or [])]
        warnings = [str(warning) for warning in (merge_result.get("warnings") or [])]
        result["errors"] = errors
        result["warnings"] = warnings
        declared_schema = (
            _declared_fragment_schema(doc) if isinstance(doc, dict) else None
        )
        if not merge_result.get("valid"):
            result["valid"] = False
            result["schema_version"] = declared_schema
            return result
        merged_doc = merge_result.get("merged_doc")
        validated = validate_decisions_document(
            merged_doc,
            community_rows,
            source_name=path,
            adjacency=adjacency,
        )
        merged_out = _apply_decisions_validation(result, validated)
        if merged_out["schema_version"] is None:
            merged_out["schema_version"] = declared_schema
        return merged_out

    validated = validate_decisions_document(
        doc if not isinstance(doc, (list, int, float, bool)) and doc is not None else content,
        community_rows,
        source_name=path,
        adjacency=adjacency,
    )
    return _apply_decisions_validation(result, validated)


def _apply_decisions_validation(
    result: dict[str, Any],
    validated: dict[str, Any],
) -> dict[str, Any]:
    result["valid"] = bool(validated.get("valid"))
    result["errors"] = [
        str(error) for error in (validated.get("errors") or [])
    ]
    result["warnings"] = [
        str(warning) for warning in (validated.get("warnings") or [])
    ]
    result["schema_version"] = validated.get("schema")
    result["drift_entries"] = [
        dict(entry) for entry in (validated.get("drift_entries") or [])
    ]
    result["skipped_entries"] = [
        dict(entry) for entry in (validated.get("skipped_entries") or [])
    ]
    counts = validated.get("counts")
    if isinstance(counts, dict):
        result["counts"] = {
            "labels": int(counts.get("labels") or 0),
            "merges": int(counts.get("merges") or 0),
            "splits": int(counts.get("splits") or 0),
        }
    return result


def _render_markdown(
    *,
    repo_name: str,
    resolved_via: str,
    generation: int,
    overall_valid: bool,
    file_results: list[dict[str, Any]],
) -> str:
    lines = [
        f"## Refine Validation — {repo_name}",
        "",
        f"- Artifact generation: {generation} (resolved via: {resolved_via})",
        f"- Valid: {str(overall_valid).lower()}",
        f"- Files: {len(file_results)}",
        "- journal_written: false",
        "- published: false",
    ]
    for entry in file_results:
        status = "valid" if entry["valid"] else "invalid"
        degraded = " (degraded)" if entry.get("degraded") else ""
        lines.append("")
        lines.append(f"### {entry['path']} ({entry['kind']}) — {status}{degraded}")
        errors = entry.get("errors") or []
        warnings = entry.get("warnings") or []
        if errors:
            lines.append("- errors:")
            lines.extend(f"  - {error}" for error in errors)
        if warnings:
            lines.append("- warnings:")
            lines.extend(f"  - {warning}" for warning in warnings)
        hits = entry.get("estimated_hits") or {}
        if hits:
            rendered = ", ".join(
                f"{rule}={count}" for rule, count in hits.items()
            )
            lines.append(f"- estimated_hits: {rendered}")
        selectivity = entry.get("selectivity")
        if isinstance(selectivity, dict):
            lines.append(
                "- selectivity: "
                f"sample_size={selectivity['sample_size']}, "
                f"selectivity_pct={selectivity['selectivity_pct']}, "
                f"passed={str(selectivity['passed']).lower()}"
            )
    return "\n".join(lines)


def register(app: FastMCP, ctx: Any) -> None:
    if "batho_refine_validate" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Refine Validate",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("refinement", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            openWorldHint=False,
            idempotentHint=True,
        ),
    )
    def batho_refine_validate(
        files: list[dict[str, Any]],
        repo: str | None = None,
        artifact_generation: int | None = None,
        selectivity: float = 10.0,
        validate_fixtures: bool = True,
    ) -> ToolResult:
        """Validate inline plugin YAML and community decision JSON without writing anything.

        USE to pre-validate proposed refinement content against the current
        artifact: plugin schema plus the inline fixture-gate batch (sibling
        conflicts, shared sample, selectivity cap) and community decision
        validation (v2/v1 canonical or v2 fragments, drift anchors reported as
        warnings and skipped entries). Results preserve input order and never
        write plugins, decisions, journal, caches, review files, or the
        artifact. DO NOT USE to apply or publish changes (use refine_apply) or
        to validate files on disk (inline content is required).

        Args:
            files: Non-empty list (max 50) of {path, kind: "plugin"|"community_decisions", content}. Each content is at most 1 MiB UTF-8; path is a unique relative identifier (<=512 chars, no NUL, absolute paths, or '..' segments) and never touches the filesystem.
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set_default_repo) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status.
            artifact_generation: Optional artifact generation pin; mismatch returns STALE_GENERATION.
            selectivity: Fixture-gate selectivity cap percent (>0 and <=100). Default 10.0.
            validate_fixtures: Run the inline fixture gate for plugins. False degrades plugin results to schema-only with degraded=true and fixture_result=null. Default True.
        """
        normalized_files, input_error = _validate_inputs(
            files, selectivity, validate_fixtures, artifact_generation
        )
        if input_error is not None or normalized_files is None:
            return err(
                input_error or "Invalid input.",
                error_type=CLIENT_ERROR,
                hint=(
                    "Pass files=[{path, kind, content}] (1-50 files, each <=1 MiB), "
                    "selectivity in (0, 100], and a relative unique path identifier."
                ),
            )

        try:
            repo_name, reader, resolved_via = _resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )

        registry = getattr(ctx, "registry", None)
        entry = registry.get(repo_name) if registry else None
        if entry is not None:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(
                    artifact_err,
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' first to create the artifact.",
                )
        root_path = (
            str(Path(entry.path).resolve())
            if entry is not None
            else str(Path(repo_name).resolve())
        )
        manifest_path = resolve_bundle_dir(root_path) / "meta.json"
        if entry is None and not manifest_path.exists():
            return err(
                f"No Batho artifact found at {manifest_path.parent}.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' first to create the artifact.",
            )

        identity = artifact_identity(reader)
        try:
            generation = int(identity.get("generation", 0))
        except (TypeError, ValueError):
            generation = 0
        if (
            artifact_generation is not None
            and int(artifact_generation) != generation
        ):
            return err(
                f"STALE_GENERATION: requested artifact_generation "
                f"{artifact_generation} does not match current generation "
                f"{generation}.",
                error_type=CLIENT_ERROR,
                hint=(
                    f"Re-read the artifact and retry with "
                    f"artifact_generation={generation} or omit the pin."
                ),
                details={
                    "code": "STALE_GENERATION",
                    "error_code": "STALE_GENERATION",
                    "artifact_generation": generation,
                    "requested_artifact_generation": int(artifact_generation),
                },
            )

        plugin_indices: list[int] = []
        plugin_entries: list[tuple[str, str]] = []
        for index, item in enumerate(normalized_files):
            if item["kind"] == "plugin":
                plugin_indices.append(index)
                plugin_entries.append((item["path"], item["content"]))

        plugin_results: dict[int, dict[str, Any]] = {}
        if plugin_entries:
            raw_results = validate_plugin_contents(
                plugin_entries,
                Path(root_path),
                selectivity_pct=float(selectivity),
                validate_fixtures=bool(validate_fixtures),
                write_cache=False,
            )
            for offset, index in enumerate(plugin_indices):
                raw = raw_results[offset] if offset < len(raw_results) else {}
                plugin_results[index] = _plugin_file_result(
                    normalized_files[index]["path"],
                    raw,
                    validate_fixtures=bool(validate_fixtures),
                )

        decisions_present = any(
            item["kind"] == "community_decisions" for item in normalized_files
        )
        community_rows: list[dict[str, Any]] | None = None
        adjacency: dict[str, dict[str, float]] | None = None
        if decisions_present:
            communities_table, _comm_err = _read_table(reader, "communities")
            if communities_table is not None:
                community_rows = _table_rows(communities_table)
            adjacency = _load_adjacency(reader)

        file_results: list[dict[str, Any]] = []
        for index, item in enumerate(normalized_files):
            if item["kind"] == "plugin":
                file_results.append(plugin_results[index])
            else:
                file_results.append(
                    _decisions_file_result(
                        item["path"],
                        item["content"],
                        community_rows=community_rows,
                        adjacency=adjacency,
                    )
                )

        overall_valid = all(item["valid"] for item in file_results)
        markdown = _render_markdown(
            repo_name=repo_name,
            resolved_via=resolved_via,
            generation=generation,
            overall_valid=overall_valid,
            file_results=file_results,
        )
        structured = {
            "artifact_generation": generation,
            "valid": overall_valid,
            "file_results": file_results,
            "journal_written": False,
            "published": False,
            "meta": {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "artifact_generation": generation,
            },
        }
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
        )
