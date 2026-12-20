"""batho/mcp/tools_impl/profile_tools.py — legacy registration for profile_entities"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    check_artifact_for_repo,
    quarantined_entity_ids,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.metadata import (
    MetadataFilterError,
    metadata_matches,
    project_metadata,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import PROFILE_ENTITIES_OUTPUT_SCHEMA

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.profile_tools")


def register_profile_tools(app: FastMCP, rt: ToolRuntime) -> None:
    """Register legacy tools owned by this module."""
    registry = rt.registry
    default_root = rt.default_root
    watcher = rt.watcher
    limits_obj = rt.limits
    app_context = rt.app_context
    reader_pool = rt.reader_pool
    status_server_state = rt.status_server_state
    _inject_banner = rt.inject_banner

    @app.tool(
        title="Profile Entities",
        output_schema=tool_output_schema(PROFILE_ENTITIES_OUTPUT_SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def profile_entities(
        repo: str | None = None,
        entity_types: list[str] | None = None,
        file_patterns: list[str] | None = None,
        name_globs: list[str] | None = None,
        metadata_filters: list[dict[str, Any]] | None = None,
        group_by: str | list[str] = "name",
        top_n: int = 30,
        include_quarantined: bool = False,
        preset: str | None = None,
        samples: int = 0,
        sample_metadata_keys: list[str] | None = None,
    ) -> ToolResult:
        """Analyze entity populations with engine-owned filter semantics: counts grouped by name, name suffix, directory, type, or metadata key — or a decision preset that returns the standard tables in one call.

        USE a preset first for refinement profiling: stub_disposition (the
        unresolved-stub decision tables: pending by name/dir/state +
        first-party collision check), domain_coverage (missing bsg.domain by
        top dir/parent dir/type — sized for file-pattern rules),
        noise_paths (unquarantined noise-path entities by dir/type, patterns
        built from the engine's own noise definition), category_coverage
        (missing bsg.category by dir/type). USE raw parameters for ad-hoc
        profiling: entity_types=["EXTERNAL_SYMBOL"] + metadata_filters=
        [{key: "stub_resolution_state", op: "eq", value: "pending"}] grouped
        by name_last_segment, coverage masses (metadata_filters=[{key:
        "bsg.category", op: "missing"}] grouped by dir), collision checks
        (name_globs + group_by name). group_by accepts a LIST of up to 6
        keys — one shared walk, one section per key. Quarantined entities
        are excluded by default (include_quarantined to opt in). DO NOT USE
        for raw row access, single-entity lookup (get_entity), or graph
        traversal (graph_query); DO NOT combine preset with raw filter
        parameters. Returns {total_matched, groups: [{value, count}]} for a
        single group_by, or {sections: [{group_by, total_matched, groups}]}
        for presets and multi-group_by — sorted deterministically, capped
        by top_n. Note: metadata keys that are not persisted extraction keys
        match at query time but may not survive apply-time re-derivation —
        prefer bsg.* and stub_resolution_state.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            entity_types: Filter to entity types (e.g. ["EXTERNAL_SYMBOL"]).
            file_patterns: Glob filters on the repo-relative file path (e.g. "batho/install/**").
            name_globs: Glob filters on the entity name, case-insensitive, with ** directory-style variants (e.g. "*.mkdir").
            metadata_filters: List of {key, op, value} predicates over entity metadata. op: eq | neq | exists | missing | in | not_in | contains | contains_any | contains_all. eq is fail-closed on a missing key; missing matches key absence; contains/contains_any/contains_all are list-aware (and substring for strings).
            group_by: Grouping key or list of up to 6 keys: name | name_last_segment | dir (top-level) | parent_dir | type | file | metadata:<key>.
            top_n: Maximum groups returned per section (default 30).
            include_quarantined: Include bsg.noise/bsg.quarantined entities (default excluded).
            preset: Decision preset returning the standard tables in one call: stub_disposition | domain_coverage | noise_paths | category_coverage. Mutually exclusive with the raw filter parameters.
            samples: Attach up to N deterministic sample entity rows to each returned group (0..25; default 0 = no samples). Samples are the first N entities by ascending entity_id within each group.
            sample_metadata_keys: Optional metadata keys to include in each sample row's `metadata` object (only used when samples > 0).
        """
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 0 or samples > 25:
            return err("samples must be an integer between 0 and 25.",
                        error_type=CLIENT_ERROR,
                        hint="Use samples=3 (default 0 = no samples).")
        try:
            sample_metadata_keys = validate_metadata_keys(sample_metadata_keys)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="sample_metadata_keys must be a list of strings.")
        valid_groups = ("name", "name_last_segment", "dir", "parent_dir", "type", "file")

        def _bad_group_key(k: Any) -> bool:
            return not isinstance(k, str) or (
                not k.startswith("metadata:") and k not in valid_groups
            )

        group_keys: list[str]
        if isinstance(group_by, list):
            if not group_by or len(group_by) > 6:
                return err(
                    "group_by list must contain 1-6 keys.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed keys: {list(valid_groups)} or 'metadata:<key>'.",
                )
            bad = [k for k in group_by if _bad_group_key(k)]
            if bad:
                return err(
                    f"Unknown group_by keys: {bad}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                )
            group_keys = list(group_by)
        else:
            if _bad_group_key(group_by):
                return err(
                    f"Unknown group_by '{group_by}'.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                )
            group_keys = [group_by]

        preset_specs: list[dict[str, Any]] | None = None
        if preset is not None:
            if preset not in ("stub_disposition", "domain_coverage", "noise_paths", "category_coverage"):
                return err(
                    f"Unknown preset '{preset}'.",
                    error_type=CLIENT_ERROR,
                    hint="Allowed presets: category_coverage, domain_coverage, "
                         "noise_paths, stub_disposition. Presets are mutually "
                         "exclusive with the raw filter parameters.",
                )
            if any(p is not None for p in (entity_types, file_patterns, name_globs, metadata_filters)) or group_by != "name":
                return err(
                    "preset is mutually exclusive with entity_types/file_patterns/"
                    "name_globs/metadata_filters/group_by.",
                    error_type=CLIENT_ERROR,
                    hint="Pass either a preset OR raw filter parameters — not both.",
                )
        try:
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
        except (ValueError, MetadataFilterError) as e:
            return err(
                f"Invalid metadata filter: {e}.",
                error_type=CLIENT_ERROR,
                hint="Each filter needs {key, op, value} with op in "
                     "['contains', 'contains_all', 'contains_any', 'eq', 'exists', "
                     "'in', 'missing', 'neq', 'not_in'] (value required except for exists/missing).",
            )

        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")

        table = reader.read_table("agent_views")
        if table.num_rows == 0:
            return err("No entities found in the artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first.")
        total_rows = table.num_rows

        # file_id → repo-relative path (server-side join; the agent never
        # assembles this client-side).
        root_str = str(Path(entry.path).resolve()) if entry else str(Path(repo_name).resolve())
        file_by_id: dict[int, str] = {}
        for fpath, tr in reader.get_all_file_tracking().items():
            rel = fpath
            if rel.startswith(root_str):
                rel = rel[len(root_str) + 1:]
            file_by_id[int(tr.get("file_id", -1))] = rel

        def _glob_variants(pattern: str) -> list[str]:
            lowered = pattern.lower()
            if "**" in lowered:
                return [lowered, lowered.replace("**/", ""), lowered.replace("**/", "*/")]
            return [lowered]

        import fnmatch as _fnmatch
        quarantined_ids = set() if include_quarantined else quarantined_entity_ids(table)

        # One parameterized walk + one grouping helper serve the single-call,
        # multi-group_by, and preset shapes with identical engine semantics.
        def _walk(ets, fps, nglobs, mfilters, incl_quar):
            working = table
            if ets:
                working = working.filter(pc.is_in(working.column("entity_type"),
                                                  value_set=pa.array([t.upper() for t in ets])))
            name_variant_lists = [_glob_variants(p) for p in nglobs or []]
            file_variant_lists = [_glob_variants(p) for p in fps or []]
            type_by_id: dict[str, str] = {}
            survivors_full: list[tuple[str, str, int, str | None, dict[str, Any]]] = []
            for r in working.to_pylist():
                if not incl_quar and r["entity_id"] in quarantined_ids:
                    continue
                name = str(r.get("name") or "")
                name_lower = name.lower()
                if name_variant_lists and not any(
                    _fnmatch.fnmatch(name_lower, v)
                    for variants in name_variant_lists
                    for v in variants
                ):
                    continue
                rel_path = file_by_id.get(int(r.get("file_id", -1)))
                rel_lower = (rel_path or "").lower()
                if file_variant_lists and not any(
                    _fnmatch.fnmatch(rel_lower, v)
                    for variants in file_variant_lists
                    for v in variants
                ):
                    continue
                type_by_id[r["entity_id"]] = str(r.get("entity_type") or "(unknown)")
                md = {}
                raw_md = r.get("metadata_json")
                if raw_md:
                    try:
                        md = json.loads(raw_md)
                    except (ValueError, TypeError) as exc:
                        LOGGER.debug(
                            "profile_entities_metadata_invalid",
                            error_type=type(exc).__name__,
                        )
                        md = {}
                survivors_full.append((
                    r["entity_id"], name, int(r.get("file_id", -1)), rel_path, md,
                    str(r.get("entity_type") or "(unknown)"),
                    r.get("start_line"), r.get("end_line"),
                ))
            filtered_full = [
                t for t in survivors_full
                if metadata_matches(t[4], mfilters or [])
            ]
            return filtered_full, type_by_id

        def _group_key_for(gkey: str, name: str, rel: str | None, md: dict[str, Any]) -> str:
            if gkey == "name":
                return name
            if gkey == "name_last_segment":
                return name.rsplit(".", 1)[-1] if "." in name else name
            if gkey == "dir":
                rel_norm = (rel or "").replace("\\", "/")
                return rel_norm.split("/")[0] if rel_norm else "(no file)"
            if gkey == "parent_dir":
                rel_norm = (rel or "").replace("\\", "/")
                return rel_norm.rsplit("/", 1)[0] if "/" in rel_norm else "(root)"
            if gkey == "file":
                return rel or "(no file)"
            if gkey.startswith("metadata:"):
                key = gkey.split(":", 1)[1]
                return "(missing)" if key not in md else str(md.get(key))
            return "(unknown)"

        def _counts(filtered_full, gkey, type_by_id, cap):
            groups: dict[str, int] = {}
            for t in filtered_full:
                eid, name, fid, rel, md = t[0], t[1], t[2], t[3], t[4]
                if gkey == "type":
                    key = type_by_id.get(eid, "(unknown)")
                else:
                    key = _group_key_for(gkey, name, rel, md)
                groups[key] = groups.get(key, 0) + 1
            ordered = sorted(groups.items(), key=lambda kv: (-kv[1], kv[0]))
            truncated = len(ordered) > max(1, cap)
            ordered = ordered[:max(1, cap)]
            return len(filtered_full), ordered, len(groups), truncated

        def _samples_for_groups(filtered_full, gkey, type_by_id):
            """Return {group_value: [sample rows]} (first N by entity_id asc)."""
            if samples <= 0:
                return {}
            buckets: dict[str, list[tuple]] = {}
            for t in filtered_full:
                eid, name, rel, md = t[0], t[1], t[3], t[4]
                key = type_by_id.get(eid, "(unknown)") if gkey == "type" else _group_key_for(gkey, name, rel, md)
                buckets.setdefault(key, []).append(t)
            result: dict[str, list[dict[str, Any]]] = {}
            for key, rows in buckets.items():
                rows_sorted = sorted(rows, key=lambda t: t[0])
                sample_rows: list[dict[str, Any]] = []
                for t in rows_sorted[:samples]:
                    eid, name, rel, md = t[0], t[1], t[3], t[4]
                    sample: dict[str, Any] = {
                        "entity_id": eid,
                        "name": name,
                        "entity_type": t[5],
                        "file": rel,
                        "start_line": t[6],
                        "end_line": t[7],
                    }
                    if sample_metadata_keys is not None:
                        meta, truncated = project_metadata(
                            md,
                            include_metadata=True,
                            metadata_keys=sample_metadata_keys,
                            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                        )
                        sample["metadata"] = meta
                        if truncated:
                            sample["metadata_truncated"] = truncated
                    sample_rows.append(sample)
                result[key] = sample_rows
            return result

        def _section(label, gkey, filtered_full, type_by_id, cap, filters_desc):
            total_matched, ordered, distinct, truncated = _counts(
                filtered_full, gkey, type_by_id, cap)
            sample_map = _samples_for_groups(filtered_full, gkey, type_by_id) if samples > 0 else {}
            groups_out: list[dict[str, Any]] = []
            for v, c in ordered:
                group_entry: dict[str, Any] = {"value": v, "count": c}
                if samples > 0:
                    group_entry["samples"] = sample_map.get(v, [])
                groups_out.append(group_entry)
            out: dict[str, Any] = {
                "group_by": gkey,
                "total_matched": total_matched,
                "groups": groups_out,
                "distinct_groups": distinct,
                "truncated": truncated,
            }
            if label:
                out["label"] = label
            if filters_desc is not None:
                out["filters_applied"] = filters_desc
            return out

        # ---- preset dispatch: the standard decision tables in one call ----
        if preset is not None:
            if preset == "stub_disposition":
                pending: list[dict[str, Any]] = [
                    {"key": "stub_resolution_state", "op": "eq", "value": "pending"}]
                preset_specs = [
                    {"label": "pending_by_name_last_segment", "entity_types": ["EXTERNAL_SYMBOL"],
                     "metadata_filters": pending, "group_by": "name_last_segment", "top_n": 30},
                    {"label": "pending_by_dir", "entity_types": ["EXTERNAL_SYMBOL"],
                     "metadata_filters": pending, "group_by": "dir", "top_n": 15},
                    {"label": "pending_by_resolution_state", "entity_types": ["EXTERNAL_SYMBOL"],
                     "group_by": "metadata:stub_resolution_state", "top_n": 10},
                    {"label": "first_party_collision_check", "entity_types": ["EXTERNAL_SYMBOL"],
                     "metadata_filters": pending, "name_globs": ["batho.*", "self.*", "db.*"],
                     "group_by": "name", "top_n": 30},
                ]
            elif preset == "domain_coverage":
                missing_domain: list[dict[str, Any]] = [{"key": "bsg.domain", "op": "missing"}]
                preset_specs = [
                    {"label": "missing_domain_by_top_dir", "metadata_filters": missing_domain,
                     "group_by": "dir", "top_n": 30},
                    {"label": "missing_domain_by_parent_dir", "metadata_filters": missing_domain,
                     "group_by": "parent_dir", "top_n": 30},
                    {"label": "missing_domain_by_type", "metadata_filters": missing_domain,
                     "group_by": "type", "top_n": 15},
                ]
            elif preset == "category_coverage":
                missing_cat: list[dict[str, Any]] = [{"key": "bsg.category", "op": "missing"}]
                preset_specs = [
                    {"label": "missing_category_by_dir", "metadata_filters": missing_cat,
                     "group_by": "dir", "top_n": 30},
                    {"label": "missing_category_by_type", "metadata_filters": missing_cat,
                     "group_by": "type", "top_n": 15},
                ]
            else:  # noise_paths — patterns built from the engine's own definition
                try:
                    from batho.modules.enrich.gap_report import noise_sets
                    markers, suffixes = noise_sets()
                except Exception as exc:
                    LOGGER.warning(
                        "profile_entities_noise_sets_unavailable",
                        error_type=type(exc).__name__,
                    )
                    markers, suffixes = (), ()
                noise_pats = [f"*{m}*" if m.endswith("/") else f"*{m}" for m in markers]
                noise_pats += [f"*{s}" for s in suffixes]
                preset_specs = [
                    {"label": "noise_unquarantined_by_dir", "file_patterns": noise_pats,
                     "group_by": "dir", "top_n": 15},
                    {"label": "noise_unquarantined_by_type", "file_patterns": noise_pats,
                     "group_by": "type", "top_n": 10},
                ]
            sections = []
            for spec in preset_specs:
                filt, tids = _walk(
                    spec.get("entity_types"), spec.get("file_patterns"),
                    spec.get("name_globs"), spec.get("metadata_filters"),
                    bool(spec.get("include_quarantined", include_quarantined)))
                sections.append(_section(
                    spec["label"], spec["group_by"], filt, tids,
                    int(spec.get("top_n", top_n)),
                    {k: spec.get(k) for k in
                     ("entity_types", "file_patterns", "name_globs", "metadata_filters")}))
            structured = {
                "sections": sections,
                "total_rows": total_rows,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "preset": preset,
                    **({"samples_requested": samples} if samples > 0 else {}),
                },
            }
            sec_lines = []
            for s in sections:
                top = "\n".join(f"  - {g['value']}: {g['count']}" for g in s["groups"][:10])
                # Task: caps must be VISIBLE in text — a silent top-10 reads
                # as a broken formatter (the 3rd-run "omitting rows" report).
                cap_note = (
                    f", showing top {len(s['groups'])} of {s['distinct_groups']} distinct"
                    f" — TRUNCATED (raise top_n or narrow filters)"
                    if s["truncated"] else ""
                )
                sec_lines.append(
                    f"### {s['label']} (matched {s['total_matched']}{cap_note})\n{top}")
            res = ToolResult(
                content=[TextContent(type="text", text=(
                    f"## Profile preset '{preset}' — {len(sections)} sections "
                    f"of {total_rows} rows\n\n" + "\n\n".join(sec_lines)))],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        # ---- multi-group_by: one shared walk, one section per key ----------
        if len(group_keys) > 1:
            filtered_full, type_by_id = _walk(
                entity_types, file_patterns, name_globs, metadata_filters, include_quarantined)
            sections = [
                _section(None, k, filtered_full, type_by_id, top_n, None)
                for k in group_keys
            ]
            structured = {
                "sections": sections,
                "total_rows": total_rows,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "group_by": group_keys,
                    "filters_applied": {
                        "entity_types": entity_types,
                        "file_patterns": file_patterns,
                        "name_globs": name_globs,
                        "metadata_filters": metadata_filters,
                        "include_quarantined": include_quarantined,
                    },
                    **({"samples_requested": samples} if samples > 0 else {}),
                },
            }
            sec_lines = [
                f"### group_by={s['group_by']} (matched {s['total_matched']})\n"
                + "\n".join(f"  - {g['value']}: {g['count']}" for g in s["groups"][:10])
                for s in sections
            ]
            res = ToolResult(
                content=[TextContent(type="text", text=(
                    f"## Profile — {len(group_keys)} sections of {total_rows} rows\n\n"
                    + "\n\n".join(sec_lines)))],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        # ---- single group_by: original shape, unchanged ---------------------
        filtered_full, type_by_id = _walk(
            entity_types, file_patterns, name_globs, metadata_filters, include_quarantined)
        total_matched, ordered, distinct_groups, truncated = _counts(
            filtered_full, group_keys[0], type_by_id, top_n)

        single_groups: list[dict[str, Any]] = []
        single_sample_map = (
            _samples_for_groups(filtered_full, group_keys[0], type_by_id)
            if samples > 0 else {}
        )
        for v, c in ordered:
            group_entry: dict[str, Any] = {"value": v, "count": c}
            if samples > 0:
                group_entry["samples"] = single_sample_map.get(v, [])
            single_groups.append(group_entry)
        structured = {
            "total_matched": total_matched,
            "total_rows": total_rows,
            "groups": single_groups,
            "distinct_groups": distinct_groups,
            "truncated": truncated,
            "meta": {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "group_by": group_keys[0],
                "filters_applied": {
                    "entity_types": entity_types,
                    "file_patterns": file_patterns,
                    "name_globs": name_globs,
                    "metadata_filters": metadata_filters,
                    "include_quarantined": include_quarantined,
                },
                **({"samples_requested": samples} if samples > 0 else {}),
            },
        }
        # Text shows what top_n asked for (capped at 30 text lines for
        # context hygiene) — a hardcoded top-15 made higher top_n values
        # look like a broken cap (the 3rd-run report).
        text_cap = min(len(ordered), max(1, top_n), 30)
        top_lines = "\n".join(f"- {v}: {c}" for v, c in ordered[:text_cap])
        cap_note = ""
        if truncated or len(ordered) > text_cap:
            cap_note = (
                f" — showing top {text_cap} of {distinct_groups} distinct in text"
                f" (full top {len(ordered)} in structured_content.groups)"
                f" — TRUNCATED (raise top_n or narrow filters)"
            )
        res = ToolResult(
            content=[TextContent(type="text",
                                 text=f"## Profile — {total_matched} matched of {total_rows} rows (group_by={group_keys[0]}){cap_note}\n\n{top_lines}")],
            structured_content=structured,
        )
        return _inject_banner(res, repo_name)
