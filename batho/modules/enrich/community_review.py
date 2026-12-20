"""batho/modules/enrich/community_review.py — deterministic community review bundle.

Moved from the `batho communities export-review` CLI command: builds
`.batho/review/{communities,candidates}.jsonl + stats.json` at the end of
every build/patch (sharing the enrich stage's graph load) and renders the
Community Review section of `.batho/review/review.md` (written alongside
the bundle by `report.py`).

Read-only with respect to the artifact — `batho communities apply` remains
the only writer of community refinements (AGENTS.md Level-2 contract).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="enrich_community_review")

REVIEW_DIR = ".batho/review"


def _community_cfg(root: Path | None = None) -> dict:
    from batho.core.config.loader import get_config_cached, get_config_for_root

    cfg = get_config_for_root(root) if root is not None else get_config_cached()
    community_cfg = cfg.get("community_detection") or {}
    if hasattr(community_cfg, "model_dump"):
        community_cfg = community_cfg.model_dump()
    return community_cfg or {}


def _candidate_summary_rows(
    candidates: list[dict], k: int = 5
) -> list[dict]:
    """First ``k`` candidates as structured ``{kind, community_ids, reason}``
    rows (spec C4). Candidates arrive deterministically ordered from
    ``build_candidates`` — tiny/oversized by community id, then affinity
    pairs by affix — so the slice is deterministic."""
    out: list[dict] = []
    for c in candidates[:k]:
        kind = c.get("kind")
        if kind == "name_affinity_pair":
            ids = [c.get("a"), c.get("b")]
            names = " / ".join(
                f'"{n}"' for n in (c.get("names") or [])[:2]
            )
            reason = f"shared affix `{c.get('shared_affix', '')}` ({names})"
        elif kind == "oversized_community":
            ids = [c.get("community_id")]
            reason = (
                f"{c.get('entity_count', 0)} entities / "
                f"{c.get('file_count', 0)} files — exceeds max_cluster_size"
            )
        elif kind == "tiny_community":
            ids = [c.get("community_id")]
            reason = (
                f"{c.get('entity_count', 0)} entities "
                "— below min_community_entities"
            )
        else:
            ids = []
            reason = ""
        out.append({"kind": kind, "community_ids": ids, "reason": reason})
    return out


def build_community_review_bundle(
    root: Path,
    *,
    db: Any = None,
    rows: list[dict] | None = None,
    graph: Any = None,
    out_dir: Path | None = None,
) -> dict | None:
    """Build + write the review bundle; return the review.md summary payload.

    ``rows``/``graph`` may be supplied by callers that already hold them
    (the enrich report stage shares one graph load across reports).
    A zero-row state still writes a valid empty bundle (communities: 0,
    candidates: 0) so files from an earlier community-bearing run can't
    survive as stale evidence. Byte-stable output (orjson OPT_SORT_KEYS,
    tmp+rename writes). Best-effort by contract: callers wrap failures —
    this never fails a build.
    """
    import orjson

    from batho.mcp.community_summaries import load_communities
    from batho.modules.graph.community_decisions import (
        build_candidates,
        compute_bundle_hash,
        compute_member_digest,
    )
    from batho.modules.graph.community_labels import (
        build_community_card,
        community_edge_profiles,
    )
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle

    if db is None:
        db = BathoBundle(root)
    if rows is None:
        rows = load_communities(db.artifact_dir)
    if not rows:
        # Zero-community state (detection disabled, empty graph, or nothing
        # clustered): still regenerate the bundle — otherwise files from an
        # earlier community-bearing run survive and masquerade as current.
        # Graph access below is row-driven, so None is safe for empty rows.
        rows = []
    if graph is None and rows:
        from batho.orchestrator.shared import load_graph_from_artifact

        run_uuid = db.get_latest_run_id()
        internal = db.get_run_internal_id(run_uuid) if run_uuid else None
        if internal is not None:
            graph, _views, _tracking, _eid = load_graph_from_artifact(
                db, internal, root, include_storage=False
            )

    community_cfg = _community_cfg(root)
    max_card_tokens = int(
        community_cfg.get("max_card_tokens", 200)
    )
    if out_dir is None:
        out_dir = root / REVIEW_DIR
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    review_rows = [r for r in rows if r.get("absorbed_into") is None]
    by_id = {r.get("community_id"): r for r in review_rows}
    edge_profiles = community_edge_profiles(graph, review_rows)
    cards = []
    for cid in sorted(by_id):
        row = by_id[cid]
        parent = by_id.get(row.get("parent_id"))
        card = build_community_card(
            row,
            graph,
            (parent or {}).get("llm_label") or (parent or {}).get("heuristic_label"),
            max_card_tokens,
            edge_profile=edge_profiles.get(cid),
            root=root,
        )
        # Spec-03 E1: the v2 authoring anchor. Agents cannot hand-compute
        # membership digests — echoing it here is what makes v2 decisions
        # files authorable from review-bundle content alone.
        card["member_digest"] = compute_member_digest(
            row.get("member_entity_ids") or []
        )
        cards.append(card)

    candidates = build_candidates(
        review_rows,
        graph,
        min_community_entities=int(
            community_cfg.get("min_community_entities", 3)
        ),
        max_cluster_size=int(community_cfg.get("max_cluster_size", 50)),
        root=root,
    )
    bundle_hash = compute_bundle_hash(rows, graph, max_card_tokens)

    def _dumps(obj) -> bytes:
        return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS)

    # Spec-03 C5: replay visibility — the agent must see what the journal
    # re-applied at the last regeneration BEFORE re-adjudicating anything.
    replay_summary = None
    try:
        from batho.modules.agent_layer import agent_dir
        from batho.modules.graph.community_replay import read_replay_report

        report = read_replay_report(agent_dir(root))
        if report is not None:
            replay_summary = {
                "generated_at": report.get("generated_at"),
                "replayed": report.get("replayed", 0),
                "replayed_fuzzy": report.get("replayed_fuzzy", 0),
                "already_present": report.get("already_present", 0),
                "conflict": report.get("conflict", 0),
                "dead": report.get("dead", 0),
                "dead_detail": (report.get("detail") or {}).get("dead") or [],
                "conflict_detail": (report.get("detail") or {}).get("conflict") or [],
            }
    except Exception as exc:
        # Best-effort like its neighbors, but never silent — a failed
        # replay-read drops the replay table from review.md, the C5
        # visibility mechanism.
        LOGGER.warning("community_review_replay_read_failed", error=str(exc))
        replay_summary = None

    stats = {
        "bundle_hash": bundle_hash,
        "communities": len(cards),
        "candidates": len(candidates),
        "refinement_replay": replay_summary,
        "config": {
            "algorithm": community_cfg.get("algorithm", "leiden"),
            "seed": community_cfg.get("seed", 0xDEADBEEF),
            "max_cluster_size": community_cfg.get("max_cluster_size", 50),
            "min_community_entities": community_cfg.get(
                "min_community_entities", 3
            ),
        },
    }
    payloads = (
        ("communities.jsonl", b"\n".join(_dumps(c) for c in cards) + b"\n"),
        ("candidates.jsonl", b"\n".join(_dumps(c) for c in candidates) + b"\n"),
        ("stats.json", _dumps(stats) + b"\n"),
    )
    for name, payload in payloads:
        tmp = out_dir / f".{name}.tmp"
        tmp.write_bytes(payload)
        tmp.replace(out_dir / name)

    kind_counts = Counter(c.get("kind") for c in candidates)
    top_candidates = _candidate_summary_rows(candidates)
    try:
        out_dir_rel = str(out_dir.relative_to(root))
    except ValueError:
        out_dir_rel = str(out_dir)

    return {
        "bundle_hash": bundle_hash,
        "communities": len(cards),
        "candidates": len(candidates),
        "candidate_kinds": dict(sorted(kind_counts.items())),
        "top_candidates": top_candidates,
        "refinement_replay": replay_summary,
        "out_dir": str(out_dir),
        "out_dir_rel": out_dir_rel,
        "config": stats["config"],
    }


def render_community_section(bundle: dict | None) -> str:
    """Community Review section — review.md (canonical layout:
    docs-local/enrich-report-overview-review/example-review.md)."""
    lines = ["## Community Review", ""]
    if not bundle:
        lines += [
            "_no community review bundle — communities disabled or bundle "
            "generation failed for this run; see logs for "
            "`community_review_failed`._",
            "",
        ]
        return "\n".join(lines) + "\n"
    lines += [
        "| bundle_hash | communities | candidates | regenerated |",
        "|---|---|---|---|",
        f"| `{bundle['bundle_hash']}` | {bundle['communities']} "
        f"| {bundle['candidates']} | every build/patch |",
        "",
    ]
    replay = bundle.get("refinement_replay")
    if replay:
        lines += [
            "**Refinement replay** (spec-03 — agent journal re-applied at last regeneration)",
            "",
            "| replayed | fuzzy | already present | conflict | dead |",
            "|---|---|---|---|---|",
            f"| {replay['replayed']} | {replay['replayed_fuzzy']} "
            f"| {replay['already_present']} | {replay['conflict']} | {replay['dead']} |",
            "",
        ]
        dead = replay.get("dead_detail") or []
        if dead:
            lines.append("Dead entries (membership genuinely changed — re-adjudicate these only):")
            lines.append("")
            for d in dead[:10]:
                lines.append(f"- {d}")
            lines.append("")
        conflict = replay.get("conflict_detail") or []
        if conflict:
            lines.append("Conflicts (overlapping prior decisions — manual adjudication needed):")
            lines.append("")
            for c in conflict[:10]:
                lines.append(f"- {c}")
            lines.append("")
    kinds = bundle.get("candidate_kinds") or {}
    if kinds:
        lines += ["| candidate kind | count |", "|---|---|"]
        for k, n in kinds.items():
            lines.append(f"| {k} | {n} |")
        lines.append("")
    top = bundle.get("top_candidates") or []
    if top:
        lines += [
            "**Top candidates**",
            "",
            "| kind | communities | reason |",
            "|---|---|---|",
        ]
        for c in top:
            ids = ", ".join(f"#{i}" for i in (c.get("community_ids") or []))
            lines.append(
                f"| `{c.get('kind')}` | {ids} | {c.get('reason', '')} |"
            )
        lines.append("")
    out_dir = bundle.get("out_dir_rel") or REVIEW_DIR
    lines += [
        "**Bundle files** (agent workflow)",
        "",
        "| file | contents |",
        "|---|---|",
        f"| `{out_dir}/communities.jsonl` "
        f"| {bundle['communities']} community cards |",
        f"| `{out_dir}/candidates.jsonl` "
        f"| {bundle['candidates']} merge/split candidates |",
        f"| `{out_dir}/stats.json` | bundle_hash + config echo |",
        "",
        "**Apply decisions**",
        "",
        "```bash",
        "batho communities apply",
        "```",
        "",
        "> Reads `.batho/agent/decisions/decisions.json` by default — pass "
        "a path explicitly only for a decisions file kept elsewhere "
        "(`batho communities apply path/to/decisions.json`).",
        "",
        "> `bundle_hash` is a row-structural digest: it changes only when "
        "community structure changes (membership, labels, merges, splits) — "
        "a rebuild over unchanged structure keeps the same hash. Pending "
        "`decisions.json` survives rebuilds that don't touch communities; "
        "when it does go stale, the apply-time error prints the current hash "
        "to re-key against.",
        "",
    ]
    cfg = bundle.get("config") or {}
    if cfg:
        cfg_str = " · ".join(f"{k}={v}" for k, v in sorted(cfg.items()))
        lines += [f"_config: {cfg_str}_", ""]
    return "\n".join(lines) + "\n"
