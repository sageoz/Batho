"""benchmarks/cli.py — unified benchmark runner (``python -m test-and-benchmark-suite.benchmarks``).

Commands: ``list`` | ``run`` | ``gate`` | ``report``. Workloads run as
subprocesses with hard timeouts from ``budgets.yaml``; results are emitted
as a ``batho.benchmark.result.v1`` bundle (spec section 7.2/7.5).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path

import yaml

from .lib.budget import evaluate
from .lib.machine import (
    DEFAULT_CLAMP_MAX,
    DEFAULT_CLAMP_MIN,
    machine_factor,
    probe_cpu_ms,
    probe_io_ms,
    scaled_budget_value,
    scaling_mode,
)
from .lib.results import (
    SCHEMA,
    append_history,
    environment_fingerprint,
    validate_bundle,
)
from .lib.runner import python_cmd, run_once

BENCHMARKS_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCHMARKS_DIR.parent.parent
WORKLOADS = BENCHMARKS_DIR / "workloads"
BUDGETS_PATH = BENCHMARKS_DIR / "budgets.yaml"
HISTORY_PATH = REPO_ROOT / "reports" / "suite" / "benchmarks-history.jsonl"

_BUILT_RE = re.compile(r"built in ([0-9.]+)s")
_COLD_BUILD_RE = re.compile(r"cold build:\s*([0-9.]+)s")
_I1_RE = re.compile(
    r"I1 \(resolution rate\):\s*[0-9]+/[0-9]+\s*=\s*([0-9]+(?:\.[0-9]+)?)%"
)


def load_budgets(path: Path = BUDGETS_PATH) -> dict:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _command_for(
    bench_id: str, spec: dict, budget_override: float | None = None
) -> tuple[list[str], Path | None]:
    """Build the subprocess command for one workload; returns (cmd, json_out_path)."""
    if bench_id == "cold_build":
        budget = budget_override if budget_override is not None else spec["budget"]["value"]
        return (
            python_cmd(
                WORKLOADS / "cold_build.py",
                ["--root", str(REPO_ROOT), "--budget", str(budget)],
            ),
            None,
        )
    if bench_id == "patch_fixed_cost":
        out = Path(tempfile.mkdtemp(prefix="batho-bench-patch-")) / "patch-results.json"
        return (
            python_cmd(
                WORKLOADS / "patch_fixed_cost.py",
                [
                    "--files",
                    "500",
                    "--files2",
                    "1000",
                    "--change-sets",
                    "1,10",
                    "--repeats",
                    str(spec.get("repeats", 2)),
                    "--out",
                    str(out),
                ],
            ),
            out,
        )
    if bench_id == "stdlib_resolution":
        return python_cmd(WORKLOADS / "stdlib_resolution.py", []), None
    if bench_id in ("cli_startup", "mcp_query_latency", "community_detection"):
        return (
            python_cmd(
                WORKLOADS / f"{bench_id}.py", ["--repeats", str(spec.get("repeats", 5))]
            ),
            None,
        )
    return (
        python_cmd(
            WORKLOADS / f"{bench_id}.py", ["--repeats", str(spec.get("repeats", 3))]
        ),
        None,
    )


def _extract_metrics(
    bench_id: str, stdout: str, json_out: Path | None
) -> dict[str, float]:
    metrics: dict[str, float] = {}
    if bench_id == "cold_build":
        match = _COLD_BUILD_RE.search(stdout) or _BUILT_RE.search(stdout)
        if match:
            metrics["engine_seconds"] = float(match.group(1))
    elif bench_id == "patch_fixed_cost":
        if json_out and json_out.exists():
            payload = json.loads(json_out.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, dict):
                rows = payload.get("rows", [])
            else:
                rows = []
            values = [
                row["fixed_cost_ms"]
                for row in rows
                if isinstance(row, dict) and "fixed_cost_ms" in row
            ]
            if values:
                metrics["fixed_cost_ms"] = max(values)
    elif bench_id == "stdlib_resolution":
        match = _I1_RE.search(stdout)
        if match:
            metrics["i1_resolution_rate"] = float(match.group(1))
    else:
        try:
            payload = json.loads(stdout.strip().splitlines()[-1])
            for key, value in payload.items():
                if isinstance(value, (int, float)):
                    metrics[key] = float(value)
        except (ValueError, IndexError, KeyError):
            pass
    return metrics


def run_benchmark(
    bench_id: str, spec: dict, *, root: Path, machine_speed_factor: float = 1.0
) -> dict:
    """Run one workload subprocess and evaluate its machine-scaled budget."""
    if spec.get("implemented") is False or not (WORKLOADS / f"{bench_id}.py").exists():
        return {
            "id": bench_id,
            "module": spec.get("module", ""),
            "metric": spec.get("metric", ""),
            "unit": spec.get("unit", ""),
            "value": 0.0,
            "budget": spec.get("budget", {}),
            "budget_effective": float(spec.get("budget", {}).get("value", 0.0)),
            "scaling_mode": "none",
            "status": "skip",
            "timeout_s": spec.get("timeout_s", 0),
            "duration_ms": 0.0,
            "repeats": 0,
            "detail": "workload not implemented",
            "volatile": True,
        }
    effective_limit = scaled_budget_value(spec, machine_speed_factor)
    command, json_out = _command_for(bench_id, spec, budget_override=effective_limit)
    timeout_s = float(spec.get("timeout_s", 300))
    started = time.monotonic()
    outcome = run_once(command, cwd=root, timeout_s=timeout_s)
    duration_ms = round((time.monotonic() - started) * 1000, 1)
    metrics = _extract_metrics(bench_id, outcome.stdout, json_out)
    metric_name = spec.get("metric", "")
    value = metrics.get(metric_name, 0.0)
    budget = spec.get("budget", {})
    op = budget.get("op", "<=")

    if outcome.timed_out:
        status = "timeout"
    elif outcome.exit_code != 0 and not metrics:
        status = "error"
    elif not metrics:
        status = "error"
    else:
        status = "pass" if evaluate(op, value, effective_limit) else "fail"
    detail = (
        outcome.stdout.strip().splitlines()[-1][:200]
        if outcome.stdout.strip()
        else outcome.stderr.strip()[-200:]
    )
    return {
        "id": bench_id,
        "module": spec.get("module", ""),
        "metric": metric_name,
        "unit": spec.get("unit", ""),
        "value": value,
        "metrics": metrics,
        "budget": budget,
        "budget_effective": round(effective_limit, 3),
        "scaling_mode": scaling_mode(spec),
        "status": status,
        "timeout_s": timeout_s,
        "duration_ms": duration_ms,
        "repeats": spec.get("repeats", 1),
        "exit_code": outcome.exit_code,
        "detail": detail,
        "volatile": True,
    }


def select_benchmarks(budgets: dict, profile: str, ids: str | None) -> list[str]:
    catalog = budgets.get("benchmarks", {})
    if ids:
        return [i.strip() for i in ids.split(",") if i.strip() in catalog]
    return list(budgets.get("profiles", {}).get(profile, catalog.keys()))


def _scaling_config(budgets: dict) -> dict:
    """Resolve machine-scaling configuration from budgets.yaml."""
    config = budgets.get("machine_scaling", {}) or {}
    reference = float(config.get("reference_cpu_ms", 0.0) or 0.0)
    active = bool(config.get("enabled", False)) and reference > 0
    return {
        "active": active,
        "reference_cpu_ms": reference,
        "clamp_min": float(config.get("clamp_min", DEFAULT_CLAMP_MIN)),
        "clamp_max": float(config.get("clamp_max", DEFAULT_CLAMP_MAX)),
    }


def _probe_factor(config: dict) -> dict:
    """Probe machine speed immediately before a workload measurement.

    Probing per workload rather than once per run keeps the factor local
    to the measurement window: machine contention on shared CI drifts over
    minutes, and a start-of-run probe decorrelates from workloads measured
    later. The probe never imports batho code, so an engine regression
    cannot inflate the factor and normalize itself away.
    """
    cpu_ms = probe_cpu_ms()
    io_ms = probe_io_ms()
    factor = machine_factor(
        cpu_ms,
        config["reference_cpu_ms"],
        clamp_min=config["clamp_min"],
        clamp_max=config["clamp_max"],
    )
    reference = config["reference_cpu_ms"]
    raw = cpu_ms / reference if reference > 0 and cpu_ms > 0 else 1.0
    return {
        "factor": round(factor, 4),
        "probe_cpu_ms": round(cpu_ms, 2),
        "probe_io_ms": round(io_ms, 2),
        "factor_raw": round(raw, 4),
        "clamped": abs(raw - factor) > 1e-9,
    }


def execute(
    budgets: dict, bench_ids: list[str], *, root: Path, generated_at: str, profile: str
) -> dict:
    scaling = _scaling_config(budgets)
    if not scaling["active"]:
        print("[bench] machine scaling inactive — nominal budgets", flush=True)
    results = []
    for bench_id in bench_ids:
        spec = budgets.get("benchmarks", {}).get(bench_id)
        if spec is None:
            continue
        print(f"[bench] {bench_id} …", flush=True)
        probe = _probe_factor(scaling) if scaling["active"] else None
        factor = probe["factor"] if probe else 1.0
        if probe:
            print(
                f"[bench] {bench_id} machine factor {factor:.3f} "
                f"(cpu probe {probe['probe_cpu_ms']:.1f}ms / io probe {probe['probe_io_ms']:.1f}ms)",
                flush=True,
            )
        row = run_benchmark(bench_id, spec, root=root, machine_speed_factor=factor)
        if probe:
            row["machine_factor"] = probe["factor"]
            row["probe_cpu_ms"] = probe["probe_cpu_ms"]
            row["probe_io_ms"] = probe["probe_io_ms"]
        results.append(row)
        print(
            f"[bench] {bench_id} -> {results[-1]['status']} ({results[-1].get('value')})",
            flush=True,
        )
    enforce_failed = 0
    for entry, bench_id in zip(results, bench_ids, strict=False):
        spec = budgets.get("benchmarks", {}).get(bench_id, {})
        if entry["status"] in ("fail", "timeout") and spec.get("enforce", False):
            enforce_failed += 1
    machine = {
        "scaling_active": scaling["active"],
        "reference_cpu_ms": scaling["reference_cpu_ms"],
        "clamp_min": scaling["clamp_min"],
        "clamp_max": scaling["clamp_max"],
        "probe_scope": "per_workload",
    }
    bundle = {
        "schema": SCHEMA,
        "run_id": generated_at,
        "profile": profile,
        "machine": machine,
        "environment": environment_fingerprint(),
        "results": sorted(results, key=lambda r: r["id"]),
        "summary": {
            "total": len(results),
            "passed": sum(1 for r in results if r["status"] == "pass"),
            "failed": sum(
                1 for r in results if r["status"] in ("fail", "timeout", "error")
            ),
            "skipped": sum(1 for r in results if r["status"] == "skip"),
            "budget_violations": sum(
                1 for r in results if r["status"] in ("fail", "timeout")
            ),
            "timed_out": sum(1 for r in results if r["status"] == "timeout"),
            "enforce_failed": enforce_failed,
        },
    }
    return bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "run", "gate", "report"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--profile", default="ci")
        cmd.add_argument("--ids", default=None)
        cmd.add_argument("--out", default=None)
        cmd.add_argument("--budgets", default=str(BUDGETS_PATH))
        cmd.add_argument("--generated-at", default=None)
        if name == "run":
            cmd.add_argument(
                "--enforce",
                action="store_true",
                help="exit non-zero when an enforced budget fails",
            )
    args = parser.parse_args(argv)

    budgets = load_budgets(Path(args.budgets))

    if args.command == "list":
        catalog = budgets.get("benchmarks", {})
        profiles = budgets.get("profiles", {})
        for bench_id in sorted(catalog):
            spec = catalog[bench_id]
            impl = (
                "yes"
                if not spec.get("implemented") is False
                and (WORKLOADS / f"{bench_id}.py").exists()
                else "no"
            )
            in_profiles = ",".join(
                p for p, members in sorted(profiles.items()) if bench_id in members
            )
            print(
                f"{bench_id:24} module={spec.get('module', ''):14} metric={spec.get('metric', ''):20} impl={impl:3} profiles={in_profiles}"
            )
        return 0

    generated_at = args.generated_at or time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
    )
    bench_ids = select_benchmarks(budgets, args.profile, args.ids)
    bundle = execute(
        budgets,
        bench_ids,
        root=REPO_ROOT,
        generated_at=generated_at,
        profile=args.profile,
    )

    out_path = (
        Path(args.out)
        if args.out
        else REPO_ROOT / "reports" / "suite" / "benchmarks.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(bundle, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    append_history(HISTORY_PATH, bundle)

    problems = validate_bundle(bundle)
    if problems:
        print("bundle validation problems:", problems, file=sys.stderr)

    if args.command == "report":
        print(json.dumps(bundle["summary"], indent=1, sort_keys=True))
        return 0

    print(
        f"benchmarks: {bundle['summary']['passed']}/{bundle['summary']['total']} passed; violations={bundle['summary']['budget_violations']}"
    )
    if args.command == "gate" or (args.command == "run" and args.enforce):
        return 1 if bundle["summary"]["enforce_failed"] else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
