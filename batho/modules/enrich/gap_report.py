"""Enrichment gap profiler — `enrich_profile` run-artifact payload.

Reads the built artifact (no re-analysis) and emits a structured gap report
mapping observed deficiencies to rule shapes a generator can write
deterministically. Runs automatically at the end of `batho build`/`batho
patch`; the gap list renders into `.batho/review/review.md` (§Gaps) while
the graph digest renders into `.batho/report/overview.md`.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from batho.modules.enrich.community_review import REVIEW_DIR
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="enrich_gap_report")

_REVIEW_MD_REF = f"`{REVIEW_DIR}/review.md`"

# Noise-path markers — compiled-in fallback for the --no-plugins path. The
# canonical source is the ``noise-paths`` core pack (spec §5 row 6); when a
# plugin host is active the pack data is consulted instead.
_NOISE_PATH_MARKERS_FALLBACK = (
    ".batho/",
    "graphify-out/",
    "node_modules/",
    "dist/",
    "build/",
    "vendor/",
    ".venv/",
    "venv/",
    "__pycache__/",
    ".tox/",
    "package-lock.json",
    "yarn.lock",
    "pipfile.lock",
    "poetry.lock",
    "cargo.lock",
    "go.sum",
    "gemfile.lock",
    ".tsbuildinfo",
)
_NOISE_SUFFIXES_FALLBACK = (".lock", ".tsbuildinfo", ".min.js", ".map")
_RATIONALE_PREFIXES = ("WHY:", "NOTE:", "FIXME:", "TODO:", "HACK:", "XXX:")

# Well-known container directories whose second level carries the import
# namespace rather than the first (``src/myapp/…`` → ``myapp``,
# ``sdk/plugin_api/…`` → ``plugin_api``). Language-agnostic path heuristics —
# over-inclusion is deliberate: it biases classification toward INTERNAL,
# the conservative direction (VB-4: under-credit quarantine rather than
# over-credit it).
_NAMESPACE_CONTAINER_DIRS = frozenset(
    {
        "src",
        "source",
        "sdk",
        "lib",
        "libs",
        "packages",
        "apps",
        "services",
        "pkg",
        "crates",
        "modules",
    }
)

# Receiver/relative reference shapes that are internal BY CONSTRUCTION in
# every repo of the language — never quarantinable workload regardless of
# the repo's package layout.
_RECEIVER_TARGET_PREFIXES = ("self.", "this.", "super.")


def first_party_segments_from_files(file_paths: Any) -> frozenset[str]:
    """Derive first-party namespace roots from repo-relative file paths.

    Top-level directories, plus second-level directories under well-known
    container dirs (``src/myapp/…`` yields both ``src`` and ``myapp``).
    Deterministic: input order does not matter. Language-agnostic — the
    heuristic judges path shape, never file content.
    """
    segments: set[str] = set()
    for raw in file_paths:
        fp = str(raw or "").strip().strip("/")
        if not fp:
            continue
        parts = [part for part in fp.split("/") if part]
        if not parts:
            continue
        first = parts[0]
        if first.startswith("."):
            continue
        if len(parts) == 1:
            # A top-level module FILE (``batho_cli.py``) — its stem is an
            # importable namespace root in most languages. Config/doc stems
            # (``README``) over-include harmlessly: the conservative direction.
            stem = first.split(".")[0]
            if stem:
                segments.add(stem.lower())
            continue
        segments.add(first.lower())
        if first in _NAMESPACE_CONTAINER_DIRS and len(parts) > 2:
            second = parts[1]
            if second and not second.startswith(".") and "." not in second:
                segments.add(second.lower())
    return frozenset(segments)


def stub_target_is_external(
    target: str, first_party: frozenset[str] | set[str] | None = None
) -> bool:
    """Classify a stub target name: external namespace vs internal workload.

    Externality is a property of the TARGET shape, not the importer context:
    receiver/relative references (``self.x``, ``this.x``, ``./x``) are
    internal in every repo; dotted targets rooted in a derived first-party
    segment are the repo's own resolution workload; dotted targets rooted
    elsewhere are external namespaces (third-party/stdlib); bare
    package-manager-shaped names (``@scope/pkg``, ``hyphenated-pkg``,
    ``host.tld/path``) are external packages. Bare simple names are
    ambiguous and classify INTERNAL — the conservative direction (val_bpb
    spec VB-4: degraded classification under-credits quarantine rather than
    over-crediting it).
    """
    text = str(target or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if lowered.startswith(_RECEIVER_TARGET_PREFIXES) or text.startswith("."):
        return False
    first = lowered.split(".")[0]
    if first.startswith("@"):
        return True
    if first_party and first in first_party:
        return False
    if "." in lowered:
        return True
    if "/" in text or "-" in text:
        return True
    return False


def _stub_target_text(e: Any) -> str:
    """Extract the target side of a stub id (after the last ``::``)."""
    text = str(getattr(e, "id", "") or "")
    if text.startswith("unresolved:"):
        text = text[len("unresolved:") :]
    if "::" in text:
        return text.rsplit("::", 1)[1]
    return str(getattr(e, "name", "") or "")


def _stub_target_is_external(
    e: Any, first_party: frozenset[str] | set[str] | None = None
) -> bool:
    """Classify a stub entity's target: external vs internal (VB-4)."""
    return stub_target_is_external(_stub_target_text(e), first_party)


def _noise_sets() -> tuple[frozenset[str], frozenset[str]]:
    """T33: noise markers from the ``noise-paths`` pack when a host is active."""
    try:
        from batho_plugin.runtime import get_active_plugin_host

        host = get_active_plugin_host()
    except Exception:
        host = None
    if host is not None:
        try:
            markers = host.get_set("noise_path_markers")
            suffixes = host.get_set("noise_suffixes")
            if markers or suffixes:
                return markers, suffixes
        except Exception as exc:
            LOGGER.debug("noise_pack_lookup_failed", error=str(exc))
    return frozenset(_NOISE_PATH_MARKERS_FALLBACK), frozenset(_NOISE_SUFFIXES_FALLBACK)


def _path_matches_noise(
    rel_path: str,
    markers: frozenset[str],
    suffixes: tuple[str, ...],
) -> bool:
    p = rel_path.lower().replace("\\", "/")
    if suffixes and p.endswith(suffixes):
        return True
    return any(marker in p for marker in markers)


def _is_noise_path(rel_path: str) -> bool:
    markers, suffixes = _noise_sets()
    return _path_matches_noise(rel_path, markers, tuple(sorted(suffixes)))


def noise_sets() -> tuple[frozenset[str], frozenset[str]]:
    """Public boundary for the engine's noise-path marker/suffix sets."""
    return _noise_sets()


def is_noise_path(rel_path: str) -> bool:
    """Public boundary for the engine's noise-path predicate."""
    return _is_noise_path(rel_path)


def _pctiles(sorted_vals: list[int], pcts=(50, 95, 99)) -> dict[str, int]:
    out = {}
    n = len(sorted_vals)
    for p in pcts:
        idx = min(n - 1, int(n * p / 100)) if n else 0
        out[f"p{p}"] = sorted_vals[idx] if n else 0
    return out


def _leaf_top_communities(communities: list[dict], k: int = 5) -> list[dict]:
    """Spec C1: top-k non-absorbed LEAF communities. Interior rows
    double-count their descendants' entities, so the leaf partition is the
    meaningful ranking. Leaf = no other live row is parented to it.
    Sorted by entity_count desc, tie-break community_id asc; label fallback
    llm_label ?? heuristic_label ?? name."""
    live = [c for c in communities if c.get("absorbed_into") is None]
    interior_ids = {c.get("parent_id") for c in live if c.get("parent_id") is not None}
    return [
        {
            "community_id": c.get("community_id"),
            "label": c.get("llm_label") or c.get("heuristic_label") or c.get("name"),
            "entity_count": c.get("entity_count") or 0,
            "file_count": c.get("file_count") or 0,
            "level": c.get("level"),
        }
        for c in sorted(
            (c for c in live if c.get("community_id") not in interior_ids),
            key=lambda r: (-(r.get("entity_count") or 0), r.get("community_id") or 0),
        )[:k]
    ]


def community_summary_payload(communities: list[dict]) -> dict:
    """The profile payload's ``communities`` section — extracted so
    `batho communities apply` can refresh report state from post-decision
    rows without a full gap-report rebuild.

    Absorbed merge tombstones (``absorbed_into`` set) are excluded from
    every count — consistent with the review-bundle builder, the CLI
    list, and the MCP overview; `_cmd_apply` feeds post-merge rows that
    contain the just-created tombstones by construction."""
    live = [c for c in communities if c.get("absorbed_into") is None]
    comm_singletons = sum(
        1 for c in live if (c.get("entity_count") or 0) <= 1 or c.get("is_singleton")
    )
    return {
        "count": len(live),
        "singletons": comm_singletons,
        "singleton_ratio": round(comm_singletons / len(live), 3) if live else None,
        "top": _leaf_top_communities(live),
    }


def sample_entity_id(entity) -> str:
    """Entity id accessor tolerant of object- and dict-shaped records."""
    if isinstance(entity, dict):
        return str(entity.get("entity_id") or entity.get("id") or "")
    return str(getattr(entity, "id", "") or "")


def stratified_sample_ids(ents, key_fn, k):
    """Deterministic proportional sample across key_fn strata.

    First-k-in-iteration-order sampling surfaces whatever clumps first in
    extraction order — for stub populations that is the exotic minority
    tail, which misrepresents the population agents author rules from.
    Slots are allocated proportionally across strata (largest remainder;
    ties by larger stratum then key asc); within a stratum the first
    members by sorted entity id are chosen. Same input ⇒ byte-identical
    output. Members may be entity objects or record dicts.
    """
    if k <= 0 or not ents:
        return []
    if len(ents) <= k:
        return sorted(sample_entity_id(e) for e in ents)
    strata: dict[str, list] = {}
    for e in ents:
        strata.setdefault(key_fn(e), []).append(e)
    total = len(ents)
    alloc: dict[str, int] = {}
    order: list[tuple[float, int, str]] = []
    for key, members in strata.items():
        share = len(members) * k / total
        floor = min(int(share), len(members))
        alloc[key] = floor
        order.append((share - floor, len(members), key))
    order.sort(key=lambda t: (-t[0], -t[1], t[2]))
    leftover = k - sum(alloc.values())
    while leftover > 0:
        progressed = False
        for _frac, size, key in order:
            if leftover <= 0:
                break
            if alloc[key] < size:
                alloc[key] += 1
                leftover -= 1
                progressed = True
        if not progressed:
            break
    out: list[str] = []
    for key in sorted(strata, key=lambda kk: (-len(strata[kk]), kk)):
        members = sorted(strata[key], key=sample_entity_id)
        out.extend(sample_entity_id(e) for e in members[: alloc[key]])
    return sorted(out)


def stub_class_key_from_name(name: str) -> str:
    """Target-shape stratum key for one stub name.

    Dotted targets group by first segment (`batho`, `self`, `db`); bare
    targets keep their full name (identical bare names across call sites
    are one meaningful class); dot-prefixed relative imports group as a
    single class.
    """
    name = str(name or "")
    if name.startswith("."):
        return "<relative>"
    return name.partition(".")[0]


def stub_class_key(entity) -> str:
    """Stratum key for unresolved-stub samples — object or dict record."""
    if isinstance(entity, dict):
        return stub_class_key_from_name(str(entity.get("name") or ""))
    return stub_class_key_from_name(str(getattr(entity, "name", "") or ""))


def build_gap_report(
    db: Any,
    run_internal_id: int | None = None,
    run_uuid: str | None = None,
    root: Path | None = None,
    top_n: int = 15,
    sample_k: int = 8,
    preloaded: tuple | None = None,
) -> dict:
    """Assemble the gap report from a built artifact (db must be open on root).

    `run_internal_id`/`run_uuid` default to the latest run when omitted.
    ``preloaded`` optionally supplies ``(graph, file_views, tracking,
    eid_to_relfile)`` from :func:`orchestrator.shared.load_graph_from_artifact`
    so callers can share one graph load across reports.
    """
    from batho.orchestrator.shared import load_graph_from_artifact

    if run_uuid is None:
        run_uuid = db.get_latest_run_id()
        if run_uuid is None:
            raise RuntimeError("No artifact run found — run `batho build` first.")
    if run_internal_id is None:
        run_internal_id = db.get_run_internal_id(run_uuid)
    if root is None:
        root = Path(getattr(db, "repo_root", "."))

    if preloaded is not None:
        graph, file_views, tracking, eid_to_relfile = preloaded
    else:
        graph, file_views, tracking, eid_to_relfile = load_graph_from_artifact(
            db, run_internal_id, root, include_storage=False
        )

    entities = list(graph.entities.values())
    total = len(entities)

    # --- entity-type distribution + ghost ratio ---
    def _is_stub(e) -> bool:
        if str(e.id).startswith("unresolved:"):
            return True
        md = getattr(e, "metadata", None) or {}
        return md.get("stub_resolution_state") == "pending"

    def _is_quarantined(e) -> bool:
        md = getattr(e, "metadata", None) or {}
        return bool(md.get("bsg.noise") or md.get("bsg.quarantined"))

    type_dist = Counter(str(getattr(e, "type", "?")).split(".")[-1] for e in entities)
    unresolved_all = [e for e in entities if _is_stub(e)]
    # The gap is a work order: it fires on the ACTIONABLE stub subset only —
    #   not resolved (a resolved contextual stub is not unresolved work),
    #   not quarantined (quarantining them — the gap's own suggested rule
    #   shape — closes it),
    #   not pruned (Phase-4 pruning deliberately classifies common-method-
    #   on-unknown-receiver stubs as noise; they are unresolvable by design
    #   and counting them makes the gap permanently uncloseable — pruned
    #   counts stay visible in the resolution-quality states breakdown).
    # Pending stubs remain: they are the resolution workload (targeted
    # import-map rules), not quarantine targets.
    unresolved = [
        e
        for e in unresolved_all
        if not _is_quarantined(e)
        and (getattr(e, "metadata", None) or {}).get("stub_resolution_state")
        not in ("resolved", "pruned")
    ]
    unresolved_names = Counter(e.name for e in unresolved)
    external = [
        e for e in entities if "external" in str(getattr(e, "type", "")).lower()
    ]

    # Resolution-quality metrics (T5 persistence): stub states, dangling
    # edges, and stub→stub/self pollution — the write-side health numbers.
    stub_states: Counter = Counter()
    for e in entities:
        if str(e.id).startswith("unresolved:"):
            md = getattr(e, "metadata", None) or {}
            stub_states[str(md.get("stub_resolution_state", "unknown"))] += 1
    stub_to_stub = 0
    stub_self = 0
    for e in entities:
        if not str(e.id).startswith("unresolved:"):
            continue
        md = getattr(e, "metadata", None) or {}
        target = md.get("resolved_target_id")
        if not target:
            continue
        if target == e.id:
            stub_self += 1
        elif str(target).startswith("unresolved:"):
            stub_to_stub += 1
    # Quarantined-stub disposition split (val_bpb VB-4): external quarantine
    # is a legitimate closure; internal quarantine HIDES work — the `hidden`
    # pressure axis counts only the internal side. First-party namespace
    # roots derive from the repo's own file layout (population scan, once)
    # — never from the importer context embedded in stub ids.
    first_party = first_party_segments_from_files(
        eid_to_relfile.values() if eid_to_relfile else ()
    )
    quarantined_internal_stubs = 0
    quarantined_external_stubs = 0
    for e in unresolved_all:
        if not _is_quarantined(e):
            continue
        if _stub_target_is_external(e, first_party):
            quarantined_external_stubs += 1
        else:
            quarantined_internal_stubs += 1
    dangling_edges = sum(
        1
        for r in graph.relationships
        if str(getattr(r, "source_id", "")).startswith("unresolved:")
        or str(getattr(r, "target_id", "")).startswith("unresolved:")
    )
    # Truly-broken edges: either endpoint absent from the entity set (outside
    # unresolved-stub references) — the corruption signal for the val_bpb
    # integrity gate (VB-5). Edges referencing unresolved STUBS are unresolved
    # work (the `stub` axis), not corruption — counting them here would
    # double-count the stub phenomenon and pin the score on healthy-but-
    # unresolved graphs. Both source and target endpoints are checked: an
    # edge whose source is missing is just as corrupt as one whose target is.
    entity_ids = set(graph.entities.keys())

    def _is_broken_endpoint(endpoint: Any) -> bool:
        text = str(endpoint or "")
        return not text.startswith("unresolved:") and text not in entity_ids

    dangling_edges_broken = sum(
        1
        for r in graph.relationships
        if _is_broken_endpoint(getattr(r, "source_id", ""))
        or _is_broken_endpoint(getattr(r, "target_id", ""))
    )

    # --- noise-path entities ---
    # Resolve plugin-host marker/suffix sets once per report; per-entity
    # re-resolution of the active host is wasted work.
    noise_markers, noise_suffixes = _noise_sets()
    noise_suffix_tuple = tuple(sorted(noise_suffixes))

    def _is_noise(rel_path: str) -> bool:
        return _path_matches_noise(rel_path, noise_markers, noise_suffix_tuple)

    noise_ents = [e for e in entities if _is_noise(eid_to_relfile.get(e.id, ""))]
    noise_by_dir = Counter(
        eid_to_relfile[e.id].split("/")[0] for e in noise_ents if e.id in eid_to_relfile
    )

    # --- coverage stats ---
    def _meta(e, key):
        m = getattr(e, "metadata", None) or {}
        return m.get(key)

    categorized = sum(1 for e in entities if _meta(e, "bsg.category"))
    tagged_rules = sum(1 for e in entities if _meta(e, "bsg.rules"))
    domain_tagged = sum(1 for e in entities if _meta(e, "bsg.domain"))
    service_tagged = sum(1 for e in entities if _meta(e, "bsg.service_tag"))
    quarantined = sum(
        1 for e in entities if _meta(e, "bsg.noise") or _meta(e, "bsg.quarantined")
    )

    # vendor/generated-looking files categorized as SOURCE — count ALL
    # matches (magnitude matters); samples are stratified per top dir.
    miscat_ents = [
        e
        for e in entities
        if _is_noise(eid_to_relfile.get(e.id, ""))
        and str(_meta(e, "bsg.category") or "").upper() == "SOURCE"
    ]
    miscat_count = len(miscat_ents)

    # --- degree distribution (fan-in, including zero-inbound entities) ---
    inbound = Counter(r.target_id for r in graph.relationships)
    degrees = sorted(inbound.get(e.id, 0) for e in entities)
    degree_hist = {
        "max": degrees[-1] if degrees else 0,
        "mean": round(sum(degrees) / len(degrees), 2) if degrees else 0,
        **_pctiles(degrees),
    }
    top_inbound = [
        {"entity_id": eid, "inbound": c} for eid, c in inbound.most_common(top_n)
    ]

    # --- comment-block density + rationale patterns ---
    comment_ents = [
        e for e in entities if "comment" in str(getattr(e, "type", "")).lower()
    ]
    rationale = Counter()
    for e in comment_ents:
        name = str(getattr(e, "name", "") or "").upper()
        for prefix in _RATIONALE_PREFIXES:
            if name.startswith(prefix):
                rationale[prefix.rstrip(":")] += 1

    # --- manifest fingerprints ---
    # Ecosystem identity comes from the detection plugins' stamps
    # (bsg.package_manager on manifest-file entities); only ecosystems the
    # plugins cannot stamp (docker, github-actions) fall back to local
    # filename matching.
    tracked_paths = list(tracking.keys())
    manifests_found: dict[str, str] = {}
    _PKG_MANAGER_TO_ECO = {
        "npm": "npm/nodejs",
        "yarn": "npm/nodejs",
        "pnpm": "npm/nodejs",
        "pip": "pip",
        "poetry": "python",
        "setuptools": "python-setuptools",
        "cargo": "cargo",
        "go modules": "go-modules",
        "maven": "maven",
        "gradle": "gradle",
        "composer": "composer",
        "bundler": "bundler",
        "dart-pub": "dart-pub",
        "gradle-kotlin": "gradle-kotlin",
    }
    for e in entities:
        pm = _meta(e, "bsg.package_manager")
        if not pm:
            continue
        eco = _PKG_MANAGER_TO_ECO.get(str(pm).strip().lower())
        fp = str(getattr(e, "file", "") or "")
        if eco and fp:
            manifests_found[fp] = eco
    _UNSTAMPABLE_MARKERS = {
        "dockerfile": "docker",
        "docker-compose.yml": "docker-compose",
        "docker-compose.yaml": "docker-compose",
        ".github/workflows/": "github-actions",
    }
    for fp in tracked_paths:
        lp = fp.lower()
        base = lp.split("/")[-1]
        for marker, eco in _UNSTAMPABLE_MARKERS.items():
            if marker.endswith("/"):
                # Directory marker (e.g. ".github/workflows/") — match any
                # file living under that directory, at any depth.
                if lp.startswith(marker) or f"/{marker}" in lp:
                    manifests_found[fp] = eco
            elif base == marker or lp.endswith(marker):
                manifests_found[fp] = eco

    top_level_dirs = sorted({fp.split("/")[0] for fp in tracked_paths if "/" in fp})

    # --- communities ---
    communities = []
    try:
        communities = db.read_table("communities", raise_on_error=True).to_pylist()
    except Exception as exc:
        LOGGER.warning(
            "gap_report_communities_read_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        communities = []

    # --- gap synthesis ---
    gaps = []

    def _topdir_key(entity) -> str:
        rel = eid_to_relfile.get(entity.id, "")
        return rel.split("/")[0] if "/" in rel else rel or "<unknown>"

    noise_unquarantined = [
        e
        for e in noise_ents
        if not (_meta(e, "bsg.noise") or _meta(e, "bsg.quarantined"))
    ]
    if noise_unquarantined:
        gaps.append(
            {
                "gap": "noise_path_entities_not_quarantined",
                "count": len(noise_unquarantined),
                "samples": stratified_sample_ids(noise_unquarantined, _topdir_key, sample_k),
                "samples_method": "stratified:top-dir",
                "by_top_dir": dict(noise_by_dir.most_common(10)),
                "suggested_rule_shape": "file_patterns -> bsg.noise + bsg.quarantined",
            }
        )
    if unresolved and total:
        ratio = len(unresolved) / total
        stub_strata = Counter(stub_class_key(e) for e in unresolved)
        gaps.append(
            {
                "gap": "unresolved_stub_density",
                "count": len(unresolved),
                "ratio": round(ratio, 4),
                "quarantined_stubs": len(unresolved_all) - len(unresolved),
                "top_targets": dict(unresolved_names.most_common(top_n)),
                "samples": stratified_sample_ids(unresolved, stub_class_key, sample_k),
                "samples_method": "stratified:target-shape",
                "sample_strata": dict(stub_strata.most_common(15)),
                "suggested_rule_shape": (
                    "targeted name_patterns per top target -> import-map "
                    "resolution (pending stubs may still resolve); "
                    "permanently-unresolvable classes -> bsg.quarantined"
                ),
            }
        )
    uncategorized = total - categorized
    if total and uncategorized / total > 0.5:
        gaps.append(
            {
                "gap": "low_category_coverage",
                "count": uncategorized,
                "uncategorized_pct": round(100 * uncategorized / total, 1),
                "suggested_rule_shape": "file_patterns -> assign_category (TEST/DOC/CONFIG/GENERATED/VENDOR)",
            }
        )
    if miscat_ents:
        miscat_samples = stratified_sample_ids(miscat_ents, _topdir_key, sample_k)
        gaps.append(
            {
                "gap": "generated_or_vendor_files_marked_source",
                "count": miscat_count,
                "samples": miscat_samples,
                "samples_method": "stratified:top-dir",
                "suggested_rule_shape": "file_patterns -> assign_category:GENERATED/VENDOR",
            }
        )
    else:
        miscat_samples = []
    if total and domain_tagged / total < 0.5 and len(top_level_dirs) >= 3:
        gaps.append(
            {
                "gap": "domain_taxonomy_missing",
                "count": total - domain_tagged,
                "domain_coverage_pct": round(100 * domain_tagged / max(total, 1), 1),
                "top_level_dirs": top_level_dirs[:20],
                "suggested_rule_shape": "file_patterns per top-level dir -> metadata:{bsg.domain: <name>} (feeds L0 community tier)",
            }
        )

    return {
        "schema_version": "enrich-profile.v1",
        "root": str(root),
        "run_uuid": run_uuid,
        "totals": {
            "entities": total,
            "relationships": len(graph.relationships),
            "files": len(tracking),
            "unresolved_stubs": len(unresolved),
            "external_symbols": len(external),
            "quarantined": quarantined,
            "rule_tagged_entities": tagged_rules,
            "miscategorized_source": miscat_count,
        },
        "resolution_quality": {
            "stub_states": dict(stub_states),
            "stub_to_stub": stub_to_stub,
            "stub_self": stub_self,
            "dangling_edges": dangling_edges,
            "dangling_edge_pct": round(
                100 * dangling_edges / max(len(graph.relationships), 1), 1
            ),
            "dangling_edges_broken": dangling_edges_broken,
            "dangling_edges_broken_pct": round(
                100 * dangling_edges_broken / max(len(graph.relationships), 1), 1
            ),
            "quarantined_internal_stubs": quarantined_internal_stubs,
            "quarantined_external_stubs": quarantined_external_stubs,
            "first_party_segments": sorted(first_party),
        },
        "entity_type_distribution": dict(type_dist.most_common()),
        "noise": {
            "entities_in_noise_paths": len(noise_ents),
            "unquarantined_noise": len(noise_unquarantined),
            "by_top_dir": dict(noise_by_dir.most_common(15)),
        },
        "coverage": {
            "category_pct": round(100 * categorized / max(total, 1), 1),
            "domain_pct": round(100 * domain_tagged / max(total, 1), 1),
            "service_tag_pct": round(100 * service_tagged / max(total, 1), 1),
            "miscategorized_source_samples": miscat_samples,
        },
        "degree": {
            "inbound_histogram": degree_hist,
            "top_inbound": top_inbound,
        },
        "comments": {
            "comment_entities": len(comment_ents),
            "comment_density": round(len(comment_ents) / max(total, 1), 4),
            "rationale_patterns": dict(rationale),
        },
        "manifests": {
            "detected": manifests_found,
            "top_level_dirs": top_level_dirs,
        },
        "communities": community_summary_payload(communities),
        "gaps": gaps,
    }


def _fmt(n: int | float | None) -> str:
    """Thousands-separated display for counts (None → em dash)."""
    return f"{n:,}" if n is not None else "—"


def _kfmt(n: int) -> str:
    """Compact display for large counts (69828 → 69.8k)."""
    return f"{n / 1000:.1f}k" if n >= 10_000 else f"{n:,}"


def _bar(value: float, max_value: float, width: int = 10) -> str:
    """Proportional block bar for table columns (deterministic)."""
    if max_value <= 0:
        return "░" * width
    filled = round(width * value / max_value)
    return "█" * filled + "░" * (width - filled)


def _pct_bar(pct: float | None, width: int = 10) -> str:
    """Block bar for a 0-100 percentage."""
    if pct is None:
        return "░" * width
    filled = round(width * pct / 100)
    return "█" * filled + "░" * (width - filled)


def render_gaps_section(report: dict) -> str:
    """Gaps section — rendered into review.md (report.render_review_md)."""
    gaps = report["gaps"]
    lines = ["## Gaps", ""]
    if not gaps:
        lines.append("None — graph looks clean.")
        return "\n".join(lines) + "\n"
    lines += ["| gap | count | suggested rule shape |", "|---|---|---|"]
    for g in gaps:
        count = _fmt(g["count"])
        if g.get("ratio") is not None:
            count += f" ({round(100 * g['ratio'], 1)}%)"
        lines.append(
            f"| `{g['gap']}` | {count} " f"| `{g.get('suggested_rule_shape', '')}` |"
        )
    lines.append("")
    for i, g in enumerate(gaps, 1):
        lines += [f"### {i}. {g['gap']}", ""]
        if g.get("by_top_dir"):
            by_dir = ", ".join(f"{d} {n}" for d, n in g["by_top_dir"].items())
            lines += [f"_by dir: {by_dir}_", ""]
        samples = g.get("samples") or []
        if samples:
            if len(samples) > 3:
                method = g.get("samples_method")
                method_note = f" — {method}" if method else ""
                lines += [
                    f"_samples (3 of {len(samples)}{method_note} — full set: "
                    "`enrich_profile.gaps` run artifact):_",
                    "",
                ]
            for s in samples[:3]:
                lines.append(f"- `{s}`")
            lines.append("")
    return "\n".join(lines) + "\n"


def render_overview_md(
    report: dict,
    context_overview: dict | None = None,
    score: dict | None = None,
    community_review: dict | None = None,
    plugin_md: str = "",
) -> str:
    """overview.md — graph digest for humans and agents.

    Canonical layout: docs-local/enrich-report-overview-review/
    example-overview.md. Gaps are NOT rendered here — they live in
    review.md (render_gaps_section).
    """
    t = report["totals"]
    cov = report["coverage"]
    comm = report["communities"]
    stub_pct = round(100 * t["unresolved_stubs"] / max(t["entities"], 1), 1)

    lines = [
        "# Graph Overview",
        "",
        f"_run `{report['run_uuid']}` — {report['root']}_",
        "",
    ]

    tldr = (
        f"**TL;DR** — {_kfmt(t['entities'])} entities across "
        f"{_fmt(t['files'])} files · {cov['category_pct']}% categorized"
    )
    if comm.get("count") is not None:
        tldr += f" · {comm['count']} communities"
    lines += [f"> {tldr}."]
    actionable = []
    if report["gaps"]:
        actionable.append(f"{len(report['gaps'])} gaps")
    if score and score.get("rules"):
        revisit = sum(
            1
            for r in score["rules"]
            if r["verdict"] in ("regenerate", "disable", "stale")
        )
        if revisit:
            actionable.append(f"{revisit} rules to revisit")
    if community_review and community_review.get("candidates"):
        actionable.append(f"{community_review['candidates']} community candidates")
    if actionable:
        lines += [
            f"> Actionables live in {_REVIEW_MD_REF} " f"({' · '.join(actionable)})."
        ]
    lines += ["", "---", ""]

    lines += [
        "## At a Glance",
        "",
        "| entities | relationships | files | unresolved stubs | quarantined |",
        "|---|---|---|---|---|",
        f"| {_kfmt(t['entities'])} | {_fmt(t['relationships'])} | {_fmt(t['files'])} "
        f"| {_fmt(t['unresolved_stubs'])} ({stub_pct}%) | {_fmt(t['quarantined'])} |",
        "",
        "---",
        "",
    ]

    top = comm.get("top") or []
    if top:
        max_ents = max(c["entity_count"] for c in top) or 1
        lines += [
            "## Top Communities",
            "",
            "| # | community | entities | files | level | size |",
            "|---|---|---|---|---|---|",
        ]
        for c in top:
            lines.append(
                f"| {c['community_id']} | {c['label']} | {_fmt(c['entity_count'])} "
                f"| {_fmt(c['file_count'])} | L{c['level'] or 0} "
                f"| {_bar(c['entity_count'], max_ents)} |"
            )
        lines += [
            "",
            f"_top {len(top)} of {comm['count']} communities by entity count "
            "— full hierarchy: `batho communities list --tree`_",
            "",
            "---",
            "",
        ]

    comp: list[str] = []
    cats_items: list[tuple[str, int | None]] = []
    if context_overview:
        cats = context_overview.get("categories") or {}
        if isinstance(cats, dict):
            cats_items = sorted(cats.items(), key=lambda kv: -kv[1])
        elif isinstance(cats, list):
            # metrics.py emits [{extension, files, count}, ...] — render
            # extension + count, not the raw dict.
            cats_items = [
                (str(c.get("extension") or "?"), c.get("count"))
                for c in cats
                if isinstance(c, dict)
            ]
            cats_items.sort(key=lambda kv: -(kv[1] or 0))
    if cats_items:
        shown = cats_items[:12]
        chips = " · ".join(
            f"`{k}` {_fmt(v)}" if v is not None else f"`{k}`" for k, v in shown
        )
        comp += [
            f"**File Categories** ({len(shown)} of {len(cats_items)})",
            "",
            chips,
            "",
        ]
    type_items = list(report["entity_type_distribution"].items())
    if type_items:
        shown_types = type_items[:15]
        half = (len(shown_types) + 1) // 2
        left, right = shown_types[:half], shown_types[half:]
        comp += [
            f"**Entity Types** ({len(shown_types)} of {len(type_items)})",
            "",
            "| type | count | type | count |",
            "|---|---|---|---|",
        ]
        for i in range(half):
            lk, lv = left[i]
            rk, rv = right[i] if i < len(right) else ("", None)
            comp.append(
                f"| {lk} | {_fmt(lv)} | {rk} | {_fmt(rv) if rv is not None else ''} |"
            )
        comp.append("")
    if comp:
        lines += ["## Composition", "", *comp, "---", ""]

    lines += [
        "## Coverage",
        "",
        "| tag | coverage | |",
        "|---|---|---|",
        f"| category | {cov['category_pct']}% | {_pct_bar(cov['category_pct'])} |",
        f"| domain (bsg.domain) | {cov['domain_pct']}% | {_pct_bar(cov['domain_pct'])} |",
        f"| service tag | {cov['service_tag_pct']}% | {_pct_bar(cov['service_tag_pct'])} |",
        "",
        "---",
        "",
    ]

    d = report["degree"]["inbound_histogram"]
    rq = report.get("resolution_quality", {})
    gap_names = {g["gap"] for g in report["gaps"]}
    dangling_pct = rq.get("dangling_edge_pct", 0)
    stub_states = rq.get("stub_states") or {}
    states_str = " · ".join(f"{k} {_fmt(v)}" for k, v in sorted(stub_states.items()))
    noise = report["noise"]
    noise_assessment = (
        f"→ {_REVIEW_MD_REF} §Gaps" if noise["unquarantined_noise"] else "clean"
    )
    stub_assessment = (
        f"→ {_REVIEW_MD_REF} §Gaps" if "unresolved_stub_density" in gap_names else "—"
    )
    lines += [
        "## Structure Health",
        "",
        "| signal | value | assessment |",
        "|---|---|---|",
        f"| fan-in p50 / p95 / p99 / max "
        f"| {d['p50']} / {d['p95']} / {d['p99']} / {_fmt(d['max'])} "
        f"| {'hub-heavy tail' if d['max'] >= 100 else '—'} |",
        f"| noise-path entities "
        f"| {_fmt(noise['entities_in_noise_paths'])} "
        f"({noise['unquarantined_noise']} unquarantined) "
        f"| {noise_assessment} |",
        f"| unresolved stubs "
        f"| {_fmt(t['unresolved_stubs'])} ({stub_pct}%) "
        f"| {stub_assessment} |",
        f"| stub states | {states_str or '—'} | — |",
        f"| stub→stub / self resolutions "
        f"| {rq.get('stub_to_stub', 0)} / {rq.get('stub_self', 0)} "
        f"| {'clean' if not (rq.get('stub_to_stub') or rq.get('stub_self')) else 'polluted'} |",
        f"| dangling edges "
        f"| {_fmt(rq.get('dangling_edges', 0))} ({dangling_pct}%) "
        f"| {'elevated' if dangling_pct >= 20 else '—'} |",
        "",
        "---",
        "",
    ]

    if plugin_md:
        lines += [plugin_md.strip("\n"), "", "---", ""]
    lines += [
        "## See Also",
        "",
        f"Gaps → {_REVIEW_MD_REF} §Gaps · Rule fitness → {_REVIEW_MD_REF} "
        "§Rule Fitness · Community review → "
        f"{_REVIEW_MD_REF} §Community Review",
    ]
    return "\n".join(lines) + "\n"
