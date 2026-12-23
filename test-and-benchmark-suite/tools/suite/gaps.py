"""tools/suite/gaps.py — deterministic gap rule catalog (spec 9.2).

Every rule is a pure function over the analysis context; gap IDs are
deterministic (sorted emission, no randomness). Rules marked deferred are
surfaced separately by the report instead of pretending they are clean.
"""

from __future__ import annotations

from .contracts import GapEntry, GapRuleMeta, Severity

RULE_META: dict[str, GapRuleMeta] = {
    "GAP-COV-001": {
        "severity": "critical",
        "effort": "L",
        "recommendation": "add unit tests for core symbols; see first uncovered files",
    },
    "GAP-COV-002": {
        "severity": "high",
        "effort": "M",
        "recommendation": "target top uncovered files/symbols",
    },
    "GAP-COV-003": {
        "severity": "medium",
        "effort": "M",
        "recommendation": "add focused tests for uncovered branches",
    },
    "GAP-TYPE-001": {
        "severity": "high",
        "effort": "M",
        "recommendation": "add unit tests",
    },
    "GAP-TYPE-002": {
        "severity": "medium",
        "effort": "M",
        "recommendation": "add integration test",
    },
    "GAP-TYPE-003": {
        "severity": "medium",
        "effort": "S",
        "recommendation": "add fast unit coverage",
    },
    "GAP-BENCH-001": {
        "severity": "medium",
        "effort": "M",
        "recommendation": "add benchmark from catalog/authoring guide",
    },
    "GAP-BENCH-002": {
        "severity": "high",
        "effort": "S",
        "recommendation": "add budget/timeout to test-and-benchmark-suite/benchmarks/budgets.yaml",
    },
    "GAP-BENCH-003": {
        "severity": "high",
        "effort": "M",
        "recommendation": "triage regression; compare history",
    },
    "GAP-BENCH-004": {
        "severity": "low",
        "effort": "S",
        "recommendation": "add contract test in test-and-benchmark-suite/benchmarks/tests/",
    },
    "GAP-TIME-001": {
        "severity": "medium",
        "effort": "M",
        "recommendation": "optimise/split/move to integration",
    },
    "GAP-TIME-002": {
        "severity": "high",
        "effort": "M",
        "recommendation": "fix hang; raise timeout only with justification",
    },
    "GAP-TIME-003": {
        "severity": "high",
        "effort": "L",
        "recommendation": "split jobs / optimise slowest",
    },
    "GAP-DUP-001": {
        "severity": "medium",
        "effort": "S",
        "recommendation": "keep one, merge assertions",
    },
    "GAP-DUP-002": {
        "severity": "low",
        "effort": "S",
        "recommendation": "audit/parametrise",
    },
    "GAP-DUP-003": {
        "severity": "low",
        "effort": "S",
        "recommendation": "extract to tests/support/",
    },
    "GAP-DEAD-001": {
        "severity": "medium",
        "effort": "S",
        "recommendation": "confirm zero callers, then delete the dead symbol",
    },
    "GAP-DEAD-002": {
        "severity": "medium",
        "effort": "M",
        "recommendation": "remove or migrate off the deprecated symbol",
    },
    "GAP-DEAD-003": {
        "severity": "low",
        "effort": "M",
        "recommendation": "review test-only symbol — inline into tests or delete",
    },
    "GAP-DEAD-004": {
        "severity": "low",
        "effort": "S",
        "recommendation": "resolve or retire the permanent xfail/skip pin",
    },
    "GAP-STRUCT-001": {
        "severity": "low",
        "effort": "M",
        "recommendation": "split by behaviour",
    },
    "GAP-NAMING-001": {
        "severity": "low",
        "effort": "S",
        "recommendation": "rename per convention",
    },
    "GAP-MARK-001": {
        "severity": "low",
        "effort": "S",
        "recommendation": "fix plugin/marker",
    },
    "GAP-PROV-001": {
        "severity": "high",
        "effort": "S",
        "recommendation": "fix provenance manifest",
    },
    "GAP-QUAR-001": {
        "severity": "medium",
        "effort": "S",
        "recommendation": "fix or re-quarantine with new expiry",
    },
    "GAP-FLAKE-001": {
        "severity": "medium",
        "effort": "S",
        "recommendation": "replace sleep with event/poll",
    },
    "GAP-FIND-001": {
        "severity": "medium",
        "effort": "M",
        "recommendation": "add regression test or list in retired_findings with reason",
    },
    "GAP-SCRIPT-001": {
        "severity": "low",
        "effort": "S",
        "recommendation": "add coverage",
    },
}

DEFERRED_RULES: frozenset[str] = frozenset(
    rule for rule, meta in RULE_META.items() if meta.get("deferred")
)


def gap(
    rule: str,
    module: str,
    message: str,
    *,
    file: str = "",
    node: str = "",
    severity: str | None = None,
) -> GapEntry:
    meta = RULE_META[rule]
    resolved_severity: Severity = meta["severity"]
    return {
        "rule": rule,
        "module": module,
        "severity": severity or resolved_severity,
        "message": message,
        "file": file,
        "node": node,
        "effort": meta["effort"],
        "recommendation": meta["recommendation"],
    }
