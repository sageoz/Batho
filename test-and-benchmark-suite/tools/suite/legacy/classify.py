"""tools/suite/classify.py — test-type classification rules (spec §4.2).

Exactly one type per test file: ``unit`` | ``integration`` | ``benchmark``.
Classification is deterministic, derived from static signals collected by
``tools.suite.inventory`` plus the file's current location.
"""

from __future__ import annotations

from ..inventory import FileFacts

INTEGRATION_FIXTURE_NAMES = frozenset({"built_artifact", "patched_artifact", "cli_repo", "built_repo"})

# Files that are benchmark harness/budget/corpus/gate contract tests.
BENCHMARK_CONTRACT_BASENAMES = frozenset(
    {
        "test_benchmark_gate_harness.py",
        "test_arch_tool_009_bench_cold_build.py",
        "test_arch_tool_010_bench_patch.py",
        "test_arch_tool_001_bench_stdlib_resolution.py",
    }
)

# Current-area prefixes whose tests are integration by construction
# (rebuild/golden determinism pipelines, packaging).
INTEGRATION_AREA_PREFIXES = (
    "tests/determinism/",
    "tests/golden/",
)

ORCHESTRATOR_RUNNER_SIGNALS = frozenset({"orchestrator_runner"})


def classify_file(facts: FileFacts) -> str:
    """Return the type for one test file: unit / integration / benchmark."""
    name = facts.path.rsplit("/", 1)[-1]
    if name in BENCHMARK_CONTRACT_BASENAMES:
        return "benchmark"
    if facts.path.startswith(INTEGRATION_AREA_PREFIXES):
        return "integration"
    if facts.signals & ORCHESTRATOR_RUNNER_SIGNALS:
        return "integration"
    if "subprocess" in facts.signals or "time_sleep" in facts.signals:
        return "integration"
    if facts.fixtures_used & INTEGRATION_FIXTURE_NAMES:
        return "integration"
    return "unit"
