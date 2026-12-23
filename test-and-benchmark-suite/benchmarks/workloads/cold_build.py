"""Cold-build regression benchmark — pins the module-suffix index budget.

Copies the repository (excluding `.batho/`, `.git/`, `.venv/`, `node_modules/`,
build outputs and caches) into a temp dir, runs a **cold** `batho build`
there, and checks the engine build time against a budget (default 60 s).

History: the receiver-typing layer's mid-resolution external synthesis
invalidated ``ScopeManager``'s module-suffix index cache once per stub, so
``_resolve_package_alias`` rebuilt the index ~1,386x per build on this repo
(~52 s of redundant full global-table rescans; build time 99.9 s vs the
48 s v2.0.0 baseline). The fix scopes invalidation to first-party MODULE
defines — externals and non-module symbols cannot change the index by
construction. This benchmark pins the recovered budget so a regression
re-fails loudly instead of silently re-adding a minute to every build.

Usage:
    python test-and-benchmark-suite/benchmarks/workloads/cold_build.py [--root .] [--budget 60.0] [--keep]

Exit code 0 = within budget, 1 = over budget, 2 = build failed.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Excluded from the copy: generated state, VCS, environments, build outputs,
# and local benchmark/debug debris that must not inflate the measured corpus.
_COPY_EXCLUDES = (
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
    "test-repos",
    "docs-site",
    "scripts",
    ".devin",
    "docs-local",
    "reports",
)

_BUILT_RE = re.compile(r"built in ([0-9.]+)s")
# Completion lines only (running keepalive lines contain "..."), capturing the
# full duration token and its seconds component. The negative lookahead keeps
# keepalive snapshots from being reported as duplicate phase rows.
_PHASE_RE = re.compile(
    r"^\s+(\w+)\s+(?!\.\.\.)\S.*?\((?:[^()\n]*,\s*)?((?:[0-9.]+m\s*)?([0-9.]+)s)\)\s*$",
    re.MULTILINE,
)
_DURATION_RE = re.compile(r"^(?:([0-9.]+)m\s*)?([0-9.]+)s$")


def _duration_seconds(token: str) -> float:
    match = _DURATION_RE.fullmatch(token.strip())
    if match is None:
        raise ValueError(f"unrecognised phase duration: {token!r}")
    minutes = float(match.group(1) or 0.0)
    seconds = float(match.group(2))
    return minutes * 60.0 + seconds


def _parse_phases(output: str) -> list[tuple[str, float]]:
    return [
        (name, _duration_seconds(full))
        for name, full, _seconds in _PHASE_RE.findall(output)
    ]


def _copy_repo(root: Path, dest: Path) -> None:
    def _ignore(directory: str, names: list[str]) -> set[str]:
        skipped: set[str] = set()
        for name in names:
            if name in _COPY_EXCLUDES or name.endswith(".pyc"):
                skipped.add(name)
        return skipped

    shutil.copytree(root, dest, ignore=_ignore, symlinks=True)


def _run_cold_build(copy_root: Path) -> tuple[float, str]:
    """Run a cold build in the copy; return (engine_seconds, full output)."""
    proc = subprocess.run(
        [sys.executable, str(copy_root / "batho_cli.py"), "build"],
        cwd=copy_root,
        capture_output=True,
        text=True,
        timeout=900,
    )
    output = proc.stdout + proc.stderr
    if proc.returncode != 0:
        print(output[-4000:])
        raise SystemExit(2)
    match = _BUILT_RE.search(output)
    if not match:
        print(output[-4000:])
        raise SystemExit(2)
    return float(match.group(1)), output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parents[3]),
        help="repository root to benchmark (default: this repo)",
    )
    parser.add_argument(
        "--budget",
        type=float,
        default=60.0,
        help="maximum acceptable cold-build seconds (default: 60)",
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep the temp copy for inspection"
    )
    args = parser.parse_args()

    root = Path(args.root).resolve()
    tmp = Path(tempfile.mkdtemp(prefix="batho-bench-"))
    copy_root = tmp / "repo"
    try:
        t0 = time.perf_counter()
        _copy_repo(root, copy_root)
        copy_s = time.perf_counter() - t0
        engine_s, output = _run_cold_build(copy_root)

        phases = _parse_phases(output)
        print(f"copy: {copy_s:.1f}s  ({root} -> {copy_root})")
        for name, seconds in phases:
            print(f"  {name:<10} {seconds:.1f}s")
        verdict = "PASS" if engine_s <= args.budget else "FAIL"
        print(f"cold build: {engine_s:.1f}s — budget {args.budget:.1f}s -> {verdict}")
        return 0 if engine_s <= args.budget else 1
    finally:
        if args.keep:
            print(f"copy kept at {copy_root}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
