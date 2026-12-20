"""batho/mcp/tools_impl/community_tools.py — legacy registration for get_communities"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    check_artifact_for_repo,
    pagination_block,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.graph_builder import estimate_tokens
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import GET_COMMUNITIES_OUTPUT_SCHEMA
from batho.modules.storage.arrow_bundle.paths import review_dir

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.community_tools")


def register_community_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Get Communities",
        output_schema=tool_output_schema(GET_COMMUNITIES_OUTPUT_SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_communities(
        repo: str | None = None,
        detail: str = "summary",
        community_ids: list[int] | None = None,
        include_absorbed: bool = False,
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get the community bundle for a repo: summary rows, evidence cards, merge/split candidates, or full member lists.

        USE in refinement Phase 5: detail="summary" for the partition overview
        + bundle hash + config echo; detail="cards" for the per-community
        evidence cards (with member_digest anchors) that labelling and merge
        adjudication read; detail="candidates" for the grey-band/oversized/
        tiny worklist; detail="members" (with community_ids) for the exact
        member entity ids that split partitions must cover. DO NOT USE for
        single-entity lookup (use get_entity) or refinement-loop state (use
        refine_report). Returns typed sections; member lists and card sets
        are token-capped with an explicit truncated flag.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            detail: Which view: 'summary' (default), 'cards', 'candidates', or 'members'.
            community_ids: Optional community-id filter (cards/members). REQUIRED for detail='members'.
            include_absorbed: Include communities absorbed by merges (default False — live rows only).
            max_tokens: Maximum tokens for the content field. Default: 25000.
        """
        allowed_details = ("summary", "cards", "candidates", "members")
        if detail not in allowed_details:
            return err(
                f"Unknown detail '{detail}'.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed details: {list(allowed_details)}.",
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
        root = Path(entry.path).resolve() if entry else Path(repo_name)

        table = reader.read_table("communities")
        if table.num_rows == 0:
            return err("No communities found in the artifact.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first — communities are detected at build time.")
        rows = table.to_pylist()
        if not include_absorbed:
            rows = [r for r in rows if r.get("absorbed_into") is None]
        rows.sort(key=lambda r: (-int(r.get("entity_count") or 0), int(r.get("community_id") or 0)))
        by_id = {int(r["community_id"]): r for r in rows}

        if community_ids:
            unknown = [cid for cid in community_ids if int(cid) not in by_id]
            if unknown:
                return err(
                    f"Unknown community ids: {unknown}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Valid ids are 0..{max(by_id)} (live rows; pass include_absorbed=true for absorbed ones).",
                )

        from batho.modules.graph.community_decisions import compute_member_digest

        def _parent_label(r: dict[str, Any]) -> str | None:
            pid = r.get("parent_id")
            if pid is None:
                return None
            parent = by_id.get(int(pid)) or {}
            return parent.get("llm_label") or parent.get("heuristic_label")

        def _dominant_dirs(r: dict[str, Any], top: int = 3) -> list[str]:
            counts: dict[str, int] = {}
            for fp in r.get("file_paths") or []:
                d = str(fp).replace("\\", "/").rsplit("/", 1)[0]
                # Repo-relative: strip the checkout prefix when present.
                if d.startswith(str(root)):
                    d = d[len(str(root)):] or "/"
                counts[d] = counts.get(d, 0) + 1
            return [d for d, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]]

        def _bundle_file(name: str) -> list[dict[str, Any]] | None:
            path = review_dir(root) / name
            if not path.is_file():
                return None
            out = []
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line:
                        out.append(json.loads(line))
            except (OSError, ValueError) as exc:
                LOGGER.debug(
                    "get_communities_bundle_read_failed",
                    file=name,
                    error_type=type(exc).__name__,
                )
                return None
            return out or None

        meta_block = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "total_live": len(rows),
            "detail": detail,
        }

        def _tok_guard(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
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

        if detail == "summary":
            bundle_cards = _bundle_file("communities.jsonl")
            digest_by_id = {int(c["community_id"]): c.get("member_digest") for c in bundle_cards} if bundle_cards else {}
            summary_rows = []
            for r in rows:
                cid = int(r["community_id"])
                digest = digest_by_id.get(cid)
                if digest is None:
                    digest = compute_member_digest(r.get("member_entity_ids") or [])
                summary_rows.append({
                    "community_id": cid,
                    "label": r.get("llm_label") or r.get("heuristic_label") or r.get("name"),
                    "level": r.get("level"),
                    "parent": _parent_label(r),
                    "entity_count": int(r.get("entity_count") or 0),
                    "file_count": int(r.get("file_count") or 0),
                    "dominant_dirs": _dominant_dirs(r),
                    "member_digest": digest,
                })
            candidate_files = _bundle_file("candidates.jsonl")
            candidate_counts: dict[str, int] = {}
            for c in candidate_files or []:
                kind = str(c.get("kind", "?"))
                candidate_counts[kind] = candidate_counts.get(kind, 0) + 1
            config_echo = {}
            try:
                from batho.core.config.loader import get_config_with_root
                cd = (get_config_with_root(root).get("community_detection") or {})
                if hasattr(cd, "model_dump"):
                    cd = cd.model_dump()
                config_echo = {
                    "algorithm": cd.get("algorithm"),
                    "seed": cd.get("seed"),
                    "max_cluster_size": cd.get("max_cluster_size"),
                    "min_community_entities": cd.get("min_community_entities"),
                    "domain_grouping": cd.get("domain_grouping"),
                }
            except Exception as exc:
                LOGGER.debug(
                    "get_communities_config_echo_failed",
                    error_type=type(exc).__name__,
                )
                config_echo = {}
            runs = reader.get_all_runs()
            bundle_hash = None
            if runs:
                cr_row = reader.get_run_artifacts(runs[-1].get("run_uuid") or "") or {}
                try:
                    cr_raw = cr_row.get("community_review_json")
                    cr = json.loads(cr_raw) if cr_raw else None
                except (ValueError, TypeError) as exc:
                    LOGGER.debug(
                        "get_communities_review_json_invalid",
                        error_type=type(exc).__name__,
                    )
                    cr = None
                bundle_hash = (cr or {}).get("bundle_hash")
            if not bundle_hash:
                # Watcher/apply runs may not carry the community payload —
                # fall back to the review bundle's stats.json (regenerated at
                # every lifecycle command).
                stats_path = review_dir(root) / "stats.json"
                if stats_path.is_file():
                    try:
                        stats = json.loads(stats_path.read_text(encoding="utf-8"))
                        bundle_hash = stats.get("bundle_hash")
                    except (OSError, ValueError) as exc:
                        LOGGER.debug(
                            "get_communities_stats_read_failed",
                            error_type=type(exc).__name__,
                        )
                        bundle_hash = None
            structured = {
                "communities": summary_rows,
                "total": len(summary_rows),
                "bundle_hash": bundle_hash,
                "config": config_echo,
                "candidate_counts": candidate_counts,
                "candidates_available": candidate_files is not None,
                "meta": {
                    **meta_block,
                    "section": "summary",
                    "pagination": pagination_block(
                        limit=len(summary_rows),
                        offset=0,
                        total=len(summary_rows),
                        returned=len(summary_rows),
                    ),
                },
            }
            lines = [f"## Communities — {repo_name}", ""]
            for r in summary_rows[:12]:
                lines.append(f"- #{r['community_id']} {r['label']} — {r['entity_count']} entities / {r['file_count']} files (L{r['level']})")
            if len(summary_rows) > 12:
                lines.append(f"- … {len(summary_rows) - 12} more (structured payload carries all)")
            lines.append(f"- bundle: `{bundle_hash or '—'}` · candidates: {candidate_counts or 'none'}")
            res = ToolResult(content=[TextContent(type="text", text="\n".join(lines))], structured_content=structured)
            return _inject_banner(res, repo_name)

        if detail == "cards":
            bundle_cards = _bundle_file("communities.jsonl")
            if bundle_cards is not None:
                wanted = set(int(c) for c in community_ids) if community_ids else None
                selected = [c for c in bundle_cards if wanted is None or int(c.get("community_id", -1)) in wanted]
            else:
                selected = []
                for r in rows:
                    cid = int(r["community_id"])
                    if community_ids and cid not in set(community_ids):
                        continue
                    selected.append({
                        "community_id": cid,
                        "heuristic_label": r.get("heuristic_label"),
                        "level": r.get("level"),
                        "parent_label": _parent_label(r),
                        "entity_count": int(r.get("entity_count") or 0),
                        "file_count": int(r.get("file_count") or 0),
                        "dominant_dirs": _dominant_dirs(r, top=6),
                        "file_names": [str(fp).rsplit("/", 1)[-1] for fp in (r.get("file_paths") or [])[:10]],
                        "top_entities": [{"name": n, "type": None} for n in (r.get("top_entities") or [])[:12]],
                        "edge_profile": None,
                        "member_digest": compute_member_digest(r.get("member_entity_ids") or []),
                        "derived": True,
                    })
            matched_total = len(selected)
            selected, truncated = _tok_guard(selected)
            structured = {
                "cards": selected,
                "total": matched_total,
                "truncated": truncated,
                "meta": {
                    **meta_block,
                    "section": "cards",
                    "pagination": pagination_block(
                        limit=len(selected) if truncated else matched_total,
                        offset=0,
                        total=matched_total,
                        returned=len(selected),
                    ),
                },
            }
            res = ToolResult(content=[TextContent(type="text", text=f"## Community cards — {len(selected)} (truncated: {truncated})")], structured_content=structured)
            return _inject_banner(res, repo_name)

        if detail == "candidates":
            candidate_files = _bundle_file("candidates.jsonl")
            candidate_count = len(candidate_files or [])
            structured = {
                "candidates": candidate_files or [],
                "total": candidate_count,
                "candidates_available": candidate_files is not None,
                "meta": {
                    **meta_block,
                    "section": "candidates",
                    "pagination": pagination_block(
                        limit=candidate_count,
                        offset=0,
                        total=candidate_count,
                        returned=candidate_count,
                    ),
                },
            }
            note = "" if candidate_files is not None else "\n\nReview bundle not found — run a lifecycle command (build/patch/apply) to regenerate."
            res = ToolResult(
                content=[TextContent(type="text", text=f"## Community candidates — {len(candidate_files or [])}{note}")],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        # detail == "members"
        if not community_ids:
            return err("detail='members' requires community_ids.",
                         error_type=CLIENT_ERROR,
                         hint="Pass the community ids to partition (never request all members at once).")
        member_rows = []
        truncated = False
        budget = max(1000, max_tokens)
        used = 0
        requested_ids = sorted(set(int(c) for c in community_ids))
        for cid in requested_ids:
            ids = list(by_id[cid].get("member_entity_ids") or [])
            item = {"community_id": cid, "member_count": len(ids), "member_ids": ids}
            cost = estimate_tokens(json.dumps(item, default=str))
            if member_rows and used + cost > budget:
                truncated = True
                break
            member_rows.append(item)
            used += cost
        member_total = len(requested_ids)
        structured = {
            "members": member_rows,
            "total": member_total,
            "truncated": truncated,
            "meta": {
                **meta_block,
                "section": "members",
                "pagination": pagination_block(
                    limit=len(member_rows) if truncated else member_total,
                    offset=0,
                    total=member_total,
                    returned=len(member_rows),
                ),
            },
        }
        hint = "Narrow community_ids to fit the token budget." if truncated else None
        res = ToolResult(content=[TextContent(type="text", text=f"## Community members — {len(member_rows)} communities (truncated: {truncated})")], structured_content=structured)
        if hint:
            if isinstance(res.structured_content, dict):
                res.structured_content.setdefault("meta", {})["hint"] = hint
        return _inject_banner(res, repo_name)
