"""tools/suite/layout.py — canonical on-disk test-and-benchmark suite layout."""

from __future__ import annotations

from pathlib import Path

SUITE_DIR_NAME: str = "test-and-benchmark-suite"
TESTS_DIR_NAME: str = "tests"
BENCHMARKS_DIR_NAME: str = "benchmarks"
BENCHMARK_TESTS_DIR_NAME: str = "tests"
UNIT_DIR_NAME: str = "unit"
INTEGRATION_DIR_NAME: str = "integration"
BENCHMARK_TYPE_NAME: str = "benchmark"

MANIFEST_REL_PATH: str = f"{SUITE_DIR_NAME}/{TESTS_DIR_NAME}/suite_manifest.json"
BUDGETS_REL_PATH: str = f"{SUITE_DIR_NAME}/{BENCHMARKS_DIR_NAME}/budgets.yaml"
UNIT_REL_PATH: str = f"{SUITE_DIR_NAME}/{TESTS_DIR_NAME}/{UNIT_DIR_NAME}"
INTEGRATION_REL_PATH: str = f"{SUITE_DIR_NAME}/{TESTS_DIR_NAME}/{INTEGRATION_DIR_NAME}"
BENCHMARK_TESTS_REL_PATH: str = (
    f"{SUITE_DIR_NAME}/{BENCHMARKS_DIR_NAME}/{BENCHMARK_TESTS_DIR_NAME}"
)

_TEST_TYPE_NAMES = frozenset({UNIT_DIR_NAME, INTEGRATION_DIR_NAME})
_LEGACY_TYPE_NAMES = frozenset(
    {UNIT_DIR_NAME, INTEGRATION_DIR_NAME, BENCHMARK_TYPE_NAME}
)


def suite_root(repo_root: Path) -> Path:
    return repo_root / SUITE_DIR_NAME


def tests_root(repo_root: Path) -> Path:
    return suite_root(repo_root) / TESTS_DIR_NAME


def benchmarks_root(repo_root: Path) -> Path:
    return suite_root(repo_root) / BENCHMARKS_DIR_NAME


def benchmark_tests_root(repo_root: Path) -> Path:
    return benchmarks_root(repo_root) / BENCHMARK_TESTS_DIR_NAME


def manifest_path(repo_root: Path) -> Path:
    return tests_root(repo_root) / "suite_manifest.json"


def budgets_path(repo_root: Path) -> Path:
    return benchmarks_root(repo_root) / "budgets.yaml"


def scan_roots(repo_root: Path) -> tuple[Path, Path]:
    return tests_root(repo_root), benchmark_tests_root(repo_root)


def _parts(path: str | Path) -> list[str]:
    return str(path).replace("\\", "/").split("/")


def current_type_for_relative_path(path: str | Path) -> str | None:
    """Return the suite type for a repo-relative path in the current layout."""
    parts = _parts(path)
    if (
        len(parts) >= 4
        and parts[0] == SUITE_DIR_NAME
        and parts[1] == TESTS_DIR_NAME
        and parts[2] in _TEST_TYPE_NAMES
    ):
        return parts[2]
    if (
        len(parts) >= 4
        and parts[0] == SUITE_DIR_NAME
        and parts[1] == BENCHMARKS_DIR_NAME
        and parts[2] == BENCHMARK_TESTS_DIR_NAME
    ):
        return BENCHMARK_TYPE_NAME
    return None


def type_for_relative_path(path: str | Path) -> str | None:
    """Return suite type, accepting the pre-wrapper layout for migration helpers."""
    current = current_type_for_relative_path(path)
    if current is not None:
        return current
    parts = _parts(path)
    if (
        len(parts) >= 3
        and parts[0] == TESTS_DIR_NAME
        and parts[1] in _LEGACY_TYPE_NAMES
    ):
        return parts[1]
    return None
