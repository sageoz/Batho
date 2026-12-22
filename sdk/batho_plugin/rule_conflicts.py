"""batho_plugin/rule_conflicts.py — static overlapping-rule diagnostics.

Pairwise scope/action overlap analysis used by plugin validation and rule
loading to surface conflicting rule definitions deterministically.
"""

from __future__ import annotations

from typing import Any

from batho_plugin.rule_models import RuleDefinition


def _rule_match_overlap(a: RuleDefinition, b: RuleDefinition) -> list[str]:
    """Return a list of overlap reasons between two rules, or [] when disjoint.

    Overlap is a heuristic: two rules can both fire on the same entity only when
    their entity_types intersect AND any of (name_patterns, file_patterns,
    usn_tags_any) overlap. Rules that set the same metadata key with different
    values on the same scope are considered conflicting.
    """

    # Disjoint scopes: different entity types (excluding wildcard)
    a_types = set(a.match.entity_types)
    b_types = set(b.match.entity_types)
    if (
        a_types
        and b_types
        and not a_types.intersection(b_types)
        and "*" not in a_types
        and "*" not in b_types
    ):
        return []

    # If neither rule has any scope restriction at all, they trivially overlap on everything.
    a_restrictive = bool(
        a.match.entity_types
        or a.match.name_patterns
        or a.match.file_patterns
        or a.match.usn_tags_any
    )
    b_restrictive = bool(
        b.match.entity_types
        or b.match.name_patterns
        or b.match.file_patterns
        or b.match.usn_tags_any
    )
    if a_restrictive and b_restrictive:
        # Require at least one overlap axis (name/file/tags). Entity types alone
        # are too coarse to count as an overlap reason.
        axes = 0
        if a.match.name_patterns and b.match.name_patterns:
            shared = set(a.match.name_patterns).intersection(b.match.name_patterns)
            if shared:
                axes += 1
        if a.match.file_patterns and b.match.file_patterns:
            shared = set(a.match.file_patterns).intersection(b.match.file_patterns)
            if shared:
                axes += 1
        if a.match.usn_tags_any and b.match.usn_tags_any:
            shared = set(a.match.usn_tags_any).intersection(b.match.usn_tags_any)
            if shared:
                axes += 1
        if axes == 0:
            return []

    reasons: list[str] = []

    # Metadata key conflict: same key, different constant values assigned.
    shared_keys = set(a.actions.metadata.keys()).intersection(b.actions.metadata.keys())
    for key in sorted(shared_keys):
        if a.actions.metadata[key] != b.actions.metadata[key]:
            reasons.append(
                f"metadata key '{key}' assigned different values "
                f"({a.actions.metadata[key]!r} vs {b.actions.metadata[key]!r})"
            )

    # Category / scope_tier / language collisions are particularly noisy.
    if (
        a.actions.assign_category.get("category")
        and b.actions.assign_category.get("category")
        and a.actions.assign_category["category"]
        != b.actions.assign_category["category"]
    ):
        reasons.append(
            f"assign_category conflict "
            f"({a.actions.assign_category['category']!r} vs "
            f"{b.actions.assign_category['category']!r})"
        )

    return reasons


def _detect_rule_conflicts(
    rules: list[RuleDefinition],
) -> list[dict[str, Any]]:
    """Pairwise scan rules for overlapping scopes + conflicting actions."""

    warnings: list[dict[str, Any]] = []
    rule_list = list(rules)
    for i in range(len(rule_list)):
        for j in range(i + 1, len(rule_list)):
            reasons = _rule_match_overlap(rule_list[i], rule_list[j])
            for reason in reasons:
                warnings.append(
                    {
                        "rule_a": rule_list[i].rule_id,
                        "rule_b": rule_list[j].rule_id,
                        "rule_a_name": rule_list[i].name,
                        "rule_b_name": rule_list[j].name,
                        "plugin_a": rule_list[i].plugin,
                        "plugin_b": rule_list[j].plugin,
                        "priority_a": rule_list[i].priority,
                        "priority_b": rule_list[j].priority,
                        "overlap": reason,
                    }
                )
    return warnings
