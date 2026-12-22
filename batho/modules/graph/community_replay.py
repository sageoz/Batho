"""batho/modules/graph/community_replay — refinement replay (spec-03 Phase C).

After every community regeneration, replays the agent decisions journal
onto the fresh rows. Identity is membership, never ids: since communities
partition entities, the rows covering any recorded membership are
determined — replay needs no fragment identities from the past.

Matching semantics:
- exact — labels match any non-absorbed row (leaf or interior parent)
  whose membership equals the recorded set; structural ops match the
  covering leaf partition exactly. A label recorded on an interior union
  row replays onto that row (payload target_role/target_level disambiguate
  duplicate memberships; legacy entries prefer leaf, then deepest level,
  then lowest id). For structural ops the covering rows' combined
  membership must equal the recorded set.
- fuzzy (labels only, opt-in) — one row whose Jaccard overlap with the
  recorded set meets ``overlap_threshold``. Merges/splits never replay
  fuzzy: a label is cosmetic, a structural mutation on a 90% guess is not.
- dead — no meaningful overlap; reported, never applied. Entries stay in
  the journal (structure may oscillate; pruning is manual).

Ordering: merges → splits → labels. Label anchors were computed on
post-merge memberships, so unions must exist before labels can match —
and splits re-partition before cosmetics attach. Within a type, journal
append order (chronological). Conflicting entries (overlapping target
memberships) skip the later one with a loud report entry.
"""

from __future__ import annotations

from typing import Any

import structlog

LOGGER = structlog.get_logger(__name__)


def _live_leaf_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    has_children = {r.get("parent_id") for r in rows if r.get("parent_id") is not None}
    return [
        r
        for r in rows
        if r.get("community_id") not in has_children and r.get("absorbed_into") is None
    ]


def _covering_rows(
    member_set: set[str],
    entity_to_row: dict[str, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """The distinct live-leaf rows covering a member set — determined by the
    partition, so no historical fragment identities are ever needed."""
    covering: dict[int, dict[str, Any]] = {}
    for eid in member_set:
        row = entity_to_row.get(eid)
        if row is not None:
            covering[row.get("community_id")] = row
    return covering


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def replay_refinements(
    rows: list[dict[str, Any]],
    journal_entries: list[dict[str, Any]],
    graph: Any = None,
    *,
    overlap_threshold: float = 1.0,
    min_size: int = 3,
    max_card_tokens: int = 200,
) -> dict[str, Any]:
    """Replay journal entries onto fresh community rows (mutated in place).

    Returns a report dict: per-entry outcomes plus counts —
    ``replayed``, ``replayed_fuzzy``, ``already_present``, ``dead``,
    ``conflict``, each a list of entry descriptors for visibility.

    After all ops complete, a re-derive pass (graph required) recomputes
    the full derived-field set on every touched row — merged absorbers,
    split children, split parents — with apply-identical semantics, so
    replayed artifacts are structurally equivalent to applied ones.
    """
    report: dict[str, Any] = {
        "replayed": [],
        "replayed_fuzzy": [],
        "already_present": [],
        "dead": [],
        "conflict": [],
        "skipped_ops": [],
        "counts": {"entries": len(journal_entries)},
    }
    if not journal_entries or not rows:
        report["counts"].update(replayed=0, dead=0)
        return report

    claimed: set[str] = set()  # entity ids claimed by a replayed structural op
    touched: set[int] = set()  # community ids needing the re-derive pass

    def rebuild_index() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        leaves = _live_leaf_rows(rows)
        e2r: dict[str, dict[str, Any]] = {}
        for row in leaves:
            for eid in row.get("member_entity_ids") or []:
                e2r[eid] = row
        return leaves, e2r

    def next_id() -> int:
        return max((int(r.get("community_id") or 0) for r in rows), default=-1) + 1

    def describe(entry: dict[str, Any], extra: str = "") -> str:
        base = f"{entry.get('op')}:{entry.get('member_digest', '')[:8]}"
        return f"{base} {extra}".strip()

    # PL-1 hardening (val_bpb spec): the worklist is built by partitioning
    # on the community ops ONLY — non-community journal ops (plugin_apply,
    # attempt, and any future kind) are counted as skipped, never replayed,
    # and never reported dead. The explicit filter below replaces the
    # former else-falls-through-to-label shape, which would have misrouted
    # an unknown op with non-empty member_ids into _replay_label.
    known_ops = ("merge", "split", "label")
    for entry in journal_entries:
        if entry.get("op") not in known_ops:
            report["skipped_ops"].append(
                f"{entry.get('op', 'unknown')}:"
                f"{str(entry.get('applied_at', ''))[:19]}"
            )
    ordered = (
        [e for e in journal_entries if e.get("op") == "merge"]
        + [e for e in journal_entries if e.get("op") == "split"]
        + [e for e in journal_entries if e.get("op") == "label"]
    )

    for entry in ordered:
        op = entry.get("op")
        recorded = set(str(m) for m in entry.get("member_ids") or [])
        if not recorded:
            report["dead"].append(describe(entry, "empty-membership"))
            continue

        leaves, e2r = rebuild_index()
        covering = _covering_rows(recorded, e2r)
        covered_union: set[str] = set()
        for row in covering.values():
            covered_union |= set(str(m) for m in row.get("member_entity_ids") or [])
        exact = bool(covering) and covered_union == recorded

        if op == "merge":
            outcome = _replay_merge(
                entry,
                rows,
                covering,
                recorded,
                exact,
                claimed,
                touched,
                report,
                describe,
            )
        elif op == "split":
            outcome = _replay_split(
                entry,
                rows,
                covering,
                recorded,
                exact,
                claimed,
                touched,
                next_id,
                min_size,
                report,
                describe,
            )
        elif op == "label":
            outcome = _replay_label(
                entry,
                rows,
                covering,
                recorded,
                exact,
                e2r,
                overlap_threshold,
                report,
                describe,
            )
        else:
            # Unreachable with the explicit worklist filter above — kept
            # defensive so a future op kind can never be misrouted into
            # _replay_label (PL-1 hardening).
            continue
        if outcome == "conflict":
            continue  # reported inside the handler
    mutated = bool(report["replayed"] or report["replayed_fuzzy"])
    if graph is not None and mutated:
        if touched:
            _rederive_touched(rows, touched, graph, min_size)
        _refresh_label_hashes(rows, graph, max_card_tokens)
    counts = {
        k: len(report[k])
        for k in (
            "replayed",
            "replayed_fuzzy",
            "already_present",
            "dead",
            "conflict",
            "skipped_ops",
        )
    }
    report["counts"].update(counts)
    LOGGER.info("refinement_replay", **report["counts"])
    return report


def _conflict_check(recorded: set[str], claimed: set[str]) -> bool:
    return bool(recorded & claimed)


def _replay_merge(
    entry, rows, covering, recorded, exact, claimed, touched, report, describe
) -> str:
    if _conflict_check(recorded, claimed):
        report["conflict"].append(describe(entry, "overlaps-prior-replay"))
        return "conflict"
    if not exact:
        report["dead"].append(describe(entry, "union-membership-changed"))
        return "dead"
    if len(covering) <= 1:
        # the union already exists as one row — structure already present
        report["already_present"].append(describe(entry))
        return "already_present"
    # unite: lowest community id becomes the absorber (deterministic)
    targets = sorted(covering.values(), key=lambda r: r.get("community_id", 0))
    into = targets[0]
    members_union: set[str] = set()
    for row in targets:
        members_union |= set(str(m) for m in row.get("member_entity_ids") or [])
    into["member_entity_ids"] = sorted(members_union)
    into["entity_count"] = len(members_union)
    for row in targets[1:]:
        row["absorbed_into"] = into.get("community_id")
    claimed.update(recorded)
    touched.add(into.get("community_id"))
    report["replayed"].append(describe(entry, f"into={into.get('community_id')}"))
    return "replayed"


def _replay_split(
    entry,
    rows,
    covering,
    recorded,
    exact,
    claimed,
    touched,
    next_id,
    min_size,
    report,
    describe,
) -> str:
    if _conflict_check(recorded, claimed):
        report["conflict"].append(describe(entry, "overlaps-prior-replay"))
        return "conflict"
    if not exact:
        report["dead"].append(describe(entry, "parent-membership-changed"))
        return "dead"
    sub_groups = entry.get("payload", {}).get("sub_groups") or []
    names = entry.get("payload", {}).get("names")
    want = sorted(sorted(str(x) for x in g) for g in sub_groups)
    # Idempotency, hoisted above the single-row gate: once a split has
    # replayed, its parent is interior and excluded from the live-leaf
    # index — the covering rows are then the ≥2 children. When those
    # covering rows all share one parent whose children partition exactly
    # into sub_groups, the split is already present.
    if covering:
        parent_ids = {r.get("parent_id") for r in covering.values()}
        if len(parent_ids) == 1:
            pid = next(iter(parent_ids))
            if pid is not None:
                existing = sorted(
                    sorted(str(x) for x in r.get("member_entity_ids") or [])
                    for r in rows
                    if r.get("parent_id") == pid
                )
                if existing == want:
                    report["already_present"].append(describe(entry))
                    return "already_present"
    if len(covering) != 1:
        # membership fragmented across several rows — the split target
        # doesn't exist as one row; re-splitting fragments is meaningless
        report["dead"].append(describe(entry, "target-not-single-row"))
        return "dead"
    target = next(iter(covering.values()))
    target_members = set(str(m) for m in target.get("member_entity_ids") or [])
    groups = [set(str(x) for x in g) for g in sub_groups]
    if not all(groups) or set().union(*groups) != target_members:
        report["dead"].append(describe(entry, "sub_groups-no-longer-partition"))
        return "dead"
    parent_id = target.get("community_id")
    for i, group in enumerate(groups):
        # Full schema field set initialized up front — no key may be absent
        # (file_count/is_singleton are non-nullable columns) — mirroring the
        # applier's split-child shape exactly; the post-replay re-derive
        # pass then fills apply-identical derived values.
        child: dict[str, Any] = {
            "community_id": next_id(),
            "parent_id": parent_id,
            "level": int(target.get("level") or 0) + 1,
            "member_entity_ids": sorted(group),
            "entity_count": len(group),
            "file_count": 0,
            "file_paths": [],
            "top_entities": [],
            "description": "",
            "is_singleton": len(group) < min_size,
            "name": (
                names[i]
                if names and i < len(names)
                else f"{target.get('name')} · {i + 1}"
            ),
            "heuristic_label": "",
            "absorbed_into": None,
            "llm_label": "",
            "label_source": "",
            "label_input_hash": "",
            "label_model": "",
        }
        rows.append(child)
        touched.add(child["community_id"])
        for eid in group:
            claimed.add(eid)
    # Apply parity (_rederive_interiors): the parent keeps the union of its
    # children's members — interior rows duplicate descendants by design and
    # are excluded from live-leaf coverage accounting, so no double-count.
    target["member_entity_ids"] = sorted(target_members)
    target["entity_count"] = len(target_members)
    touched.add(parent_id)
    report["replayed"].append(describe(entry, f"parent={parent_id}"))
    return "replayed"


def _row_role(row: dict[str, Any], has_children: set[Any]) -> str:
    return "interior" if row.get("community_id") in has_children else "leaf"


def _select_exact_label_target(
    matches: list[dict[str, Any]],
    payload: dict[str, Any],
    has_children: set[Any],
) -> dict[str, Any]:
    """Deterministic pick among non-absorbed rows with identical membership.

    New journal entries carry ``target_role``/``target_level`` and narrow the
    choice; legacy entries fall back to a documented total order: leaf rows
    first (partition identity / pre-fix behavior), then deepest level, then
    lowest community id.
    """
    candidates = list(matches)
    role = payload.get("target_role")
    if role not in ("leaf", "interior"):
        role = None
    if role is not None:
        narrowed = [r for r in candidates if _row_role(r, has_children) == role]
        if narrowed:
            candidates = narrowed
    level = payload.get("target_level")
    if isinstance(level, int) and not isinstance(level, bool):
        narrowed = [r for r in candidates if int(r.get("level") or 0) == level]
        if narrowed:
            candidates = narrowed
    return min(
        candidates,
        key=lambda r: (
            0 if _row_role(r, has_children) == "leaf" else 1,
            -(int(r.get("level") or 0)),
            int(r.get("community_id") or 0),
        ),
    )


def _replay_label(
    entry, rows, covering, recorded, exact, e2r, overlap_threshold, report, describe
) -> str:
    payload = dict(entry.get("payload", {}) or {})
    for meta_key in ("target_role", "target_level"):
        if meta_key not in payload and meta_key in entry:
            payload[meta_key] = entry[meta_key]
    name = payload.get("name")
    if not name:
        report["dead"].append(describe(entry, "empty-label"))
        return "dead"
    non_absorbed = [r for r in rows if r.get("absorbed_into") is None]
    has_children = {r.get("parent_id") for r in rows if r.get("parent_id") is not None}
    # Exact first: every non-absorbed row, interior parents included — a
    # parent row's membership is the union of its descendants, so a label
    # recorded before/after a split stays replayable onto that row.
    exact_matches = [
        row
        for row in non_absorbed
        if {str(m) for m in row.get("member_entity_ids") or []} == recorded
    ]
    target_row = None
    fuzzy = False
    if exact_matches:
        target_row = _select_exact_label_target(exact_matches, payload, has_children)
    elif exact:
        # Recorded membership = union of several leaf rows, but no single
        # row (interior or leaf) carries it — the labelled whole is gone.
        report["dead"].append(describe(entry, "membership-fragmented"))
        return "dead"
    elif overlap_threshold < 1.0:
        # fuzzy: best single-row Jaccard over all non-absorbed rows sharing
        # any member (interior rows participate for the same union reason).
        candidates = [
            row
            for row in non_absorbed
            if {str(m) for m in row.get("member_entity_ids") or []} & recorded
        ]
        role = payload.get("target_role")
        if role in ("leaf", "interior"):
            narrowed = [r for r in candidates if _row_role(r, has_children) == role]
            if narrowed:
                candidates = narrowed
        best_row, best_ratio, best_diff = None, 0.0, 0
        for row in sorted(candidates, key=lambda r: int(r.get("community_id") or 0)):
            members = {str(m) for m in row.get("member_entity_ids") or []}
            ratio = _jaccard(recorded, members)
            diff = len(members ^ recorded)
            if (
                best_row is None
                or ratio > best_ratio
                or (ratio == best_ratio and diff < best_diff)
            ):
                best_row, best_ratio, best_diff = row, ratio, diff
        if best_row is not None and best_ratio >= overlap_threshold:
            target_row, fuzzy = best_row, True
    if target_row is None:
        report["dead"].append(describe(entry, "no-matching-community"))
        return "dead"
    if target_row.get("llm_label") == name:
        report["already_present"].append(describe(entry))
        return "already_present"
    target_row["llm_label"] = name
    target_row["label_source"] = "agent:replay"
    key = "replayed_fuzzy" if fuzzy else "replayed"
    report[key].append(describe(entry, f"row={target_row.get('community_id')}"))
    return key


# ----------------------------------------------------------------------
# Post-replay re-derive pass — local mirror of the applier's derivation
# (community_decisions._Applier._rederive / _rederive_interiors /
# _refresh_label_hashes). Kept local per the replay/applier module
# boundary; unification is a later refactor. The recipe MUST stay
# field-identical to the applier so replayed and applied artifacts are
# structurally equivalent.
# ----------------------------------------------------------------------


def _rederive_row(row: dict[str, Any], graph: Any, min_size: int) -> None:
    """Re-derive count/path/top stats from the (new) member set."""
    members = sorted(set(row.get("member_entity_ids") or []))
    row["member_entity_ids"] = members
    entities = getattr(graph, "entities", {}) or {}
    files = sorted(
        {
            getattr(entities.get(eid), "file", "") or ""
            for eid in members
            if getattr(entities.get(eid), "file", "")
        }
    )
    row["entity_count"] = len([e for e in members if e in entities])
    row["file_count"] = len(files)
    row["file_paths"] = files

    def _degree(eid: str) -> int:
        try:
            return graph.degree_by_endpoint(eid)
        except Exception:
            return 0

    top = sorted(members, key=lambda e: (-_degree(e), e))[:10]
    row["top_entities"] = [
        getattr(entities[eid], "name", "") for eid in top if eid in entities
    ]
    row["description"] = (
        f"{row['entity_count']} entities across {row['file_count']} files. "
        f"Key: {', '.join(row['top_entities'][:5])}"
    )
    row["is_singleton"] = row["entity_count"] < min_size


def _rederive_touched(
    rows: list[dict[str, Any]],
    touched: set[int],
    graph: Any,
    min_size: int,
) -> None:
    """Interior rows re-union from their non-absorbed children (deepest
    first, mirroring the applier), then every touched row is re-derived."""
    by_id = {r.get("community_id"): r for r in rows}
    interior_ids = {r.get("parent_id") for r in rows if r.get("parent_id") is not None}
    interior_ids.discard(None)
    for iid in sorted(
        interior_ids,
        key=lambda i: (-(by_id[i].get("level") or 0), i),
    ):
        row = by_id[iid]
        children = [
            c
            for c in rows
            if c.get("parent_id") == iid and c.get("absorbed_into") is None
        ]
        union: set[str] = set()
        for child in children:
            union |= set(str(m) for m in child.get("member_entity_ids") or [])
        row["member_entity_ids"] = sorted(union)
        touched.add(iid)
    for cid in sorted(touched):
        row = by_id.get(cid)
        if row is not None:
            _rederive_row(row, graph, min_size)


def _refresh_label_hashes(
    rows: list[dict[str, Any]],
    graph: Any,
    max_card_tokens: int,
) -> None:
    """Stamp canonical card hashes after replay — the applier's recipe
    (parent-label context + edge profiles, parents before children) so
    replayed rows carry apply-identical ``label_input_hash`` values."""
    from batho.modules.graph.community_labels import (
        build_community_card,
        card_input_hash,
        community_edge_profiles,
    )

    by_id = {r.get("community_id"): r for r in rows}
    edge_profiles = community_edge_profiles(graph, rows)
    ordered = sorted(
        rows,
        key=lambda r: (r.get("level") or 0, r.get("community_id", 0)),
    )
    for row in ordered:
        parent = by_id.get(row.get("parent_id"))
        parent_label = (parent or {}).get("llm_label") or (parent or {}).get(
            "heuristic_label"
        )
        card = build_community_card(
            row,
            graph,
            parent_label,
            max_card_tokens,
            edge_profile=edge_profiles.get(row.get("community_id")),
        )
        row["label_input_hash"] = card_input_hash(card)


def replay_from_journal(
    rows: list[dict[str, Any]],
    bundle_dir: Any,
    community_cfg: dict[str, Any] | None,
    graph: Any = None,
) -> dict[str, Any] | None:
    """Wiring helper for the three regeneration paths (spec-03 C3/C4).

    Loads the agent journal for the artifact's repo and replays it onto
    fresh rows when ``community_detection.refinement_replay.enabled``.
    Never raises — replay is overlay enhancement, and a journal problem
    must never break a build. Returns the replay report or None when
    disabled/empty/failed. Whenever replay does not run, any stale
    ``last_replay.json`` is removed — a report may only exist for the
    replay that just ran.
    """
    from pathlib import Path

    report_file = None
    try:
        from batho.modules.agent_layer import AGENT_DIRNAME, JOURNAL_FILENAME
        from batho.modules.agent_layer.journal import read_journal_file

        if hasattr(community_cfg, "model_dump"):
            community_cfg = community_cfg.model_dump()
        if not isinstance(community_cfg, dict):
            community_cfg = {}
        agent_base = Path(bundle_dir).parent / AGENT_DIRNAME
        journal_file = agent_base / JOURNAL_FILENAME
        report_file = agent_base / REPLAY_REPORT_FILENAME

        replay_cfg = community_cfg.get("refinement_replay") or {}
        if hasattr(replay_cfg, "model_dump"):
            replay_cfg = replay_cfg.model_dump()
        if not isinstance(replay_cfg, dict):
            replay_cfg = {}
        if not bool(replay_cfg.get("enabled", True)):
            _clear_stale_report(report_file)
            return None
        threshold = float(replay_cfg.get("overlap_threshold", 1.0))
        min_size = int(community_cfg.get("min_community_entities", 3))
        max_card_tokens = int(community_cfg.get("max_card_tokens", 200))

        entries = read_journal_file(journal_file)
        if not entries:
            # No journal → no replay state. A stale report from an earlier
            # journal-bearing era must not masquerade as current truth.
            _clear_stale_report(report_file)
            return None
        report = replay_refinements(
            rows,
            entries,
            graph,
            overlap_threshold=threshold,
            min_size=min_size,
            max_card_tokens=max_card_tokens,
        )
        _persist_replay_report(report_file, report)
        return report
    except Exception as exc:
        LOGGER.warning("refinement_replay_failed", error=str(exc))
        if report_file is not None:
            _clear_stale_report(report_file)
        return None


def _clear_stale_report(report_file: Any) -> None:
    """Remove a persisted replay report left over from an earlier run —
    disabled, empty-journal, and failed replays leave no stale truth."""
    try:
        if report_file.exists():
            report_file.unlink()
    except OSError as exc:
        LOGGER.warning("replay_report_clear_failed", error=str(exc))


REPLAY_REPORT_FILENAME = "last_replay.json"


def _persist_replay_report(report_file: Any, report: dict[str, Any]) -> None:
    """Spec-03 C5: durable replay visibility. The review bundle reads this
    file so agents can check what replayed BEFORE re-adjudicating — the
    documented budget-wasting failure mode. Best-effort: persistence
    failure never fails the replay."""
    import json as _json
    from datetime import datetime, timezone

    try:
        payload = {
            "schema": "batho.agent_replay_report.v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "replayed": len(report.get("replayed", [])),
            "replayed_fuzzy": len(report.get("replayed_fuzzy", [])),
            "already_present": len(report.get("already_present", [])),
            "conflict": len(report.get("conflict", [])),
            "dead": len(report.get("dead", [])),
            "detail": {
                key: report.get(key, [])
                for key in ("replayed", "replayed_fuzzy", "conflict", "dead")
            },
        }
        tmp = report_file.with_suffix(".tmp")
        tmp.write_text(
            _json.dumps(payload, indent=2, sort_keys=True, default=str),
            encoding="utf-8",
        )
        tmp.replace(report_file)
    except Exception as exc:
        LOGGER.warning("replay_report_persist_failed", error=str(exc))


def read_replay_report(agent_base: Any) -> dict[str, Any] | None:
    """The persisted replay report for an agent dir, or None."""
    import json as _json
    from pathlib import Path

    path = Path(agent_base) / REPLAY_REPORT_FILENAME
    if not path.exists():
        return None
    try:
        payload = _json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    if payload.get("schema") != "batho.agent_replay_report.v1":
        return None
    return payload
