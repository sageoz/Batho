"""Deterministic community labeling (T4).

Assigns each Community a `heuristic_label` via an ordered fallback chain —
first hit wins:

1. Dominant parent directory of member files, skipping generic names
   (`community.generic_dir_blocklist`) → title-cased.
2. c-TF-IDF over identifier tokens (snake_case/camelCase/PascalCase/kebab-case
   → token multiset); tokens frequent in-cluster but rare across other
   communities win; label = top 2–3 terms.
3. Longest common identifier prefix or suffix (>=4 chars) across member names.
4. Highest-degree member name (hub naming).
5. `Community_<id>`.

Deterministic rules only — no LLM. Classless languages (go, c, lua) rely on
tiers 1/2/4 rather than class names.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from batho.core.schemas import Entity
    from batho.modules.graph.community import Community

# Name hash suffixes like `get_entity_[800748]` / `foo_<ab12cd>` must not leak
# into labels. Matches the emitter's form — `_[a-fA-F0-9]+` of ANY length and
# mixed case (e.g. `name_[80AB]`, `name_[abc123]`; see
# scope_manager._PARAM_HASH_PATTERN) — plus the `<...>` variant.
_HASH_SUFFIX = re.compile(r"_[\[<][a-fA-F0-9]+[\]>]$")
_TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9]+")

# bsg.* keys whose values are run-scoped nonces — excluded from card
# dominant_metadata so card_input_hash stays stable across rebuilds.
_CARD_VOLATILE_META_KEYS = frozenset({"bsg.index_id"})
# bsg.* keys excluded as low-signal bulk: `bsg.rules` is rule provenance
# (long rule-name strings shared by nearly every entity), not semantic
# evidence — the tags those rules emit (domain/category/service_tag/…)
# already appear as their own keys, and the provenance list crowded real
# evidence (top entity names) out of the card token budget.
_CARD_NOISY_META_KEYS = frozenset({"bsg.rules"})
# Agent-facing paths (card dominant_dirs, candidate file_paths) keep only
# their trailing segments after root-normalization — see display_path.
_CARD_DIR_TAIL_SEGMENTS = 3
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_ROOT_DIR_LABEL: str = "Root"


def _resolve_root(root: Path | None = None) -> Path | None:
    """Resolve the root to normalize against: explicit → active → None.

    Callers without an active root (direct ``detect_communities`` tests,
    embedders) degrade gracefully instead of raising: relative paths stay
    usable and absolute paths outside any known root are never treated as
    repo-relative directory evidence.
    """
    if root is not None:
        return Path(root)
    from batho.core.config.loader import ConfigRootNotSetError, get_active_root

    try:
        return get_active_root()
    except ConfigRootNotSetError:
        return None


def _root_relative_path(path: str, root: Path | None) -> str | None:
    """Repo-relative path for paths under ``root`` or already relative.

    Returns ``None`` for an absolute path that cannot be proven to live
    under the root — callers degrade (skip directory evidence) rather than
    leak machine-specific checkout segments.
    """
    if not path:
        return ""
    p = Path(path)
    if not p.is_absolute():
        return p.as_posix()
    if root is None:
        return None
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        pass
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def display_path(path: str, root: Path | None = None) -> str:
    """Root-relative, tail-truncated path for cards and agent-facing rows.

    Community rows carry ABSOLUTE file paths (ingest-time ``ent.file`` —
    community.py ``_build_community``). The checkout prefix is
    machine-specific: leaking it into cards, ``card_input_hash``, or
    ``candidates.jsonl`` breaks cross-machine label carry-forward and the
    decisions staleness gate. Normalize against the active root
    (``get_active_root()`` when no root is threaded through), then keep
    only the trailing ``_CARD_DIR_TAIL_SEGMENTS`` segments — the
    discriminative evidence anyway. Paths outside the root (or relative
    already) keep their form before truncation: degrade gracefully,
    never fail on a stray path.
    """
    rel = path
    if path:
        normalized = _root_relative_path(path, _resolve_root(root))
        if normalized is not None:
            rel = normalized
    return "/".join(rel.split("/")[-_CARD_DIR_TAIL_SEGMENTS:])


def _clean_name(name: str) -> str:
    """Strip collision-hash suffixes and `Class::member` path decoration."""
    base = _HASH_SUFFIX.sub("", name)
    if "::" in base:
        base = base.rsplit("::", 1)[-1]
    return base


def _tokenize(name: str) -> list[str]:
    """Split an identifier into lowercase tokens across naming conventions."""
    tokens: list[str] = []
    for piece in _TOKEN_SPLIT.split(name):
        if not piece:
            continue
        for sub in _CAMEL_BOUNDARY.split(piece):
            if sub:
                tokens.append(sub.lower())
    return tokens


def _title_case(text: str) -> str:
    return " ".join(w.capitalize() for w in text.split() if w)


def _dir_label_from_relative(
    relative_paths: list[str],
    blocklist: set[str],
    *,
    include_root: bool = False,
) -> str | None:
    """Tier 1 over repo-relative paths: plurality parent directory of member
    files, generic segments dropped, remaining segments title-cased
    (`backend/app/services` → "Backend Services").

    ``include_root`` counts checkout-rooted files (parent "") as directory
    evidence and labels them with a stable root label — root-independent,
    and unlike population-dependent c-TF-IDF it stays stable when unrelated
    communities appear later (label carry-forward). Relative bare filenames
    keep the legacy fallback order.
    """
    dir_counts: Counter[str] = Counter()
    for rel in relative_paths:
        if not rel:  # None/empty from poisoned entities or old artifacts
            continue
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if parent or include_root:
            dir_counts[parent] += 1
    if not dir_counts:
        return None
    # Deterministic plurality: count desc, then path asc.
    dominant = min(
        dir_counts.items(), key=lambda kv: (-kv[1], kv[0])
    )[0]
    if dominant == "":
        return _ROOT_DIR_LABEL
    segments = [
        seg
        for seg in dominant.split("/")
        if seg and seg.lower() not in blocklist
    ]
    if not segments:
        return None
    return _title_case(
        " ".join(segments[-2:]).replace("-", "_").replace("_", " ")
    )


def _dir_label(
    file_paths: list[str],
    blocklist: set[str],
    root: Path | None = None,
) -> str | None:
    """Tier 1 over raw member file paths — normalized against ``root``
    first so checkout prefixes never become directory evidence. Absolute
    paths outside the root are skipped (tier 2–4 name evidence takes over)."""
    resolved_root = _resolve_root(root)
    relative: list[str] = []
    for path in file_paths:
        if not path:
            continue
        rel = _root_relative_path(path, resolved_root)
        if rel is not None:
            relative.append(rel)
    include_root = any(
        Path(path).is_absolute() for path in file_paths if path
    )
    return _dir_label_from_relative(
        relative, blocklist, include_root=include_root
    )


def _ctfidf_label(
    member_names: list[str], all_name_tokens: list[set[str]]
) -> str | None:
    """Tier 2: c-TF-IDF — tokens frequent in-cluster but rare across other
    communities. Label = top 2–3 terms, title-cased."""
    tf: Counter[str] = Counter()
    for name in member_names:
        tf.update(_tokenize(name))
    n_comms = len(all_name_tokens)
    if not tf or n_comms < 2:
        # Single-community corpus: nothing is "rare across other communities".
        return None
    cluster_tokens = set(tf)
    df: Counter[str] = Counter()
    for toks in all_name_tokens:
        for tok in toks & cluster_tokens:
            df[tok] += 1
    scored = sorted(
        tf,
        key=lambda t: (-(tf[t] * math.log((n_comms + 1) / (1 + df[t]))), t),
    )
    top = [
        t
        for t in scored
        if len(t) >= 2 and tf[t] * math.log((n_comms + 1) / (1 + df[t])) > 0
    ][:3]
    if not top:
        return None
    return _title_case(" ".join(top))


def _common_affix(member_names: list[str]) -> str | None:
    """Tier 3: longest common prefix or suffix (>=4 chars) across cleaned
    member names."""
    cleaned = [n for n in (_clean_name(n) for n in member_names) if n]
    if len(cleaned) < 2:
        return None
    prefix = cleaned[0]
    for name in cleaned[1:]:
        while prefix and not name.startswith(prefix):
            prefix = prefix[:-1]
    if len(prefix) >= 4:
        label = _title_case(re.sub(r"[_\-.]+$", "", prefix))
        # degenerate affix (all separators, e.g. "____") strips to "" — fall
        # through to the next tier rather than emit an empty label.
        if label:
            return label
    suffix = cleaned[0]
    for name in cleaned[1:]:
        while suffix and not name.endswith(suffix):
            suffix = suffix[1:]
    if len(suffix) >= 4:
        label = _title_case(re.sub(r"^[_\-.]+", "", suffix))
        if label:
            return label
    return None


def label_communities(
    communities: list["Community"],
    entities: dict[str, "Entity"],
    degree_of: Callable[[str], int],
    generic_dir_blocklist: set[str],
    *,
    root: Path | None = None,
) -> None:
    """Assign `heuristic_label` on each community in place; dedup with (n).

    All path inputs are normalized against ``root`` (explicit or active)
    before tier-1 directory labeling — labels must be identical across
    checkout prefixes.
    """
    resolved_root = _resolve_root(root)
    all_name_tokens = [
        {
            tok
            for eid in c.member_entity_ids
            if eid in entities
            for tok in _tokenize(_clean_name(entities[eid].name))
        }
        for c in communities
    ]

    labels: list[str] = []
    for i, comm in enumerate(communities):
        member_names = [
            entities[eid].name
            for eid in comm.member_entity_ids
            if eid in entities
        ]
        relative_paths = [
            rel
            for rel in (
                _root_relative_path(path, resolved_root)
                for path in comm.file_paths
                if path
            )
            if rel is not None
        ]
        include_root = any(
            Path(path).is_absolute()
            for path in comm.file_paths
            if path
        )
        label = _dir_label_from_relative(
            relative_paths,
            generic_dir_blocklist,
            include_root=include_root,
        )
        if label is None:
            label = _ctfidf_label(member_names, all_name_tokens)
        if label is None:
            label = _common_affix(member_names)
        if label is None:
            best = max(
                comm.member_entity_ids,
                key=lambda e: (degree_of(e), e),
                default=None,
            )
            if best is not None and best in entities:
                label = _clean_name(entities[best].name)
        if not label:
            label = f"Community_{comm.id}"
        labels.append(label)

    # Dedup identical labels with a suffix ("Root (2)").
    seen: dict[str, int] = {}
    for i, label in enumerate(labels):
        count = seen.get(label, 0) + 1
        seen[label] = count
        communities[i].heuristic_label = (
            label if count == 1 else f"{label} ({count})"
        )


def community_edge_profiles(
    graph: Any, rows: list[dict[str, Any]]
) -> dict[Any, dict[str, float]]:
    """One pass over graph.relationships → {community_id: {intra, inter}}.

    Per-row `member_entity_ids` may overlap across hierarchy levels (a parent
    row contains its descendants' members), so each entity maps to every row
    it belongs to — preserving per-row intra/inter semantics exactly.
    """
    member_to_comms: dict[str, list[Any]] = {}
    for row in rows:
        cid = row.get("community_id")
        for eid in row.get("member_entity_ids") or []:
            member_to_comms.setdefault(eid, []).append(cid)
    profiles: dict[Any, dict[str, float]] = {}
    for rel in getattr(graph, "relationships", []):
        s_set = set(member_to_comms.get(rel.source_id, ()))
        t_set = set(member_to_comms.get(rel.target_id, ()))
        if not s_set and not t_set:
            continue
        for cid in s_set & t_set:
            profiles.setdefault(cid, {"intra": 0.0, "inter": 0.0})["intra"] += 1.0
        for cid in s_set - t_set:
            profiles.setdefault(cid, {"intra": 0.0, "inter": 0.0})["inter"] += 1.0
        for cid in t_set - s_set:
            profiles.setdefault(cid, {"intra": 0.0, "inter": 0.0})["inter"] += 1.0
    return profiles


def build_community_card(
    row: dict[str, Any],
    graph: Any,
    parent_label: str | None = None,
    max_card_tokens: int = 200,
    edge_profile: dict[str, float] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Deterministic community card — the only content the model sees.

    Pure function of (row, graph): identical inputs → identical card, which is
    what makes `label_input_hash` meaningful across runs. Card content is a
    bounded dict (~200 tokens target) — communities are named from summaries,
    not full dumps.
    """
    member_ids = row.get("member_entity_ids") or []
    member_set = set(member_ids)

    # top-10 members by degree (graph degree; adjacency fallback)
    def _deg(eid: str) -> int:
        try:
            return graph.degree_by_endpoint(eid)
        except Exception:
            return 0

    top_members = sorted(member_ids, key=lambda e: (-_deg(e), e))[:10]
    entities = getattr(graph, "entities", {})
    top_entries = []
    for eid in top_members:
        ent = entities.get(eid)
        if ent is None:
            continue
        top_entries.append({
            "name": getattr(ent, "name", ""),
            "type": str(getattr(ent, "type", "")),
            "signature": getattr(ent, "signature", None),
        })

    # dominant dirs / file names. Each dir is normalized against the
    # active root BEFORE tail-truncation (display_path): row file_paths
    # are absolute (ingest-time ent.file), so truncating the absolute
    # form retains the checkout directory name for any dir shallower
    # than _CARD_DIR_TAIL_SEGMENTS repo-relative segments — leaking it
    # into cards, card_input_hash, and therefore label carry-forward +
    # decisions staleness, all of which must be machine-independent.
    # The tail segments are the discriminative evidence for labeling
    # anyway. Counts are keyed on FULL paths before truncation so
    # same-tail dirs in different trees don't merge.
    file_paths = row.get("file_paths") or []
    resolved_root = _resolve_root(root)
    dir_counts: dict[str, int] = {}
    file_names: list[str] = []
    for fp in file_paths:
        rel = _root_relative_path(fp, resolved_root)
        evidence = rel if rel is not None else fp
        if "/" in evidence:
            d = evidence.rsplit("/", 1)[0]
            dir_counts[d] = dir_counts.get(d, 0) + 1
        file_names.append(evidence.rsplit("/", 1)[-1])
    dominant_dirs = [
        (display_path(d, resolved_root), n)
        for d, n in sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    ]

    # dominant bsg.* metadata across members — run-scoped keys like
    # bsg.index_id carry per-run nonces: including them makes the card (and
    # therefore label_input_hash) differ on every rebuild, silently breaking
    # label carry-forward and the incremental re-label gate.
    tag_counts: dict[str, dict[str, int]] = {}
    for eid in member_ids:
        ent = entities.get(eid)
        md = getattr(ent, "metadata", None) or {}
        for key, val in md.items():
            if not str(key).startswith("bsg."):
                continue
            if str(key) in (_CARD_VOLATILE_META_KEYS | _CARD_NOISY_META_KEYS):
                continue
            vals = val if isinstance(val, (list, tuple)) else [val]
            for v in vals:
                bucket = tag_counts.setdefault(str(key), {})
                sv = str(v)
                bucket[sv] = bucket.get(sv, 0) + 1
    dominant_meta = {
        k: sorted(v.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        for k, v in sorted(tag_counts.items())
    }

    # intra- vs inter-community edge weight
    if edge_profile is None:
        intra = inter = 0.0
        for rel in getattr(graph, "relationships", []):
            s_in = rel.source_id in member_set
            t_in = rel.target_id in member_set
            if s_in and t_in:
                intra += 1.0
            elif s_in or t_in:
                inter += 1.0
    else:
        intra = edge_profile.get("intra", 0.0)
        inter = edge_profile.get("inter", 0.0)

    card = {
        "community_id": row.get("community_id"),
        "level": row.get("level") or 0,
        "parent_label": parent_label,
        "entity_count": row.get("entity_count", len(member_ids)),
        "file_count": row.get("file_count", len(file_paths)),
        "top_entities": top_entries,
        "dominant_dirs": [d for d, _ in dominant_dirs],
        "file_names": sorted(file_names)[:10],
        "dominant_metadata": dominant_meta,
        "edge_profile": {"intra": intra, "inter": inter},
        "heuristic_label": row.get("heuristic_label") or row.get("name") or "",
    }
    # Enforce the token budget — shrink lowest-value bulk first so member
    # evidence survives: trailing (lowest-count) dominant_metadata values,
    # then file_names beyond 5, then top_entities down to a floor of 3.
    # The pre-fix order popped every top_entities entry before touching
    # metadata, so real cards (heavy bsg metadata) shipped with no member
    # evidence at all.
    import json as _json

    def _trim_metadata(md: dict) -> bool:
        """Drop one trailing low-count value from the widest metadata key
        (the key itself when only one value remains). Returns False when
        nothing is left to trim. Deterministic: widest serialized key,
        ties broken by ascending key name."""
        if not md:
            return False
        widest = max(
            sorted(md),
            key=lambda k: len(_json.dumps(md[k], default=str)),
        )
        vals = md[widest]
        if len(vals) > 1:
            vals.pop()
        else:
            del md[widest]
        return True

    while len(_json.dumps(card, default=str)) > max_card_tokens * 4:
        if _trim_metadata(card["dominant_metadata"]):
            continue
        if len(card["file_names"]) > 5:
            card["file_names"].pop()
        elif len(card["top_entities"]) > 3:
            card["top_entities"].pop()
        else:
            break
    return card


def card_input_hash(card: dict[str, Any]) -> str:
    """Stable hash of card content — incremental labeling gate.

    ``community_id`` stays in the card for the model's benefit but is
    excluded from the hash: ids are detection-order dependent, so hashing
    them would break ``carry_forward_labels`` on exactly the rebuilds it
    exists for.
    """
    import hashlib
    import json as _json
    return hashlib.sha256(
        _json.dumps(
            {k: v for k, v in card.items() if k != "community_id"},
            sort_keys=True, default=str,
        ).encode()
    ).hexdigest()[:16]


def carry_forward_labels(
    rows: list[dict[str, Any]],
    prev_rows: list[dict[str, Any]] | None,
    graph: Any,
    max_card_tokens: int = 200,
) -> int:
    """Re-stamp ``llm_label``/``label_source``/``label_input_hash``/``label_model``
    onto freshly-rebuilt community rows whose label input is unchanged.

    Build/patch community rebuilds serialize new ``Community`` objects whose
    ``llm_*`` columns are empty — without this pass every rebuild erases all
    applied labels AND the ``label_input_hash`` digests the carry-forward
    match keys on. Carry-forward keys on the recomputed
    ``card_input_hash`` (card content), never ``community_id`` — ids are
    detection-order dependent and shift when membership changes.

    Rows are processed parents-before-children (``level`` then
    ``community_id``) so a parent's carried ``llm_label`` is available as
    ``parent_label`` when the child's digest is computed — matching the
    input the labeler saw.

    Returns the number of rows re-stamped.
    """
    by_hash = {
        r.get("label_input_hash"): r
        for r in (prev_rows or [])
        if r.get("label_input_hash") and r.get("label_source")
    }
    if not by_hash:
        return 0
    by_id = {r.get("community_id"): r for r in rows}
    carried = 0
    ordered = sorted(
        rows, key=lambda r: (r.get("level") or 0, r.get("community_id", 0))
    )
    edge_profiles = community_edge_profiles(graph, rows)
    for row in ordered:
        parent = by_id.get(row.get("parent_id"))
        parent_label = (
            (parent or {}).get("llm_label")
            or (parent or {}).get("heuristic_label")
        )
        card = build_community_card(
            row, graph, parent_label, max_card_tokens,
            edge_profile=edge_profiles.get(row.get("community_id")),
        )
        digest = card_input_hash(card)
        prev = by_hash.get(digest)
        if prev is None:
            continue
        row["llm_label"] = prev.get("llm_label", "")
        row["label_source"] = prev.get("label_source", "")
        row["label_model"] = prev.get("label_model", "")
        row["label_input_hash"] = digest
        carried += 1
    return carried
