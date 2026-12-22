"""benchmarks/gate_harness.py — Wave 0 benchmark gate runner for CI.

Runs the three benchmark gates through the existing standalone scripts without
modifying them:

  1. ``cold``   — ``workloads/cold_build.py`` with a wall-clock budget.
  2. ``patch``  — ``workloads/patch_fixed_cost.py`` with a fixed-cost budget on the worst row.
  3. ``stdlib`` — ``workloads/stdlib_resolution.py <artifact>`` artifact-mode exit
     code (builds a tiny throwaway repo when ``--artifact-dir`` is omitted).

Underlying non-zero exit codes are propagated; the harness exits 0 only when
every selected gate passes. Parsing and exit-code logic is unit-tested in
``test-and-benchmark-suite/benchmarks/tests/test_benchmark_gate_contract.py``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

_DEFAULT_ROOT = Path(__file__).resolve().parents[2]
_COLD_SUMMARY_RE = re.compile(
    r"cold build:\s*([0-9]+(?:\.[0-9]+)?)s\s*[—-]\s*budget\s*"
    r"([0-9]+(?:\.[0-9]+)?)s\s*->\s*(PASS|FAIL)"
)
_FIXED_COST_KEY = "fixed_cost_ms"
_VALID_GATES: frozenset[str] = frozenset({"cold", "patch", "stdlib"})


@dataclass(frozen=True, slots=True)
class GateResult:
    name: str
    passed: bool
    exit_code: int
    detail: str


@dataclass(frozen=True, slots=True)
class HarnessConfig:
    root: Path
    gates: tuple[str, ...] = ("cold", "patch", "stdlib")
    cold_budget_s: float = 60.0
    patch_fixed_budget_ms: float = 3000.0
    patch_files: int = 500
    patch_files2: int = 1000
    change_sets: str = "1,10"
    patch_repeats: int = 2
    artifact_dir: Path | None = None


Runner = Callable[..., Any]


def _tail(text: str, limit: int = 4000) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def _run(
    runner: Runner,
    cmd: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
) -> Any:
    return runner(
        list(cmd),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def parse_cold_build_seconds(output: str) -> float:
    match = _COLD_SUMMARY_RE.search(output)
    if match is None:
        raise ValueError(
            "cold-build output missing 'cold build: <s>s — budget <s>s -> PASS|FAIL': "
            + _tail(output, 600)
        )
    return float(match.group(1))


def parse_fixed_cost_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or not payload:
        raise ValueError("patch benchmark JSON must be a non-empty list of rows")
    rows: list[dict[str, Any]] = []
    for index, row in enumerate(payload):
        if not isinstance(row, dict):
            raise ValueError(f"patch row {index} is not an object")
        if _FIXED_COST_KEY not in row:
            raise ValueError(f"patch row {index} missing {_FIXED_COST_KEY!r}")
        value = row[_FIXED_COST_KEY]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(
                f"patch row {index} {_FIXED_COST_KEY!r} is not numeric: {value!r}"
            )
        rows.append(row)
    return rows


def max_patch_fixed_cost_ms(rows: list[dict[str, Any]]) -> float:
    return max(float(row[_FIXED_COST_KEY]) for row in rows)


def run_cold_gate(
    config: HarnessConfig,
    *,
    runner: Runner = subprocess.run,
    benchmarks_dir: Path | None = None,
) -> GateResult:
    benchmarks_dir = benchmarks_dir or Path(__file__).resolve().parent
    script = benchmarks_dir / "workloads" / "cold_build.py"
    cmd = [
        sys.executable,
        str(script),
        "--root",
        str(config.root),
        "--budget",
        str(config.cold_budget_s),
    ]
    try:
        proc = _run(runner, cmd, cwd=config.root, timeout=1200.0)
    except Exception as exc:  # noqa: BLE001 — surface runner errors as gate failure
        return GateResult("cold", False, 1, f"runner error: {exc}")
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        detail = f"bench_cold_build exited {proc.returncode}: {_tail(output)}"
        try:
            seconds = parse_cold_build_seconds(output)
            detail = f"bench_cold_build exited {proc.returncode} at {seconds:.2f}s"
        except ValueError:
            pass
        return GateResult("cold", False, int(proc.returncode) or 1, detail)
    try:
        seconds = parse_cold_build_seconds(output)
    except ValueError as exc:
        return GateResult("cold", False, 1, str(exc))
    if seconds > config.cold_budget_s:
        return GateResult(
            "cold",
            False,
            1,
            f"cold build {seconds:.2f}s exceeds budget {config.cold_budget_s:.2f}s",
        )
    return GateResult(
        "cold",
        True,
        0,
        f"cold build {seconds:.2f}s within budget {config.cold_budget_s:.2f}s",
    )


def run_patch_gate(
    config: HarnessConfig,
    *,
    runner: Runner = subprocess.run,
    benchmarks_dir: Path | None = None,
) -> GateResult:
    benchmarks_dir = benchmarks_dir or Path(__file__).resolve().parent
    script = benchmarks_dir / "workloads" / "patch_fixed_cost.py"
    with tempfile.TemporaryDirectory(prefix="batho-gate-patch-") as td:
        out_path = Path(td) / "patch.json"
        cmd = [
            sys.executable,
            str(script),
            "--files",
            str(config.patch_files),
            "--files2",
            str(config.patch_files2),
            "--change-sets",
            config.change_sets,
            "--repeats",
            str(config.patch_repeats),
            "--out",
            str(out_path),
        ]
        try:
            proc = _run(runner, cmd, cwd=config.root, timeout=1800.0)
        except Exception as exc:  # noqa: BLE001
            return GateResult("patch", False, 1, f"runner error: {exc}")
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            return GateResult(
                "patch",
                False,
                int(proc.returncode) or 1,
                f"bench_patch exited {proc.returncode}: {_tail(output)}",
            )
        if not out_path.is_file():
            return GateResult(
                "patch",
                False,
                1,
                f"bench_patch did not write --out JSON: {_tail(output)}",
            )
        try:
            payload = json.loads(out_path.read_text(encoding="utf-8"))
            rows = parse_fixed_cost_rows(payload)
        except (OSError, ValueError) as exc:
            return GateResult("patch", False, 1, f"invalid patch results: {exc}")
        worst = max_patch_fixed_cost_ms(rows)
        if worst > config.patch_fixed_budget_ms:
            return GateResult(
                "patch",
                False,
                1,
                f"worst fixed_cost_ms {worst:.1f} exceeds budget "
                f"{config.patch_fixed_budget_ms:.1f}ms",
            )
        return GateResult(
            "patch",
            True,
            0,
            f"worst fixed_cost_ms {worst:.1f} within budget "
            f"{config.patch_fixed_budget_ms:.1f}ms across {len(rows)} rows",
        )


def run_stdlib_gate(
    config: HarnessConfig,
    *,
    runner: Runner = subprocess.run,
    benchmarks_dir: Path | None = None,
) -> GateResult:
    benchmarks_dir = benchmarks_dir or Path(__file__).resolve().parent
    script = benchmarks_dir / "workloads" / "stdlib_resolution.py"
    with tempfile.TemporaryDirectory(prefix="batho-gate-stdlib-") as td:
        if config.artifact_dir is not None:
            artifact_dir = Path(config.artifact_dir)
            if not artifact_dir.is_dir():
                return GateResult(
                    "stdlib",
                    False,
                    1,
                    f"artifact dir does not exist: {artifact_dir}",
                )
        else:
            repo = Path(td) / "repo"
            repo.mkdir(parents=True)
            (repo / "app.py").write_text(
                "import json\nimport os\n\n\n"
                "def payload(path):\n"
                "    return json.dumps({'name': os.path.basename(path)})\n",
                encoding="utf-8",
            )
            cli = config.root / "batho_cli.py"
            build_cmd = [
                sys.executable,
                str(cli),
                "build",
                "--root",
                str(repo),
                "--full",
                "--no-progress",
            ]
            try:
                build_proc = _run(runner, build_cmd, cwd=config.root, timeout=600.0)
            except Exception as exc:  # noqa: BLE001
                return GateResult("stdlib", False, 1, f"runner error: {exc}")
            build_output = (build_proc.stdout or "") + (build_proc.stderr or "")
            if build_proc.returncode != 0:
                return GateResult(
                    "stdlib",
                    False,
                    int(build_proc.returncode) or 1,
                    f"stdlib fixture build exited {build_proc.returncode}: "
                    f"{_tail(build_output)}",
                )
            artifact_dir = repo / ".batho" / "artifact"
            if not artifact_dir.is_dir():
                return GateResult(
                    "stdlib",
                    False,
                    1,
                    f"stdlib fixture build produced no artifact: {artifact_dir}",
                )

        cmd = [sys.executable, str(script), str(artifact_dir)]
        try:
            proc = _run(runner, cmd, cwd=config.root, timeout=300.0)
        except Exception as exc:  # noqa: BLE001
            return GateResult("stdlib", False, 1, f"runner error: {exc}")
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            return GateResult(
                "stdlib",
                False,
                int(proc.returncode) or 1,
                "bench_stdlib_resolution artifact mode exited "
                f"{proc.returncode}: {_tail(output)}",
            )
        if "I1 (resolution rate)" not in output:
            return GateResult(
                "stdlib",
                False,
                1,
                "bench_stdlib_resolution exited 0 without I1 resolution output: "
                + _tail(output, 600),
            )
        return GateResult(
            "stdlib",
            True,
            0,
            "bench_stdlib_resolution artifact mode exited 0 with I1 resolution output",
        )


_GATE_RUNNERS = {
    "cold": run_cold_gate,
    "patch": run_patch_gate,
    "stdlib": run_stdlib_gate,
}


def run_harness(
    config: HarnessConfig,
    *,
    runner: Runner = subprocess.run,
    benchmarks_dir: Path | None = None,
) -> tuple[int, list[GateResult]]:
    results: list[GateResult] = []
    for gate in config.gates:
        if gate not in _GATE_RUNNERS:
            results.append(
                GateResult(
                    gate,
                    False,
                    1,
                    f"unknown gate {gate!r}; expected {sorted(_VALID_GATES)}",
                )
            )
            continue
        results.append(
            _GATE_RUNNERS[gate](config, runner=runner, benchmarks_dir=benchmarks_dir)
        )
    for result in results:
        status = "PASS" if result.passed else "FAIL"
        print(
            f"[gate_harness] {result.name}: {status} "
            f"(exit={result.exit_code}) — {result.detail}"
        )
    exit_code = 0
    for result in results:
        if not result.passed:
            exit_code = result.exit_code if result.exit_code > 0 else 1
            break
    return exit_code, results


def parse_args(argv: Sequence[str] | None = None) -> HarnessConfig:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=_DEFAULT_ROOT)
    parser.add_argument(
        "--gates",
        default="cold,patch,stdlib",
        help="comma-separated gate list: cold,patch,stdlib",
    )
    parser.add_argument("--cold-budget", type=float, default=60.0)
    parser.add_argument("--patch-fixed-budget-ms", type=float, default=3000.0)
    parser.add_argument("--patch-files", type=int, default=500)
    parser.add_argument("--patch-files2", type=int, default=1000)
    parser.add_argument("--change-sets", default="1,10")
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--artifact-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    gates = tuple(g.strip() for g in args.gates.split(",") if g.strip())
    if not gates:
        parser.error("--gates must select at least one gate")
    unknown = [gate for gate in gates if gate not in _VALID_GATES]
    if unknown:
        parser.error(f"unknown gate(s): {', '.join(unknown)}")
    return HarnessConfig(
        root=args.root.resolve(),
        gates=gates,
        cold_budget_s=args.cold_budget,
        patch_fixed_budget_ms=args.patch_fixed_budget_ms,
        patch_files=args.patch_files,
        patch_files2=args.patch_files2,
        change_sets=args.change_sets,
        patch_repeats=args.repeats,
        artifact_dir=args.artifact_dir.resolve() if args.artifact_dir else None,
    )


def main(argv: Sequence[str] | None = None) -> int:
    config = parse_args(argv)
    exit_code, _results = run_harness(config)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
