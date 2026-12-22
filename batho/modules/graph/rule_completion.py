"""batho/modules/graph/rule_completion.py — post-extraction rule completion pass.

Design note: two entity classes escape correct worker-time evaluation —
synthesized entities (module entities minted post-extraction, never seen by
workers) and contextual stubs whose rules reference post-pass keys
(``stub_resolution_state`` etc. only exist after resolution finalizes). This
pass re-evaluates both inside ``build_graph`` — after resolution, BEFORE
``graph.compact()`` — because the compacted Arrow backend is read-only:
evaluating post-compact made every ``update_entity`` raise, and the
per-file exception isolation swallowed it, so hits were counted in telemetry
while the stamps silently never persisted (the build/apply asymmetry this
pass exists to close). Placement inside graph assembly is load-bearing, not
a convenience.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="graph.rule_completion")


def run_rule_completion_pass(
    graph: Any,
    all_rules: list,
    root: Path,
    stub_meta_channel: dict[str, dict[str, Any]] | None = None,
    fail_on_rule_error: bool = False,
) -> dict[str, Any]:
    """Evaluate rules over entity classes workers cannot correctly stamp.

    Per-file evaluation mirrors worker semantics exactly: same engine entry
    point, non-bidirectional rules, per-file error isolation. Stamps are
    written back through ``graph.update_entity`` (the backend mutation API —
    never ``graph.entities[id] = e``, which raises post-compact on Arrow).
    Stub stamps additionally merge into ``stub_meta_channel`` (the
    indexer-side dict forwarded to ``set_stub_resolutions``) because
    precompiled worker blobs — written before resolution — are the
    authoritative rows for stub entities, and the writer's finalize merge is
    the only channel that patches them post-hoc. Merge semantics are
    additive: the completion pass never strips (full subtractive convergence
    remains `plugins apply`'s job).

    Returns ``{"evaluated": int, "hits": {rule: entities_newly_stamped},
    "plugins": {rule: plugin}}`` — the hit counts must merge into run rule
    telemetry or rules that hit primarily through this pass show phantom
    zero-hit fitness at build.
    """
    empty = {"evaluated": 0, "hits": {}, "plugins": {}}
    try:
        if not all_rules:
            return empty
        from batho_plugin.rule_engine import (
            RuleApplicationError,
            apply_bsg_rules_to_entities,
            rule_referenced_metadata_keys,
        )

        from batho.modules.storage.arrow_bundle.writer import (
            STUB_POSTPASS_META_KEYS,
        )

        # Rules whose match outcome can change when resolution finalizes —
        # the only rules worth re-evaluating over stubs post-pass.
        postpass_rules = [
            r
            for r in all_rules
            if not r.bidirectional
            and (rule_referenced_metadata_keys(r) & STUB_POSTPASS_META_KEYS)
        ]

        synth_by_file: dict[str, list] = defaultdict(list)
        stub_by_file: dict[str, list] = defaultdict(list)
        for ent in graph.entities.values():
            md = getattr(ent, "metadata", None) or {}
            if md.get("synthesized"):
                synth_by_file[ent.file].append(ent)
            elif postpass_rules and getattr(ent, "is_contextual_stub", False):
                stub_by_file[ent.file].append(ent)

        evaluated = 0
        hits: dict[str, int] = {}
        plugins_by_rule = {
            r.rule_id: (getattr(r, "plugin", "") or "") for r in all_rules
        }

        def _count_new_hits(before_md: dict[str, dict], updated_ents: list) -> None:
            for u in updated_ents:
                if u is None:
                    continue
                old_rules = (before_md.get(u.id) or {}).get("bsg.rules") or []
                if not isinstance(old_rules, list):
                    old_rules = []
                new_rules = (u.metadata or {}).get("bsg.rules") or []
                if not isinstance(new_rules, list):
                    continue
                for rn in set(new_rules) - set(old_rules):
                    hits[rn] = hits.get(rn, 0) + 1

        def _write_back(u: Any) -> bool:
            """Persist the evolved entity in the graph. Prefers the backend
            mutation API (``update_entity``); falls back to item assignment
            for plain dict-backed graphs (test fixtures, embedders). On the
            compacted Arrow backend the API raises — the pass runs pre-compact
            inside build_graph, so this is always legal there — but guard
            anyway: a skipped write must not abort the file's channel merges.
            """
            try:
                if hasattr(graph, "update_entity"):
                    graph.update_entity(u.id, u)
                else:
                    graph.entities[u.id] = u
                return True
            except Exception as exc:
                LOGGER.warning(
                    "rule_completion_writeback_failed",
                    entity=u.id[-80:],
                    error=str(exc),
                )
                return False

        for fp, ents in sorted(synth_by_file.items()):
            try:
                before = {e.id: dict(e.metadata or {}) for e in ents}
                updated, _audit = apply_bsg_rules_to_entities(
                    list(ents),
                    [],
                    all_rules,
                    str(root),
                    fp,
                    fail_on_rule_error=fail_on_rule_error,
                )
                # Hit attribution is gated on write-back success: a stamp
                # that never persisted must not count as a hit (that is the
                # phantom-hit divergence this pass exists to close).
                for u in updated:
                    if u is None or u.id not in graph.entities:
                        continue
                    if _write_back(u):
                        _count_new_hits(before, [u])
                evaluated += len(updated)
            except RuleApplicationError:
                raise
            except Exception as exc:
                LOGGER.warning("synth_rule_eval_failed", file=fp, error=str(exc))

        stub_rematched = 0
        for fp, ents in sorted(stub_by_file.items()):
            try:
                before = {e.id: dict(e.metadata or {}) for e in ents}
                updated, _audit = apply_bsg_rules_to_entities(
                    list(ents),
                    [],
                    postpass_rules,
                    str(root),
                    fp,
                    fail_on_rule_error=fail_on_rule_error,
                )
                for u in updated:
                    if u is None or u.id not in graph.entities:
                        continue
                    if not _write_back(u):
                        continue
                    _count_new_hits(before, [u])
                    new_md = dict(u.metadata or {})
                    old_md = before.get(u.id, {})
                    diff = {
                        k: v
                        for k, v in new_md.items()
                        if k not in old_md or old_md[k] != v
                    }
                    # The channel merge is gated on the same write-back
                    # success as hit attribution — the two persistence
                    # channels must never diverge.
                    if diff and stub_meta_channel is not None:
                        stub_meta_channel[u.id] = {
                            **stub_meta_channel.get(u.id, {}),
                            **diff,
                        }
                    if diff:
                        stub_rematched += 1
                evaluated += len(updated)
            except RuleApplicationError:
                raise
            except Exception as exc:
                LOGGER.warning("stub_rule_completion_failed", file=fp, error=str(exc))

        if evaluated:
            LOGGER.info(
                "rule_completion_pass_complete",
                entities=evaluated,
                synthesized_files=len(synth_by_file),
                stub_files=len(stub_by_file),
                stubs_rematched=stub_rematched,
            )
        return {"evaluated": evaluated, "hits": hits, "plugins": plugins_by_rule}
    except Exception as exc:
        LOGGER.warning("rule_completion_pass_skipped", error=str(exc))
        return empty
