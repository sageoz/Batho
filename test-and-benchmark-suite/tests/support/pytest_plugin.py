"""tests/support/pytest_plugin.py — suite enforcement plugin.

- applies exactly one type marker (``unit``/``integration``/``benchmark``)
  from the item's path (spec section 4.2)
- applies per-type default hard timeouts (unit 5 s, integration 120 s,
  benchmark contract 30 s) unless the test carries its own timeout marker
- writes ``reports/suite/pytest-results.json`` (nodeid, outcome,
  duration_ms, markers, file) for the analyzer when ``--suite-results`` is
  given or ``BATHO_SUITE_RESULTS`` is set
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

TYPE_DIRS = {
    "unit": ("unit", 5),
    "integration": ("integration", 120),
    "benchmark": ("benchmark", 30),
}

TYPE_MARKERS = frozenset({"unit", "integration", "benchmark"})


def _type_for_path(path: Path) -> str | None:
    parts = path.parts
    for index, part in enumerate(parts):
        if part == "benchmarks" and index + 1 < len(parts) and parts[index + 1] == "tests":
            return "benchmark"
        if part == "tests" and index + 1 < len(parts) and parts[index + 1] in TYPE_DIRS:
            return parts[index + 1]
    return None


NODE_MARKERS: dict[str, list[str]] = {}


def pytest_collection_modifyitems(session: pytest.Session, config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        test_type = _type_for_path(Path(str(item.fspath)))
        if test_type is None:
            marker_names = sorted({m.name for m in item.iter_markers()})
            NODE_MARKERS[item.nodeid] = marker_names
            item.user_properties.append(("suite_markers", marker_names))
            continue
        marker_name, default_timeout = TYPE_DIRS[test_type]
        existing = {m.name for m in item.iter_markers()}
        conflicting = (existing & TYPE_MARKERS) - {marker_name}
        if conflicting:
            raise pytest.UsageError(
                f"{item.nodeid}: conflicting type markers {sorted(conflicting)} for path type {marker_name}"
            )
        if marker_name not in existing:
            item.add_marker(getattr(pytest.mark, marker_name))
        if "timeout" not in existing:
            item.add_marker(pytest.mark.timeout(default_timeout))
        marker_names = sorted({m.name for m in item.iter_markers()})
        NODE_MARKERS[item.nodeid] = marker_names
        item.user_properties.append(("suite_markers", marker_names))


class SuiteResultsWriter:
    """Collect per-test outcome/duration for the suite analyzer."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self._started: dict[str, float] = {}

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self._started[nodeid] = time.monotonic()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when != "call":
            if report.when == "setup" and report.skipped:
                self._record(report, 0.0)
            return
        duration_ms = round(report.duration * 1000, 1)
        self._record(report, duration_ms)

    def _record(self, report: pytest.TestReport, duration_ms: float) -> None:
        markers = NODE_MARKERS.get(report.nodeid)
        if markers is None:
            markers = []
            for key, value in getattr(report, "user_properties", []):
                if key == "suite_markers" and isinstance(value, list):
                    markers = sorted(str(m) for m in value)
        outcome = report.outcome
        if report.skipped:
            outcome = "skipped" if not hasattr(report, "wasxfail") else "xfail"
        elif report.passed and hasattr(report, "wasxfail"):
            outcome = "xpass"
        error = ""
        if report.failed and report.longreprtext:
            error = report.longreprtext.strip().splitlines()[-1][:300]
        self.records[report.nodeid] = {
            "nodeid": report.nodeid,
            "file": report.nodeid.split("::")[0],
            "outcome": outcome,
            "duration_ms": duration_ms,
            "markers": markers,
            "error": error,
        }

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [self.records[k] for k in sorted(self.records)]
        payload = {
            "schema": "batho.suite.pytest_results.v1",
            "tests": records,
            "summary": {
                "total": len(records),
                "passed": sum(1 for r in records if r["outcome"] == "passed"),
                "failed": sum(1 for r in records if r["outcome"] == "failed"),
                "skipped": sum(1 for r in records if r["outcome"] in ("skipped", "xfail")),
                "duration_ms": round(sum(r["duration_ms"] for r in records), 1),
            },
        }
        path.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def pytest_configure(config: pytest.Config) -> None:
    target = os.environ.get("BATHO_SUITE_RESULTS")
    if not target:
        return
    writer = SuiteResultsWriter()
    config.pluginmanager.register(writer, "suite-results-writer")
    config._suite_results_writer = writer  # type: ignore[attr-defined]
    config._suite_results_path = Path(target)  # type: ignore[attr-defined]


def pytest_sessionfinish(session: pytest.Session) -> None:
    writer = getattr(session.config, "_suite_results_writer", None)
    path = getattr(session.config, "_suite_results_path", None)
    if writer is not None and path is not None:
        writer.write(path)
