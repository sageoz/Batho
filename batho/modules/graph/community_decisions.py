"""Agent decision schema + deterministic applier for community refinement.

Level-2 (see docs-local/TASK_LEVEL2_COMMUNITY_LLM_AGENT_LAYER.md). Schema
``batho.community_decisions.v1`` is the ONLY artifact a coding agent
produces in the community-refinement workflow; the ``batho communities
apply`` applier is the only writer of ``communities.ipc``. Everything here
is deterministic and LLM-free — the agent's decisions are data, applied
with the same rigor as engine output.

Contract:
- Evidence-grounded: every merge/split must cite traceable evidence.
- Asymmetric outcomes: APPROVE applies, REJECT keeps the deterministic
  result, MANUAL_REVIEW surfaces without applying.
- Connectivity-or-affinity: a merge must produce an internally connected
  member set over whitelisted edges, OR every member must share one file
  or one parent directory (the engine's file/dir-affinity rule).
- Full-atomic apply: all entries are validated first; any error rejects
  the whole file — no partial state is ever written.
- Idempotent: re-applying an already-applied file is a no-op (labels are
  equal-value sets, merges are unions, splits detect their own children).
- Stale protection: ``based_on_label_input_hash`` must match the current
  artifact's structural bundle hash (label-state excluded) unless every
  entry is already applied.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SCHEMA_ID = "batho.community_decisions.v1"

# Review-bundle candidate caps — deterministic bounds on bundle size.
_MAX_NAME_AFFINITY_CANDIDATES = 200
_MAX_MEMBER_SAMPLE = 10
_MIN_AFFIX_CHARS = 4

# Entity types that mirror/annotate sibling content rather than carry an
# independent responsibility — excluded from the oversized-candidate
# threshold so cohesive units inflated by docstring/comment mirrors don't
# noise out genuinely multi-responsibility communities.
_MIRROR_ENTITY_TYPES = frozenset({"comment_block"})

# Affixes that are generic programming constructs rather than community
# evidence — constructors, standard-method names, and generic nouns. A pair
# sharing ONLY one of these carries no merge signal worth review time
# (e.g. `ArrowGraph.__init__` ≈ `DependencyIndexer.__init__`). Compared
# case-insensitively after stripping leading/trailing separators.
# Whole-name identity is different evidence: two leaves with the SAME
# stopword name (`process` ≈ `process`) are genuine duplicates, so
# build_candidates bypasses this stoplist when affix == name_a == name_b.
_GENERIC_AFFIXES = frozenset(
    {
        "init",
        "new",
        "call",
        "run",
        "main",
        "enter",
        "exit",
        "del",
        "repr",
        "str",
        "hash",
        "eq",
        "iter",
        "len",
        "copy",
        "clone",
        "close",
        "open",
        "from_dict",
        "to_dict",
        "from_json",
        "to_json",
        "serialize",
        "deserialize",
        "parse",
        "build",
        "create",
        "make",
        "config",
        "configure",
        "setup",
        "start",
        "stop",
        "read",
        "write",
        "load",
        "save",
        "get",
        "set",
        "update",
        "delete",
        "handle",
        "process",
        "execute",
        "validate",
        "check",
        "test",
        "utils",
        "util",
        "helpers",
        "helper",
        "base",
        "core",
        "common",
        "shared",
        "service",
        "manager",
        "handler",
        "factory",
        "builder",
        "type",
        "name",
        "data",
        "value",
        "key",
        "id",
        "error",
        "exception",
        "result",
        "response",
        "request",
        "node",
        "item",
        "entry",
        "object",
        "instance",
        "module",
        "file",
        "path",
    }
)


def _is_meaningful_affix(affix: str) -> bool:
    """False for constructor/generic affixes — separator-stripped,
    case-insensitive exact match against the stoplist."""
    stripped = affix.strip("._")
    if not stripped:
        return False
    return stripped.lower() not in _GENERIC_AFFIXES


class LabelDecision(BaseModel):
    """Rename a community (persisted as ``llm_label``; ``summary`` is
    audit-only in v1 — there is no summary column).

    ``member_digest`` (v2) anchors the entry to the community's member set
    as exported in the review bundle — validated per-entry against current
    rows, so one drifted community no longer kills sibling decisions."""

    model_config = ConfigDict(frozen=True)

    community_id: int = Field(ge=0)
    name: str = Field(min_length=1, max_length=80)
    summary: str = Field(default="", max_length=2000)
    confidence: Literal["high", "medium", "low"] = "medium"
    member_digest: str | None = Field(default=None, min_length=8, max_length=64)


class MergeDecision(BaseModel):
    """Fold ``members`` (community ids) into ``into``."""

    model_config = ConfigDict(frozen=True)

    into: int = Field(ge=0)
    members: list[int] = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)
    verdict: Literal["APPROVE", "REJECT", "MANUAL_REVIEW"] = "APPROVE"
    # v2 anchors: one member digest per participating community (``into``
    # first, then ``members`` order) copied straight from the review
    # bundle export — agents never compute digests. Validated per-entry:
    # the digest set of the referenced rows must match exactly.
    member_digests: list[str] | None = Field(default=None, min_length=1)

    @field_validator("evidence")
    @classmethod
    def _evidence_non_empty(cls, v: list[str]) -> list[str]:
        if not any(str(e).strip() for e in v):
            raise ValueError("evidence must contain at least one non-empty string")
        return v


class SplitDecision(BaseModel):
    """Replace ``community_id``'s leaf with child rows over ``sub_groups``.

    ``sub_groups`` are entity-id groups that must partition the community's
    member set exactly. ``names`` (optional) labels the children in the
    same round; otherwise children derive ``<parent name> · <i>`` and can
    be labeled in a follow-up round after re-export.
    """

    model_config = ConfigDict(frozen=True)

    community_id: int = Field(ge=0)
    sub_groups: list[list[str]] = Field(min_length=2)
    evidence: list[str] = Field(min_length=1)
    names: list[str] | None = None
    # v2 anchor: digest of the parent community's member set as exported.
    member_digest: str | None = Field(default=None, min_length=8, max_length=64)

    @field_validator("evidence")
    @classmethod
    def _evidence_non_empty(cls, v: list[str]) -> list[str]:
        if not any(str(e).strip() for e in v):
            raise ValueError("evidence must contain at least one non-empty string")
        return v


class CommunityDecisions(BaseModel):
    """Decisions file. v1: id-only entries, mandatory global-hash gate —
    any drift anywhere rejects everything. v2: entries carry
    ``member_digest`` anchors validated per-entry; the global hash becomes
    optional (required only when some entry lacks an anchor, since such
    entries have no other staleness evidence)."""

    model_config = ConfigDict(frozen=True, populate_by_name=True)

    schema_id: Literal[
        "batho.community_decisions.v1", "batho.community_decisions.v2"
    ] = Field(default=SCHEMA_ID, alias="schema")
    based_on_label_input_hash: str | None = Field(
        default=None, min_length=8, max_length=64
    )
    labels: list[LabelDecision] = Field(default_factory=list)
    merges: list[MergeDecision] = Field(default_factory=list)
    splits: list[SplitDecision] = Field(default_factory=list)

    @field_validator("based_on_label_input_hash")
    @classmethod
    def _hash_required_unless_fully_anchored(cls, v):
        # Cross-field validation runs in the model validator below; this
        # hook exists only to keep the field optional at parse time.
        return v

    def is_v2(self) -> bool:
        return self.schema_id == "batho.community_decisions.v2"

    def all_entries_anchored(self) -> bool:
        entries = [*self.labels, *self.splits]
        anchored = all(e.member_digest for e in entries) if entries else True
        merges_anchored = all(m.member_digests for m in self.merges)
        total = len(entries) + len(self.merges)
        return total > 0 and anchored and merges_anchored


# ----------------------------------------------------------------------
# Structural bundle hash — export and apply must agree on this recipe.
# Label state (llm_*) is EXCLUDED so re-applying label decisions stays
# hash-stable; merges/splits change structure and therefore the hash.
# ----------------------------------------------------------------------


def compute_bundle_hash(
    rows: list[dict[str, Any]],
    graph: Any = None,
    max_card_tokens: int = 200,
) -> str:
    """Digest over the artifact's structural community rows.

    Same recipe in the review bundle builder
    (``batho.modules.enrich.community_review``) and ``apply``. The digest is
    row-content only — community ids, hierarchy, membership, absorptions,
    and detection labels — because rows round-trip byte-perfectly through
    Arrow serialization while the graph does not: derived edges, stub
    endpoint rewrites, and degree ordering differ between the in-memory
    post-build graph and the hollow reconstruction, so the previous
    card-content digest computed at build/apply finalize never matched the
    digest the decisions validator recomputed after reload, rejecting every
    decisions file as stale on real artifacts. Graph-derived card content
    (degree ordering, edge profiles, dominant metadata) is presentation
    evidence, not structure — decisions operate exclusively on row-carried
    state (community ids, member partitions, absorptions), so rows are the
    correct staleness domain. Label state (``llm_*``) is outside the hashed
    fields entirely, so re-applying label decisions stays hash-stable while
    merges/splits change membership and therefore the hash. Derived caches
    (``file_paths``/``top_entities``/``description``/counts) are excluded
    as redundant — every one is recomputable from membership + graph.
    Note the digest's stability is bounded by member-id stability: the
    ``file_paths`` FIELD is excluded, but entity ids themselves may still
    embed the absolute checkout path (COMMENT_BLOCK ids do until the
    extraction-side id minting is fixed), so cross-machine equality holds
    only where ids are machine-independent. ``graph``/``max_card_tokens``
    are accepted for call-site compatibility and ignored.
    """
    import hashlib
    import json as _json

    structural = []
    for r in rows:
        members = r.get("member_entity_ids") or []
        structural.append(
            {
                "community_id": r.get("community_id"),
                "parent_id": r.get("parent_id"),
                "level": r.get("level"),
                "name": r.get("name"),
                "heuristic_label": r.get("heuristic_label"),
                "absorbed_into": r.get("absorbed_into"),
                # membership as a set — detection emission order is not semantic
                "member_entity_ids": sorted(str(m) for m in members),
            }
        )
    structural.sort(key=lambda row: str(row["community_id"]))
    return hashlib.sha256(
        _json.dumps(structural, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]


# ----------------------------------------------------------------------
# Per-community structural identity (spec-03 Phase B). Community ids are
# detection-order dependent — unstable across regenerations — so durable
# identity is membership structure only. `compute_member_digest` is THE
# identity primitive: two communities with the same member set are the
# same community regardless of what id detection assigned this run.
# Spec B2's level+parent-context digest variant was deliberately NOT
# kept: parent ids are detection-order dependent, so parent context
# would make the digest as unstable as the ids it replaces — and nothing
# consumed it (plan deviation list, spec-03).
# ----------------------------------------------------------------------


def compute_member_digest(member_ids: list[str]) -> str:
    """Digest over a community's member entity ids (order-free).

    Same serializer discipline as ``compute_bundle_hash`` — sorted ids,
    JSON, sha256 truncated to 16 hex. Ids, labels, edge profiles, and all
    presentation content are excluded: this is the cross-regeneration
    identity anchor for decisions, journal entries, and replay matching.
    Stability is bounded by id stability — ids that embed the absolute
    checkout path (COMMENT_BLOCK ids, pending the extraction-side id
    minting fix) keep the digest machine-dependent; the digest itself
    adds no further machine dependence.
    """
    import hashlib
    import json as _json

    return hashlib.sha256(
        _json.dumps(sorted(str(m) for m in member_ids)).encode()
    ).hexdigest()[:16]


# ----------------------------------------------------------------------
# Candidate generation (community review bundle — enrich stage)
# ----------------------------------------------------------------------


def _is_token_boundary(name: str, idx: int) -> bool:
    """True when position ``idx`` in ``name`` starts a token: name start,
    right after a separator, or a camelCase boundary (lower/digit → upper)."""
    if idx <= 0:
        return True
    prev, cur = name[idx - 1], name[idx]
    if prev in "._-":
        return True
    return cur.isupper() and (prev.islower() or prev.isdigit())


def _align_suffix_affix(name: str, affix: str) -> str:
    """Trim a shared suffix back to a token boundary — coincidental
    mid-token fragments (`er.run` from GraphLoade**r**/AuditRunne**r**)
    are not evidence. Interior positions are identical in both names, so
    boundary tests on the affix itself are valid for both."""
    start = len(name) - len(affix)
    if _is_token_boundary(name, start):
        return affix
    for i in range(1, len(affix)):
        if _is_token_boundary(affix, i):
            return affix[i:]
    return ""


def _align_prefix_affix(name: str, affix: str) -> str:
    """Trim a shared prefix back to a token end (`Bundle.c` → `Bundle`)."""
    if len(affix) >= len(name) or _is_token_boundary(name, len(affix)):
        return affix
    # scan backwards for the last interior token start — the trimmed prefix
    # ends exactly before it.
    for j in range(len(affix) - 1, 0, -1):
        if _is_token_boundary(affix, j):
            return affix[:j].rstrip("._-")
    return ""


def _shared_affix(a: str, b: str) -> str:
    """Longest common prefix or suffix (>=4 chars) between two cleaned
    names — the deterministic grey-band signal for name-affinity pairs.
    Affixes are aligned to token boundaries so coincidental partial-token
    overlaps don't masquerade as shared vocabulary."""
    prefix = ""
    for x, y in zip(a, b):
        if x != y:
            break
        prefix += x
    if len(prefix) >= _MIN_AFFIX_CHARS:
        aligned = _align_prefix_affix(a, prefix)
        if len(aligned) >= _MIN_AFFIX_CHARS:
            return aligned
    suffix = ""
    for x, y in zip(reversed(a), reversed(b)):
        if x != y:
            break
        suffix = x + suffix
    if len(suffix) >= _MIN_AFFIX_CHARS:
        aligned = _align_suffix_affix(a, suffix)
        if len(aligned) >= _MIN_AFFIX_CHARS:
            return aligned
    return ""


def build_candidates(
    rows: list[dict[str, Any]],
    graph: Any,
    min_community_entities: int = 3,
    max_cluster_size: int = 50,
    *,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Deterministic review candidates: tiny communities, name-affinity
    grey-band pairs, oversized leaves. Sorted by (kind, id) for stable
    byte output."""
    from batho.modules.graph.community_labels import _clean_name, display_path

    has_children = {r.get("parent_id") for r in rows if r.get("parent_id") is not None}
    leaves = sorted(
        (
            r
            for r in rows
            if r.get("community_id") not in has_children
            and r.get("absorbed_into") is None
        ),
        key=lambda r: r.get("community_id", 0),
    )

    def _degree(eid: str) -> int:
        try:
            return graph.degree_by_endpoint(eid)
        except Exception:
            return 0

    candidates: list[dict[str, Any]] = []
    entities = getattr(graph, "entities", {}) or {}

    def _mirror_count(members: list[str]) -> int:
        # comment_block entities annotate/mirror sibling code — they never
        # represent an independent responsibility, so a cohesive unit
        # inflated by docstring/comment mirrors is not genuinely oversized.
        # Counting them out of the threshold keeps split candidates focused
        # on real multi-responsibility mass. Unknown/unloaded entities are
        # counted as non-mirror (conservative: pre-fix behavior).
        n = 0
        for eid in members:
            ent = entities.get(eid)
            if ent is None:
                continue
            if str(getattr(ent, "type", "")).lower() in _MIRROR_ENTITY_TYPES:
                n += 1
        return n

    for row in leaves:
        members = row.get("member_entity_ids") or []
        sample = sorted(members, key=lambda e: (-_degree(e), e))[:_MAX_MEMBER_SAMPLE]
        if (row.get("entity_count") or 0) < min_community_entities:
            candidates.append(
                {
                    "kind": "tiny_community",
                    "community_id": row.get("community_id"),
                    "entity_count": row.get("entity_count"),
                    "member_sample": sample,
                    # Root-relative + tail-truncated (same policy as card
                    # dominant_dirs) — absolute checkout paths must not leak
                    # into the agent-facing bundle.
                    "file_paths": [
                        display_path(p, root) for p in (row.get("file_paths") or [])[:5]
                    ],
                }
            )
            continue
        total = row.get("entity_count") or 0
        mirrors = _mirror_count(members)
        code_count = total - mirrors
        if code_count > max_cluster_size:
            candidates.append(
                {
                    "kind": "oversized_community",
                    "community_id": row.get("community_id"),
                    "entity_count": total,
                    "code_entity_count": code_count,
                    "mirror_entity_count": mirrors,
                    "member_sample": sample,
                    "file_count": row.get("file_count"),
                }
            )

    affinity: list[dict[str, Any]] = []
    named = [
        (r.get("community_id"), _clean_name(r.get("name") or ""))
        for r in leaves
        if r.get("name")
    ]
    # Bucketed pair enumeration: any shared affix (>= _MIN_AFFIX_CHARS)
    # must share its first character (prefix affix) or its last character
    # (suffix affix), so only pairs inside a joint first-char/last-char
    # bucket can match — comparing within buckets is exactly equivalent
    # to all-pairs enumeration without the O(n²) scan over disjoint
    # pairs. Pairs are still visited in (i asc, j asc) order and the
    # sort/cap below are unchanged, so candidate output is byte-identical
    # to the naive enumeration (pinned by test).
    first_char: dict[str, list[int]] = {}
    last_char: dict[str, list[int]] = {}
    for idx, (_cid, nm) in enumerate(named):
        if not nm:
            continue
        first_char.setdefault(nm[0], []).append(idx)
        last_char.setdefault(nm[-1], []).append(idx)
    partners: list[set[int]] = [set() for _ in named]
    for bucket in (*first_char.values(), *last_char.values()):
        if len(bucket) < 2:
            continue
        for idx in bucket:
            partners[idx].update(bucket)
    for i in range(len(named)):
        for j in sorted(p for p in partners[i] if p > i):
            affix = _shared_affix(named[i][1], named[j][1])
            # Whole-name identity (`affix == name_a == name_b`) bypasses
            # the generic-affix stoplist: the stoplist targets generic
            # affix PAIRS (`X.__init__` ≈ `Y.__init__`), but two leaf
            # communities with the SAME stopword name are a genuine
            # duplicate definition — the strongest merge signal there is.
            if affix and (_is_meaningful_affix(affix) or named[i][1] == named[j][1]):
                affinity.append(
                    {
                        "kind": "name_affinity_pair",
                        "a": named[i][0],
                        "b": named[j][0],
                        "shared_affix": affix,
                        "names": [named[i][1], named[j][1]],
                    }
                )
    # Rank by affix rarity: an affix shared by few pairs is specific evidence
    # (e.g. two graph-store communities), while one shared by dozens is
    # repo-generic noise (`BathoBundle`, `CodeGraphIndexer`) — demoted below
    # the specific pairs so the 200-cap keeps the meaningful ones.
    affix_pair_counts = Counter(c["shared_affix"] for c in affinity)
    affinity.sort(
        key=lambda c: (
            affix_pair_counts[c["shared_affix"]],
            c["shared_affix"],
            c["a"],
            c["b"],
        )
    )
    candidates.extend(affinity[:_MAX_NAME_AFFINITY_CANDIDATES])
    return candidates


# ----------------------------------------------------------------------
# Validation + apply
# ----------------------------------------------------------------------


def _apply_adjacency(graph: Any) -> dict[str, dict[str, float]]:
    """Whitelisted-edge adjacency (existence weights) for connectivity
    checks — mirrors the engine's clustering input filter."""
    from batho.modules.graph.community import _CLUSTERING_RELATIONS

    adjacency: dict[str, dict[str, float]] = {}
    for rel in getattr(graph, "relationships", []):
        if getattr(rel, "type", None) not in _CLUSTERING_RELATIONS:
            continue
        conf = getattr(rel, "confidence", None)
        conf = 1.0 if conf is None else float(conf)
        if conf <= 0:
            continue
        a, b = rel.source_id, rel.target_id
        if a == b:
            continue
        adjacency.setdefault(a, {})[b] = 1.0
        adjacency.setdefault(b, {})[a] = 1.0
    return adjacency


def _connected_or_affine(
    members: set[str],
    adjacency: dict[str, dict[str, float]],
    graph: Any,
    into_row: dict[str, Any] | None = None,
    member_rows: list[dict[str, Any]] | None = None,
) -> bool:
    """Merge admission rule: internally connected over whitelisted edges,
    OR community-granular file/dir affinity — every member community shares
    ≥1 file path (or ≥1 parent directory) with the absorber."""
    from batho.modules.graph.community import _is_connected

    if len(members) <= 1 or _is_connected(members, adjacency):
        return True
    if into_row is None or not member_rows:
        return False
    into_files = set(into_row.get("file_paths") or [])
    into_dirs = {f.rsplit("/", 1)[0] for f in into_files if "/" in f}
    for row in member_rows:
        files = set(row.get("file_paths") or [])
        if files & into_files:
            continue
        dirs = {f.rsplit("/", 1)[0] for f in files if "/" in f}
        if dirs & into_dirs:
            continue
        return False
    return True


def _live_leaf_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Non-absorbed rows with no children — the rows forming the entity
    partition. Interior rows duplicate their descendants by design and are
    therefore excluded from coverage accounting."""
    has_children = {r.get("parent_id") for r in rows if r.get("parent_id") is not None}
    return [
        r
        for r in rows
        if r.get("community_id") not in has_children and r.get("absorbed_into") is None
    ]


def _leaf_coverage(rows: list[dict[str, Any]]) -> tuple[dict[str, int], list[str]]:
    """Entity occurrence counts across live leaf rows plus duplicated ids."""
    counts: dict[str, int] = {}
    for row in _live_leaf_rows(rows):
        for eid in row.get("member_entity_ids") or []:
            counts[eid] = counts.get(eid, 0) + 1
    duplicates = sorted(eid for eid, count in counts.items() if count > 1)
    return counts, duplicates


def _partition_preservation_errors(
    before_rows: list[dict[str, Any]],
    after_rows: list[dict[str, Any]],
) -> list[str]:
    """Merges and splits must rearrange — never duplicate or drop — the
    pre-existing live-leaf coverage."""
    before, before_dupes = _leaf_coverage(before_rows)
    after, after_dupes = _leaf_coverage(after_rows)
    errors: list[str] = []
    if before_dupes:
        errors.append(
            f"input artifact already has duplicated live-leaf entities {before_dupes[:3]}"
        )
    if after_dupes:
        errors.append(f"transform duplicated live-leaf entities {after_dupes[:3]}")
    missing = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    changed_counts = sorted(
        eid for eid in set(before) & set(after) if before[eid] != after[eid]
    )
    if missing or added or changed_counts:
        errors.append(
            "transform must preserve live-leaf entity coverage exactly "
            f"(missing={missing[:3]}, added={added[:3]}, "
            f"count_changed={changed_counts[:3]})"
        )
    return errors


class _Applier:
    """Validates and transforms rows for one decisions file (full-atomic)."""

    def __init__(
        self,
        decisions: CommunityDecisions,
        rows: list[dict[str, Any]],
        graph: Any,
        min_community_entities: int = 3,
        source: str = "agent",
        model: str = "",
        max_card_tokens: int = 200,
        adjacency: dict[str, dict[str, float]] | None = None,
    ):
        self.decisions = decisions
        self.rows = rows
        self.graph = graph
        self.min_size = min_community_entities
        self.source = source
        self.model = model
        self.max_card_tokens = max_card_tokens
        self.by_id = {r.get("community_id"): r for r in rows}
        self.adjacency = adjacency if adjacency is not None else _apply_adjacency(graph)
        self.errors: list[str] = []
        self.applied = 0
        self.skipped = 0
        self._merge_member_ids: set[int] = set()
        self._split_targets: set[int] = set()

    # -- already-applied detection (idempotency) -----------------------

    def _label_applied(self, d: LabelDecision) -> bool:
        row = self.by_id.get(d.community_id)
        return bool(row) and row.get("llm_label") == d.name

    def _merge_applied(self, d: MergeDecision) -> bool:
        into = self.by_id.get(d.into)
        if not into:
            return False
        members = set(into.get("member_entity_ids") or [])
        for mid in d.members:
            row = self.by_id.get(mid)
            if not row or row.get("absorbed_into") != d.into:
                return False
            if not set(row.get("member_entity_ids") or []) <= members:
                return False
        return True

    def _split_applied(self, d: SplitDecision) -> bool:
        target = self.by_id.get(d.community_id)
        if not target:
            return False
        existing = [r for r in self.rows if r.get("parent_id") == d.community_id]
        got = sorted(sorted(r.get("member_entity_ids") or []) for r in existing)
        want = sorted(sorted(g) for g in d.sub_groups)
        return got == want

    # -- validation ----------------------------------------------------

    def validate(self) -> list[str]:
        errors: list[str] = []
        seen_labels: set[int] = set()
        for d in self.decisions.labels:
            row = self.by_id.get(d.community_id)
            if row is None:
                errors.append(f"label: community_id {d.community_id} does not exist")
            elif not self._label_applied(d) and row.get("absorbed_into") is not None:
                errors.append(
                    f"label: community_id {d.community_id} is absorbed into "
                    f"{row.get('absorbed_into')} and is immutable"
                )
            if d.community_id in seen_labels:
                errors.append(f"label: duplicate community_id {d.community_id}")
            seen_labels.add(d.community_id)

        # APPROVE merges transform rows — structural conflict checks scope
        # to them; REJECT/MANUAL_REVIEW entries are skip-listed verbatim.
        approve_merges = [d for d in self.decisions.merges if d.verdict == "APPROVE"]
        approve_member_ids: set[int] = set()
        for d in approve_merges:
            approve_member_ids.update(d.members)
        for d in approve_merges:
            if d.into in approve_member_ids:
                errors.append(
                    f"merge(into={d.into}, members={d.members}): into is itself "
                    "a member of another APPROVE merge entry — chaining is "
                    "unsupported; fold transitively in one entry"
                )

        for d in self.decisions.merges:
            tag = f"merge(into={d.into}, members={d.members})"
            if d.into not in self.by_id:
                errors.append(f"{tag}: into community {d.into} does not exist")
            for mid in d.members:
                if mid not in self.by_id:
                    errors.append(f"{tag}: member community {mid} does not exist")
                if mid == d.into:
                    errors.append(f"{tag}: member equals into")
            if len(set(d.members)) != len(d.members):
                errors.append(f"{tag}: duplicate member ids")
            already_applied = self._merge_applied(d)
            if d.verdict == "APPROVE" and not already_applied:
                interior_ids = {
                    r.get("parent_id")
                    for r in self.rows
                    if r.get("parent_id") is not None
                }
                into_row = self.by_id.get(d.into)
                if into_row is not None:
                    if into_row.get("absorbed_into") is not None:
                        errors.append(
                            f"{tag}: into community is absorbed and immutable"
                        )
                    if d.into in interior_ids:
                        errors.append(
                            f"{tag}: into community is an interior row; merge into a leaf"
                        )
                for mid in d.members:
                    member_row = self.by_id.get(mid)
                    if member_row is None:
                        continue
                    if member_row.get("absorbed_into") is not None:
                        errors.append(
                            f"{tag}: member community {mid} is already absorbed"
                        )
                    if mid in interior_ids:
                        errors.append(
                            f"{tag}: member community {mid} is an interior row; merge leaves"
                        )
            if d.verdict != "APPROVE" or already_applied:
                continue
            overlap = self._merge_member_ids & set(d.members)
            if overlap:
                errors.append(
                    f"{tag}: members overlap another merge entry {sorted(overlap)}"
                )
            if d.into in self._split_targets or set(d.members) & self._split_targets:
                errors.append(f"{tag}: conflicts with a split entry")
            if d.into in self.by_id and all(m in self.by_id for m in d.members):
                merged = set(self.by_id[d.into].get("member_entity_ids") or [])
                member_rows = []
                for mid in d.members:
                    merged |= set(self.by_id[mid].get("member_entity_ids") or [])
                    member_rows.append(self.by_id[mid])
                if not _connected_or_affine(
                    merged,
                    self.adjacency,
                    self.graph,
                    into_row=self.by_id[d.into],
                    member_rows=member_rows,
                ):
                    errors.append(
                        f"{tag}: merged member set is disconnected over "
                        "whitelisted edges and has no file/dir affinity"
                    )
            self._merge_member_ids.update(d.members)

        for d in self.decisions.splits:
            tag = f"split(community_id={d.community_id})"
            row = self.by_id.get(d.community_id)
            if not row:
                errors.append(f"{tag}: community does not exist")
                self._split_targets.add(d.community_id)
                continue
            approve_merge_intos = {
                m.into for m in self.decisions.merges if m.verdict == "APPROVE"
            }
            if (
                d.community_id in self._merge_member_ids
                or d.community_id in approve_merge_intos
            ):
                errors.append(f"{tag}: conflicts with a merge entry")
            target = set(row.get("member_entity_ids") or [])
            groups = [set(g) for g in d.sub_groups]
            if any(not g for g in groups):
                errors.append(f"{tag}: empty sub_group")
            union: set[str] = set()
            for g in groups:
                overlap = union & g
                if overlap:
                    errors.append(f"{tag}: sub_groups overlap {sorted(overlap)[:3]}")
                union |= g
            if union != target:
                missing = sorted(target - union)[:3]
                extra = sorted(union - target)[:3]
                errors.append(
                    f"{tag}: sub_groups must partition the community exactly "
                    f"(missing={missing}, extra={extra})"
                )
            if d.names is not None and len(d.names) != len(d.sub_groups):
                errors.append(f"{tag}: names length must match sub_groups")
            existing_children = [
                r for r in self.rows if r.get("parent_id") == d.community_id
            ]
            if not self._split_applied(d):
                if row.get("absorbed_into") is not None:
                    errors.append(f"{tag}: community is absorbed and immutable")
                if existing_children:
                    errors.append(
                        f"{tag}: community already has children "
                        f"{[r.get('community_id') for r in existing_children][:3]}"
                    )
            self._split_targets.add(d.community_id)
        return errors

    def all_already_applied(self) -> bool:
        """True when every entry is either already applied or a non-APPROVE
        verdict — the whole file is a no-op (hash gate bypassed)."""
        for d in self.decisions.labels:
            if not self._label_applied(d):
                return False
        for d in self.decisions.merges:
            if d.verdict != "APPROVE":
                continue
            if not self._merge_applied(d):
                return False
        for d in self.decisions.splits:
            if not self._split_applied(d):
                return False
        return True

    # -- transformation --------------------------------------------------

    def _rederive(self, row: dict[str, Any]) -> None:
        """Re-derive count/path/top stats from the (new) member set."""
        from batho.modules.graph.community_labels import (
            build_community_card,
            card_input_hash,
        )

        members = sorted(set(row.get("member_entity_ids") or []))
        row["member_entity_ids"] = members
        entities = getattr(self.graph, "entities", {})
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
                return self.graph.degree_by_endpoint(eid)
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
        row["is_singleton"] = row["entity_count"] < self.min_size
        card = build_community_card(row, self.graph, None, 200)
        row["label_input_hash"] = card_input_hash(card)

    def transform(self) -> list[dict[str, Any]]:
        """Apply all APPROVEd entries to a deep-ish copy of the rows.

        Caller must run ``validate()`` first and treat non-empty errors as
        reject-the-file. Returns the new rows (absorbed rows stay with
        ``absorbed_into`` set; split parents keep their member set and gain
        children; new child ids continue after the current maximum).
        After transforms, every interior (parent) row is re-derived
        bottom-up as the union of its non-absorbed children — mirroring
        detection-time semantics, where absorbed leaves emit no row and
        their members attribute to the absorber's subtree.
        """
        import copy

        rows = copy.deepcopy(self.rows)
        by_id = {r.get("community_id"): r for r in rows}
        next_id = max((r.get("community_id", 0) for r in rows), default=-1) + 1

        for d in self.decisions.labels:
            if self._label_applied(d):
                self.skipped += 1
                continue
            row = by_id[d.community_id]
            row["llm_label"] = d.name
            row["label_source"] = f"agent:{self.source}"
            row["label_model"] = self.model
            self.applied += 1

        for d in self.decisions.merges:
            if d.verdict != "APPROVE":
                self.skipped += 1
                continue
            if self._merge_applied(d):
                self.skipped += 1
                continue
            into = by_id[d.into]
            union = set(into.get("member_entity_ids") or [])
            for mid in d.members:
                member_row = by_id[mid]
                union |= set(member_row.get("member_entity_ids") or [])
                member_row["absorbed_into"] = d.into
            into["member_entity_ids"] = sorted(union)
            self._rederive(into)
            self.applied += 1

        for d in self.decisions.splits:
            if self._split_applied(d):
                self.skipped += 1
                continue
            parent = by_id[d.community_id]
            for i, group in enumerate(d.sub_groups):
                child: dict[str, Any] = {
                    "community_id": next_id,
                    "name": (
                        (d.names[i] if d.names else f"{parent.get('name')} · {i + 1}")
                    ),
                    "entity_count": len(group),
                    "file_count": 0,
                    "top_entities": [],
                    "description": "",
                    "file_paths": [],
                    "member_entity_ids": sorted(set(group)),
                    "is_singleton": len(group) < self.min_size,
                    "absorbed_into": None,
                    "heuristic_label": "",
                    "parent_id": d.community_id,
                    "level": (parent.get("level") or 0) + 1,
                    "llm_label": "",
                    "label_source": "",
                    "label_input_hash": "",
                    "label_model": "",
                }
                self._rederive(child)
                rows.append(child)
                next_id += 1
            self.applied += 1

        self._rederive_interiors(rows)
        self._refresh_label_hashes(rows)
        return rows

    def _refresh_label_hashes(self, rows: list[dict[str, Any]]) -> None:
        """Stamp canonical card hashes after all label/merge/split transforms.

        Hashes must include the same parent-label context the labeler sees;
        without this, agent labels are invisible to carry-forward because
        carry-forward indexes only rows with both a hash and a label source.
        """
        from batho.modules.graph.community_labels import (
            build_community_card,
            card_input_hash,
            community_edge_profiles,
        )

        by_id = {r.get("community_id"): r for r in rows}
        edge_profiles = community_edge_profiles(self.graph, rows)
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
                self.graph,
                parent_label,
                self.max_card_tokens,
                edge_profile=edge_profiles.get(row.get("community_id")),
            )
            row["label_input_hash"] = card_input_hash(card)

    def _rederive_interiors(self, rows: list[dict[str, Any]]) -> None:
        """Bottom-up: every interior row = union of its non-absorbed
        children (absorbed tombstones' members live in their absorber's
        subtree). Deepest first so nested interiors compose correctly."""
        by_id = {r.get("community_id"): r for r in rows}
        interior_ids = {
            r.get("parent_id") for r in rows if r.get("parent_id") is not None
        }
        interior_ids.discard(None)
        for iid in sorted(
            interior_ids,
            key=lambda i: -(by_id[i].get("level") or 0),
        ):
            row = by_id[iid]
            children = [
                c
                for c in rows
                if c.get("parent_id") == iid and c.get("absorbed_into") is None
            ]
            union: set[str] = set()
            for child in children:
                union |= set(child.get("member_entity_ids") or [])
            row["member_entity_ids"] = sorted(union)
            self._rederive(row)


def _entry_current_digest(
    kind: str, entry: Any, by_id: dict[Any, dict[str, Any]]
) -> str | None:
    """Digest of the membership the entry references in CURRENT rows.

    Label/split: the target row's members. None when the row is gone."""
    row = by_id.get(entry.community_id)
    if row is None:
        return None
    return compute_member_digest(row.get("member_entity_ids") or [])


def _merge_current_digests(
    entry: Any, by_id: dict[Any, dict[str, Any]]
) -> set[str] | None:
    """The digest set of a merge's participating rows in CURRENT state —
    one per community (``into`` + ``members``). Absorbed rows keep their
    member lists, so the set is stable whether or not the merge already
    ran. None when any referenced row is gone."""
    digests: set[str] = set()
    into = by_id.get(entry.into)
    if into is None:
        return None
    digests.add(compute_member_digest(into.get("member_entity_ids") or []))
    for mid in entry.members:
        row = by_id.get(mid)
        if row is None:
            return None
        digests.add(compute_member_digest(row.get("member_entity_ids") or []))
    return digests


def _classify_entries(
    decisions: CommunityDecisions,
    rows: list[dict[str, Any]],
    hash_live: bool,
) -> list[dict[str, Any]]:
    """Per-entry staleness classification for v2 files (spec-03 B4).

    Outcomes: ``already_applied`` (idempotency probe — no-op), ``live``
    (anchor matches current membership, or non-anchored under a matching
    global hash), ``stale`` (anchor mismatch, missing rows, or non-
    anchored under a mismatched hash). Stale entries are excluded from
    the atomic machinery by the caller instead of rejecting the file.
    """
    probe = _Applier(decisions, rows, None)
    outcomes: list[dict[str, Any]] = []

    def classify(kind: str, idx: int, entry: Any, applied: bool) -> dict[str, Any]:
        base = {"kind": kind, "index": idx}
        if applied:
            return {**base, "outcome": "already_applied"}
        if kind == "merge" and entry.member_digests:
            current_set = _merge_current_digests(entry, probe.by_id)
            if current_set is not None and current_set == set(entry.member_digests):
                return {**base, "outcome": "live"}
            return {
                **base,
                "outcome": "stale",
                "reason": "membership-drifted" if current_set else "community-gone",
            }
        if kind != "merge" and entry.member_digest:
            current = _entry_current_digest(kind, entry, probe.by_id)
            if current is not None and current == entry.member_digest:
                return {**base, "outcome": "live"}
            return {
                **base,
                "outcome": "stale",
                "reason": "membership-drifted" if current else "community-gone",
            }
        return {
            **base,
            "outcome": "live" if hash_live else "stale",
            **({} if hash_live else {"reason": "unanchored-entry-stale-hash"}),
        }

    for i, d in enumerate(decisions.labels):
        outcomes.append(classify("label", i, d, probe._label_applied(d)))
    for i, d in enumerate(decisions.merges):
        if d.verdict != "APPROVE":
            # Non-mutating verdicts are audit content, not operations —
            # they pass through regardless of anchors or hash state.
            outcomes.append({"kind": "merge", "index": i, "outcome": "live"})
        else:
            outcomes.append(classify("merge", i, d, probe._merge_applied(d)))
    for i, d in enumerate(decisions.splits):
        outcomes.append(classify("split", i, d, probe._split_applied(d)))
    return outcomes


def _filtered_decisions(
    decisions: CommunityDecisions, live: list[dict[str, Any]]
) -> CommunityDecisions:
    """Decisions object reduced to live entries only — the atomic
    validate/transform machinery then runs on exactly the entries whose
    anchors prove current, never on stale ones."""
    pick = {(o["kind"], o["index"]) for o in live}
    return CommunityDecisions.model_validate(
        {
            "schema": decisions.schema_id,
            "based_on_label_input_hash": decisions.based_on_label_input_hash,
            "labels": [
                d.model_dump()
                for i, d in enumerate(decisions.labels)
                if ("label", i) in pick
            ],
            "merges": [
                d.model_dump()
                for i, d in enumerate(decisions.merges)
                if ("merge", i) in pick
            ],
            "splits": [
                d.model_dump()
                for i, d in enumerate(decisions.splits)
                if ("split", i) in pick
            ],
        }
    )


def _stale_decisions_error(decisions: CommunityDecisions, expected_hash: str) -> str:
    return (
        f"stale_decisions: based_on_label_input_hash "
        f"{decisions.based_on_label_input_hash!r} != current bundle hash "
        f"{expected_hash!r} — re-read the regenerated bundle in "
        f"`.batho/review/` (see `.batho/review/review.md` §Community Review)"
    )


def apply_decisions(
    decisions: CommunityDecisions,
    rows: list[dict[str, Any]],
    graph: Any,
    expected_hash: str,
    min_community_entities: int = 3,
    source: str = "agent",
    model: str = "",
    max_card_tokens: int = 200,
    journal_root: Any = None,
    source_file: str = "",
    run_uuid: str | None = None,
) -> tuple[list[dict[str, Any]] | None, list[str], dict[str, Any]]:
    """Validate + transform. Returns ``(new_rows, errors, stats)``.

    ``new_rows is None`` ⇒ reject the file (errors non-empty or stale
    hash). Full-atomic: callers must not write unless ``errors`` is empty.

    When ``journal_root`` is not None, ``stats["journal_records"]`` carries
    the journal records for the applied entries — the CALLER appends them
    via ``append_journal_entries`` only after its artifact commit succeeds
    (journal-after-durable-write); ``journal_root=None`` (dry-run) computes
    and writes nothing.
    """
    stats: dict[str, Any] = {"applied": 0, "skipped": 0}
    entry_outcomes: list[dict[str, Any]] = []

    # --- v2 per-entry staleness (spec-03 B4) -----------------------------
    # Anchored entries validate their member digest against current rows
    # individually: stale ones are excluded from the atomic file machinery
    # (skipped + reported) instead of rejecting the whole file. Non-
    # anchored entries fall back to the global-hash gate: live when it
    # matches, stale-skipped when it does not. v1 files are untouched —
    # the gate stays file-fatal for them.
    effective = decisions
    if decisions.is_v2():
        hash_live = (
            decisions.based_on_label_input_hash is not None
            and decisions.based_on_label_input_hash == expected_hash
        )
        outcomes = _classify_entries(decisions, rows, hash_live)
        entry_outcomes = outcomes
        stats["stale_skipped"] = sum(1 for o in outcomes if o["outcome"] == "stale")
        stats["already_applied"] = sum(
            1 for o in outcomes if o["outcome"] == "already_applied"
        )
        live = [o for o in outcomes if o["outcome"] == "live"]
        if not live:
            # Nothing to apply — report per-entry truth, no hash fatality.
            stats["entry_outcomes"] = outcomes
            stats["noop"] = 1
            stats["skipped"] = len(outcomes)
            return [dict(r) for r in rows], [], stats
        effective = _filtered_decisions(decisions, live)

    applier = _Applier(
        effective,
        rows,
        graph,
        min_community_entities=min_community_entities,
        source=source,
        model=model,
        max_card_tokens=max_card_tokens,
    )
    errors = applier.validate()
    if errors:
        if entry_outcomes:
            stats["entry_outcomes"] = entry_outcomes
        return None, errors, stats

    total_entries = (
        len(effective.labels) + len(effective.merges) + len(effective.splits)
    )
    if applier.all_already_applied():
        # every entry already applied — no-op succeeds without the hash gate
        stats.update(applied=0, skipped=total_entries, noop=1)
        if entry_outcomes:
            stats["entry_outcomes"] = entry_outcomes
        return [dict(r) for r in rows], [], stats

    if not decisions.is_v2() and decisions.based_on_label_input_hash != expected_hash:
        return None, [_stale_decisions_error(decisions, expected_hash)], stats

    new_rows = applier.transform()
    transform_errors = _partition_preservation_errors(rows, new_rows)
    if transform_errors:
        return None, transform_errors, stats
    stats.update(applied=applier.applied, skipped=applier.skipped)
    if entry_outcomes:
        stats["entry_outcomes"] = entry_outcomes
    if journal_root is not None:
        # Journal-after-durable-write: the records are computed here but NOT
        # appended — the caller appends them via `append_journal_entries`
        # only after the artifact commit (tmp.replace) succeeds, so the
        # journal never records decisions that were never committed.
        # Dry-run (journal_root=None) computes nothing and writes nothing.
        stats["journal_records"] = journal_entries_for_decisions(
            effective, new_rows, source_file=source_file, run_uuid=run_uuid
        )
    return new_rows, [], stats


def validate_decisions_document(
    document: str | dict[str, Any],
    community_rows: list[dict[str, Any]],
    *,
    source_name: str = "<inline>",
    graph: Any = None,
    adjacency: dict[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Validation-only decisions check against current community rows.

    Reuses the exact applier validation and v2 drift classification with no
    writes or ``apply_decisions`` side effects. v2 stale entries are
    skipped with warnings; v1 keeps the file-fatal global-hash gate.
    """
    import json as _json

    result: dict[str, Any] = {
        "valid": False,
        "schema": None,
        "errors": [],
        "warnings": [],
        "counts": {"labels": 0, "merges": 0, "splits": 0},
        "drift_entries": [],
        "skipped_entries": [],
    }

    doc: Any = document
    if isinstance(document, (str, bytes, bytearray)):
        try:
            doc = _json.loads(document)
        except (ValueError, TypeError) as exc:
            result["errors"].append(f"{source_name}: invalid JSON: {exc}")
            return result
    if not isinstance(doc, dict):
        result["errors"].append(
            f"{source_name}: decisions document must be a JSON object"
        )
        return result

    declared_schema = doc.get("schema", doc.get("schema_id"))
    if isinstance(declared_schema, str):
        result["schema"] = declared_schema
    try:
        decisions = CommunityDecisions.model_validate(doc)
    except ValidationError as exc:
        result["errors"].append(f"{source_name}: invalid decisions schema: {exc}")
        return result

    result["schema"] = decisions.schema_id
    result["counts"] = {
        "labels": len(decisions.labels),
        "merges": len(decisions.merges),
        "splits": len(decisions.splits),
    }
    expected_hash = compute_bundle_hash(community_rows, graph)

    effective = decisions
    if decisions.is_v2():
        hash_live = (
            decisions.based_on_label_input_hash is not None
            and decisions.based_on_label_input_hash == expected_hash
        )
        outcomes = _classify_entries(decisions, community_rows, hash_live)
        stale = [o for o in outcomes if o["outcome"] == "stale"]
        for outcome in stale:
            kind = outcome["kind"]
            index = outcome["index"]
            reason = outcome.get("reason") or "stale"
            if kind == "merge":
                drift: dict[str, Any] = {
                    "kind": kind,
                    "into": decisions.merges[index].into,
                    "reason": reason,
                }
            else:
                entry: Any = (
                    decisions.labels[index]
                    if kind == "label"
                    else decisions.splits[index]
                )
                drift = {
                    "kind": kind,
                    "community_id": entry.community_id,
                    "reason": reason,
                }
            result["drift_entries"].append(drift)
            result["skipped_entries"].append(
                {
                    "kind": kind,
                    "index": index,
                    "reason": reason,
                }
            )
            result["warnings"].append(
                f"{source_name}: {kind}[{index}] skipped: {reason}"
            )
        live = [o for o in outcomes if o["outcome"] == "live"]
        if not live:
            result["valid"] = True
            return result
        effective = _filtered_decisions(decisions, live)

    applier = _Applier(effective, community_rows, graph, adjacency=adjacency)
    errors = applier.validate()
    if errors:
        result["errors"] = errors
        return result

    if not decisions.is_v2():
        if applier.all_already_applied():
            result["valid"] = True
            return result
        if decisions.based_on_label_input_hash != expected_hash:
            result["errors"] = [_stale_decisions_error(decisions, expected_hash)]
            return result

    result["valid"] = True
    return result


def journal_entries_for_decisions(
    decisions: "CommunityDecisions",
    new_rows: list[dict[str, Any]],
    *,
    source_file: str = "",
    run_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """Build journal records for a successfully applied decisions file.

    Every entry is recorded — including already-applied no-ops — because
    the journal models desired end state, not mutations. Identity anchors
    are computed over POST-transform membership: a label on a merge target
    keys to the union it labels, so replay reconstitutes structure before
    re-stamping. Non-APPROVE merge verdicts produce no record (they applied
    nothing)."""
    by_id = {r.get("community_id"): r for r in new_rows}
    entries: list[dict[str, Any]] = []

    def _record(op: str, payload: dict, members: list[str]) -> dict[str, Any]:
        return {
            "op": op,
            "payload": payload,
            "member_digest": compute_member_digest(members),
            "member_ids": sorted(str(m) for m in members),
            "source_file": source_file,
            "run_uuid": run_uuid,
        }

    has_children = {
        r.get("parent_id") for r in new_rows if r.get("parent_id") is not None
    }
    for d in decisions.labels:
        row = by_id.get(d.community_id)
        if row is None:
            continue
        payload: dict[str, Any] = {
            "name": d.name,
            "summary": d.summary,
            "confidence": d.confidence,
            "target_role": ("interior" if d.community_id in has_children else "leaf"),
            "target_level": int(row.get("level") or 0),
        }
        parent = by_id.get(row.get("parent_id"))
        if parent is not None:
            payload["parent_digest"] = compute_member_digest(
                parent.get("member_entity_ids") or []
            )
        entries.append(
            _record(
                "label",
                payload,
                row.get("member_entity_ids") or [],
            )
        )
    for d in decisions.merges:
        if d.verdict != "APPROVE":
            continue
        row = by_id.get(d.into)
        if row is None:
            continue
        entries.append(
            _record(
                "merge",
                {"evidence": list(d.evidence)},
                row.get("member_entity_ids") or [],
            )
        )
    for d in decisions.splits:
        union: list[str] = sorted({e for g in d.sub_groups for e in g})
        if not union:
            continue
        entries.append(
            _record(
                "split",
                {
                    "sub_groups": [sorted(str(x) for x in g) for g in d.sub_groups],
                    "names": list(d.names) if d.names else None,
                    "evidence": list(d.evidence),
                },
                union,
            )
        )
    return entries
