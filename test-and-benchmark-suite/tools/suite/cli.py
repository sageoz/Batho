"""tools/suite/cli.py — `python -m test-and-benchmark-suite.tools.suite` command surface.

Subcommands: analyze, report, scan, gaps, run, refresh-provenance,
manifest-stats, manifest, verify (spec section 9.4).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from .analyzer import analyze, data_digest
from .contracts import GapEntry, SuiteData, SuiteManifest
from .layout import (
    BENCHMARK_TESTS_REL_PATH,
    BUDGETS_REL_PATH,
    INTEGRATION_REL_PATH,
    MANIFEST_REL_PATH,
    SUITE_DIR_NAME,
    UNIT_REL_PATH,
)
from .manifest import validate_manifest
from .report import write_report
from .verify import (
    manifest_file_summary,
    verify_manifest_coverage,
    verify_repo,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_analyze(args: argparse.Namespace) -> int:
    repo_root = Path.cwd()
    generated_at = args.generated_at or _now_iso()
    data = analyze(
        repo_root,
        generated_at=generated_at,
        pytest_results_path=Path(args.results) if args.results else None,
        coverage_path=Path(args.coverage) if args.coverage else None,
        benchmarks_path=Path(args.benchmarks) if args.benchmarks else None,
        budgets_path=Path(args.budgets) if args.budgets else None,
        manifest_path=Path(args.manifest) if args.manifest else None,
        findings_path=Path(args.findings) if args.findings else None,
        deadcode_path=Path(args.deadcode) if args.deadcode else None,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    counts = data["summary"].get("gap_counts", {})
    total_gaps = sum(counts.values())
    print(
        f"suite-data: {len(data['modules'])} modules, "
        f"{len(data['files'])} files, {total_gaps} gaps ({counts})"
    )
    print(f"written: {out_path}")
    if args.check:
        problems = check_data(out_path)
        if problems:
            for problem in problems:
                print(f"check FAIL: {problem}")
            return 2
        print("check: ok")
    return 0


def check_data(path: Path) -> list[str]:
    problems: list[str] = []
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [f"invalid JSON: {exc}"]
    if not isinstance(raw, dict):
        return ["suite-data root is not an object"]
    data = cast(dict[str, Any], raw)
    if data.get("schema") != "batho.suite.data.v1":
        problems.append(f"schema mismatch: {data.get('schema')}")
    files = data.get("files", [])
    if isinstance(files, list) and files != sorted(
        files, key=lambda f: cast(dict[str, Any], f).get("file", "")
    ):
        problems.append("files not sorted")
    digest = data.get("data_digest", "")
    if not isinstance(digest, str) or len(digest) != 64:
        problems.append("digest missing/invalid")
    recomputed = data_digest(data)
    if recomputed != digest:
        problems.append(f"digest unstable: {str(digest)[:12]} != {recomputed[:12]}")
    return problems


def cmd_report(args: argparse.Namespace) -> int:
    raw: Any = json.loads(Path(args.data).read_text(encoding="utf-8"))
    data = cast(SuiteData, raw)
    llm_path = Path(args.llm) if args.llm else None
    if llm_path is not None and not llm_path.exists():
        llm_path = None  # absent artifact renders the empty state, not an error
    history_path = Path(args.history) if args.history else None
    out = write_report(
        cast(dict[str, Any], data),
        Path(args.out),
        generated_at=data.get("generated_at"),
        llm_path=llm_path,
        history_path=history_path,
    )
    print(f"written: {out} ({out.stat().st_size} bytes)")
    return 0


def cmd_deadcode(args: argparse.Namespace) -> int:
    from .deadcode import write_deadcode_report

    out = write_deadcode_report(
        Path.cwd(),
        Path(args.out),
        artifact_dir=Path(args.artifact) if args.artifact else None,
    )
    payload = json.loads(out.read_text(encoding="utf-8"))
    print(f"deadcode summary: {payload.get('summary', {})}")
    print(f"written: {out}")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    from .inventory import inventory_to_json, scan_suite

    facts = scan_suite(Path.cwd())
    if args.json:
        print(inventory_to_json(facts))
        return 0
    total_tests = sum(f.test_count for f in facts)
    print(f"{len(facts)} test files, {total_tests} test functions")
    if args.verbose:
        for f in facts:
            print(f"  {f.path}: {f.test_count} tests, {f.loc} lines")
    return 0


def cmd_refresh_provenance(args: argparse.Namespace) -> int:
    from .manifest import refresh_provenance

    manifest = refresh_provenance(Path.cwd(), Path(args.manifest))
    mapped = {
        fid
        for entry in manifest.get("files", {}).values()
        for fid in entry.get("provenance", {}).get("finding_ids", [])
    }
    print(
        f"provenance refreshed — {len(mapped)} finding IDs mapped across "
        f"{len(manifest.get('files', {}))} files"
    )
    return 0


def cmd_gaps(args: argparse.Namespace) -> int:
    raw: Any = json.loads(Path(args.data).read_text(encoding="utf-8"))
    data = cast(dict[str, Any], raw)
    gaps_list: list[GapEntry] = list(data.get("gaps", []))
    gaps: list[GapEntry] = gaps_list
    if args.severity:
        gaps = [g for g in gaps if g["severity"] == args.severity]
    if args.module:
        gaps = [g for g in gaps if g["module"] == args.module]
    for g in gaps:
        print(f"[{g['severity']}] {g['rule']} {g['module']}: {g['message'][:100]}")
    print(f"{len(gaps)} gaps")
    return 0


def cmd_manifest_stats(args: argparse.Namespace) -> int:
    raw: Any = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    manifest = cast(SuiteManifest, raw)
    files = manifest.get("files", {})
    types: dict[str, int] = {}
    for meta in files.values():
        types[meta["type"]] = types.get(meta["type"], 0) + 1
    print(f"{len(files)} files: {dict(sorted(types.items()))}")
    fids: set[str] = set()
    for meta in files.values():
        fids.update(meta.get("provenance", {}).get("finding_ids", []))
    print(
        f"{len(fids)} finding IDs mapped, {len(manifest.get('retired_findings', {}))} retired"
    )
    return 0


def cmd_manifest(args: argparse.Namespace) -> int:
    repo_root = Path.cwd()
    path = Path(args.manifest)
    problems = validate_manifest(repo_root, path) + verify_manifest_coverage(
        repo_root, path
    )
    if args.report and path.exists():
        summary = manifest_file_summary(repo_root, path)
        for key in sorted(summary):
            print(f"{key}: {summary[key]}")
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
        manifest = cast(SuiteManifest, raw)
        for task in manifest.get("split_tasks", []):
            state = "resolved" if task.get("resolved") else "open"
            print(f"split [{state}] {task.get('file', '')}: {task.get('reason', '')}")
        for record in manifest.get("dedupe", []):
            print(f"dedupe: {record}")
        for record in manifest.get("removed_tests", []):
            print(f"removed: {record}")
    if args.check or not args.report:
        if problems:
            for problem in problems:
                print(f"manifest FAIL: {problem}")
            return 1
        print("manifest: ok")
    elif problems:
        for problem in problems:
            print(f"manifest FAIL: {problem}")
        return 1
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    results = verify_repo(
        Path.cwd(),
        Path(args.manifest) if args.manifest else None,
        Path(args.budgets) if args.budgets else None,
    )
    total = 0
    for category in ("manifest", "naming", "budgets"):
        for problem in results[category]:
            total += 1
            print(f"{category}: {problem}")
    if total:
        print(f"verify FAIL ({total} problems)")
        return 1
    print("verify: ok")
    return 0


def cmd_merge_results(args: argparse.Namespace) -> int:
    """Merge sharded pytest result payloads for the analyzer."""
    from .results_merge import ResultsMergeError, merge_result_files

    try:
        merged = merge_result_files(
            [Path(raw) for raw in args.inputs],
            Path(args.out),
            expected_shards=args.expected_shards,
        )
    except ResultsMergeError as exc:
        print(f"merge-results FAIL: {exc}", file=sys.stderr)
        return 2
    summary = merged["summary"]
    print(
        "merged results: "
        f"{summary['total']} tests ({summary['passed']} passed, "
        f"{summary['failed']} failed, {summary['skipped']} skipped)"
    )
    print(f"written: {args.out}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """Run pytest with the results plugin (and optional coverage)."""
    import subprocess

    types = [t.strip() for t in args.types.split(",") if t.strip()]
    type_paths = {
        "unit": UNIT_REL_PATH,
        "integration": INTEGRATION_REL_PATH,
        "benchmark": BENCHMARK_TESTS_REL_PATH,
    }
    paths = [type_paths.get(t, t) for t in types] if types else [SUITE_DIR_NAME]
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["BATHO_SUITE_RESULTS"] = str(out_path)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        *paths,
        "-q",
        "--tb=no",
        "-p",
        "no:cacheprovider",
        "-rf",
    ]
    if args.coverage:
        coverage_json = Path("reports/suite/coverage.json")
        cmd += [
            "--cov=batho",
            "--cov=batho_cli",
            f"--cov-report=json:{coverage_json}",
            "--cov-report=term-missing",
        ]
    if args.extra:
        cmd += args.extra
    print("running:", " ".join(cmd))
    proc = subprocess.run(cmd, env=env, cwd=str(Path.cwd()))
    print(f"pytest exit: {proc.returncode}; results: {out_path}")
    return proc.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m test-and-benchmark-suite.tools.suite"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    analyze_p = sub.add_parser("analyze")
    analyze_p.add_argument("--manifest", default=MANIFEST_REL_PATH)
    analyze_p.add_argument("--results", default="reports/suite/pytest-results.json")
    analyze_p.add_argument("--coverage", default="reports/suite/coverage.json")
    analyze_p.add_argument("--benchmarks", default="reports/suite/benchmarks.json")
    analyze_p.add_argument(
        "--findings", default="docs-local/ARCHITECTURE_FINDINGS.json"
    )
    analyze_p.add_argument("--budgets", default=BUDGETS_REL_PATH)
    analyze_p.add_argument("--deadcode", default="reports/suite/dead-code.json")
    analyze_p.add_argument("--out", default="reports/suite/suite-data.json")
    analyze_p.add_argument("--generated-at", default=None)
    analyze_p.add_argument("--check", action="store_true")
    analyze_p.set_defaults(func=cmd_analyze)

    report_p = sub.add_parser("report")
    report_p.add_argument("--data", default="reports/suite/suite-data.json")
    report_p.add_argument("--out", default="reports/test-suite-report.html")
    report_p.add_argument("--llm", default="reports/suite/llm-analysis.json")
    report_p.add_argument("--history", default="reports/suite/benchmarks-history.jsonl")
    report_p.set_defaults(func=cmd_report)

    deadcode_p = sub.add_parser("deadcode")
    deadcode_p.add_argument("--out", default="reports/suite/dead-code.json")
    deadcode_p.add_argument("--artifact", default=None)
    deadcode_p.set_defaults(func=cmd_deadcode)

    merge_p = sub.add_parser("merge-results")
    merge_p.add_argument("inputs", nargs="+")
    merge_p.add_argument("--out", default="reports/suite/pytest-results.json")
    merge_p.add_argument("--expected-shards", type=int, default=None)
    merge_p.set_defaults(func=cmd_merge_results)

    run_p = sub.add_parser("run")
    run_p.add_argument(
        "--types",
        default="",
        help="comma-separated unit,integration,benchmark; empty = all",
    )
    run_p.add_argument("--coverage", action="store_true")
    run_p.add_argument("--out", default="reports/suite/pytest-results.json")
    run_p.add_argument("--extra", nargs="*", default=None, help="extra pytest args")
    run_p.set_defaults(func=cmd_run)

    scan_p = sub.add_parser("scan")
    scan_p.add_argument("--verbose", action="store_true")
    scan_p.add_argument("--json", action="store_true")
    scan_p.set_defaults(func=cmd_scan)

    gaps_p = sub.add_parser("gaps")
    gaps_p.add_argument("--data", default="reports/suite/suite-data.json")
    gaps_p.add_argument("--severity", default=None)
    gaps_p.add_argument("--module", default=None)
    gaps_p.set_defaults(func=cmd_gaps)

    refresh_p = sub.add_parser("refresh-provenance")
    refresh_p.add_argument("--manifest", default=MANIFEST_REL_PATH)
    refresh_p.set_defaults(func=cmd_refresh_provenance)

    stats_p = sub.add_parser("manifest-stats")
    stats_p.add_argument("--manifest", default=MANIFEST_REL_PATH)
    stats_p.set_defaults(func=cmd_manifest_stats)

    manifest_p = sub.add_parser("manifest")
    manifest_p.add_argument("--manifest", default=MANIFEST_REL_PATH)
    manifest_p.add_argument("--check", action="store_true")
    manifest_p.add_argument("--report", action="store_true")
    manifest_p.set_defaults(func=cmd_manifest)

    verify_p = sub.add_parser("verify")
    verify_p.add_argument("--manifest", default=MANIFEST_REL_PATH)
    verify_p.add_argument("--budgets", default=BUDGETS_REL_PATH)
    verify_p.set_defaults(func=cmd_verify)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)
