"""tests/support/paths.py — canonical suite path constants.

No test may resolve ``test-and-benchmark-suite/tests/fixtures`` or golden paths via ``__file__``
parents; use these constants instead (enforced by the path audit test).
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT: Path = Path(__file__).resolve().parents[3]
SUITE_ROOT: Path = REPO_ROOT / "test-and-benchmark-suite"
TESTS_ROOT: Path = SUITE_ROOT / "tests"
FIXTURES_ROOT: Path = TESTS_ROOT / "fixtures"
GOLDEN_ROOT: Path = FIXTURES_ROOT / "golden"
BENCHMARKS_ROOT: Path = SUITE_ROOT / "benchmarks"
BENCHMARK_TESTS_ROOT: Path = BENCHMARKS_ROOT / "tests"
SCRIPTS_ROOT: Path = REPO_ROOT / "scripts"
