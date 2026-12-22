"""ARCH-TOOL-009 regression: cold-build benchmark fidelity."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from tests.support.paths import BENCHMARKS_ROOT

_BENCH = BENCHMARKS_ROOT / "workloads/cold_build.py"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_cold_build_fidelity", _BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_copy_excludes_repo_debris(tmp_path: Path) -> None:
    module = _load_bench()
    src = tmp_path / "src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    debris = [
        "test-repos/sessions/example.json",
        "docs-site/docs/page.md",
        "scripts/debris.py",
        "scripts/analysis/report.txt",
        ".devin/session.json",
        "docs-local/evidence.md",
        "reports/suite/pytest-results.json",
        ".batho/artifact/agent_views.v1.ipc",
        "node_modules/pkg/index.js",
        ".git/config",
        "build/out.txt",
        "dist/out.txt",
        "__pycache__/x.pyc",
    ]
    for rel in debris:
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("debris", encoding="utf-8")

    dest = tmp_path / "dest"
    module._copy_repo(src, dest)

    assert (dest / "pkg" / "app.py").is_file()
    for rel in debris:
        assert not (dest / rel).exists(), f"copy leaked excluded path: {rel}"

    baseline_excludes = {
        ".batho",
        ".git",
        ".venv",
        "node_modules",
        ".docusaurus",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "__pycache__",
        "dist",
        "build",
    }
    assert baseline_excludes <= set(module._COPY_EXCLUDES)


def test_parse_phases_ignores_keepalive_and_reads_minutes() -> None:
    module = _load_bench()
    output = (
        "some header\n"
        "  deps      done (0.5s)\n"
        "  extract   ... 5/5 files (60.0s)\n"
        "  extract   [100%] 5 files (65.6s)\n"
        "  graph     done (1m 2.3s)\n"
        "  bsg       done (10 files, 2.6s)\n"
        "  persist   4/5 files (13.0s)\n"
        "cold build: 80.5s — budget 60.0s -> FAIL\n"
    )
    parse_phases = getattr(module, "_parse_phases")
    assert parse_phases(output) == [
        ("deps", 0.5),
        ("extract", 65.6),
        ("graph", 62.3),
        ("bsg", 2.6),
        ("persist", 13.0),
    ]


def test_runner_extracts_cold_build_seconds() -> None:
    from benchmarks.cli import _extract_metrics

    stdout = "  extract done (35.0s)\ncold build: 52.0s — budget 60.0s -> PASS\n"
    assert _extract_metrics("cold_build", stdout, None) == {"engine_seconds": 52.0}
    assert _extract_metrics("cold_build", "built in 48.2s\n", None) == {
        "engine_seconds": 48.2
    }
