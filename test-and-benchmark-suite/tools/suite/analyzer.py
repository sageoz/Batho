"""tools/suite/analyzer.py — suite metrics, gap analysis, risk scoring.

Reads the manifest, pytest results, coverage, benchmark bundle, findings
and budgets; emits deterministic ``suite-data.json`` (spec section 9).
Missing inputs degrade gracefully — static analysis always runs.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, cast

import yaml

from .contracts import (
    BenchmarkPayload,
    BenchmarkResult,
    BudgetsPayload,
    CoveragePayload,
    FileInventoryEntry,
    FindingsSummary,
    GapEntry,
    KnownFailureRow,
    ManifestFileEntry,
    ModuleMetrics,
    ModuleSpec,
    ModuleTests,
    PytestRecord,
    PytestResultsPayload,
    SuiteData,
    SuiteManifest,
    SuiteSummary,
)
from .coverage_map import load_coverage, matches_any, module_coverage
from .gaps import gap
from .inventory import FileFacts, scan_suite
from .layout import benchmark_tests_root, budgets_path as default_budgets_path, manifest_path as default_manifest_path
from .naming import forbidden_tokens_in, violates_naming
from .scoring import SEVERITY_ORDER, SEVERITY_WEIGHT, risk_score

SUITE_DATA_SCHEMA = "batho.suite.data.v1"

STRUCT_LINE_LIMIT = 600
STRUCT_TEST_LIMIT = 40
FLAKE_SLEEP_MS = 50
COV_FILE_MIN_STATEMENTS = 100
COV_FILE_MAX_PCT = 40.0
INTEGRATION_REQUIRED_MODULES = frozenset({"mcp", "orchestrator", "cli", "install"})
TYPE_MARKERS = frozenset({"unit", "integration", "benchmark"})

# Spec §8.2 single-test soft budgets are two clauses: "p95 <= X; max <= Y".
# The p95 clause is a type-level distribution target; the max clause is the
# per-node threshold GAP-TIME-001 evaluates (a p95 target cannot be applied
# per node — ~5% of nodes exceed it by definition).
TYPE_P95_TARGET_MS = {"unit": 250, "integration": 5000, "benchmark": 2000}
TYPE_NODE_SOFT_BUDGET_MS = {"unit": 1000, "integration": 30000, "benchmark": 2000}


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def data_digest(payload: dict[str, Any]) -> str:
    """sha256 over canonical JSON excluding volatile fields."""
    clone = json.loads(_canon(payload))
    clone.pop("generated_at", None)
    clone.pop("data_digest", None)
    summary = clone.get("summary", {})
    summary.pop("duration_ms", None)
    return hashlib.sha256(_canon(clone).encode()).hexdigest()


def _analysis_date(generated_at: str) -> date:
    try:
        return date.fromisoformat(generated_at[:10])
    except ValueError:
        return date.min


def _is_timeout_record(record: PytestRecord) -> bool:
    outcome = str(record.get("outcome", "")).lower()
    if outcome in ("timeout", "timed_out", "killed"):
        return True
    error = str(record.get("error", ""))
    return bool(re.search(r"\b(?:timeout|timed out|killed)\b", error, re.IGNORECASE))


def _module_for_coverage_path(path: str, modules_meta: dict[str, ModuleSpec]) -> str:
    for module_id in sorted(modules_meta):
        globs = list(modules_meta[module_id].get("source_globs", []))
        if globs and matches_any(path, globs):
            return module_id
    return ""


def _benchmark_contract_source(repo_root: Path) -> str:
    bench_dir = benchmark_tests_root(repo_root)
    if not bench_dir.exists():
        return ""
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in sorted(bench_dir.glob("test_*.py"))
    )


def analyze(
    repo_root: Path,
    *,
    generated_at: str = "2026-12-21T00:00:00Z",
    pytest_results_path: Path | None = None,
    coverage_path: Path | None = None,
    benchmarks_path: Path | None = None,
    budgets_path: Path | None = None,
    manifest_path: Path | None = None,
    findings_path: Path | None = None,
    deadcode_path: Path | None = None,
) -> SuiteData:
    manifest_file = manifest_path or default_manifest_path(repo_root)
    manifest = cast(
        SuiteManifest, json.loads(manifest_file.read_text(encoding="utf-8"))
    )
    files_meta: dict[str, ManifestFileEntry] = manifest.get("files", {})
    modules_meta: dict[str, ModuleSpec] = manifest.get("modules", {})

    results_payload: PytestResultsPayload = {}
    if pytest_results_path and pytest_results_path.exists():
        results_payload = cast(
            PytestResultsPayload,
            json.loads(pytest_results_path.read_text(encoding="utf-8")),
        )
    test_records: list[PytestRecord] = list(results_payload.get("tests", []))
    results_by_file: dict[str, list[PytestRecord]] = {}
    for record in test_records:
        results_by_file.setdefault(record["file"], []).append(record)

    coverage: CoveragePayload = load_coverage(coverage_path) if coverage_path else {}

    benchmarks_payload: BenchmarkPayload = {}
    if benchmarks_path and benchmarks_path.exists():
        benchmarks_payload = cast(
            BenchmarkPayload,
            json.loads(benchmarks_path.read_text(encoding="utf-8")),
        )
    bench_results: list[BenchmarkResult] = list(benchmarks_payload.get("results", []))

    budgets_file = budgets_path or default_budgets_path(repo_root)
    budgets: BudgetsPayload = (
        cast(
            BudgetsPayload,
            yaml.safe_load(budgets_file.read_text(encoding="utf-8")) or {},
        )
        if budgets_file.exists()
        else {}
    )

    findings_file = (
        findings_path or repo_root / "docs-local" / "ARCHITECTURE_FINDINGS.json"
    )
    finding_ids: set[str] = set()
    if findings_file.exists():
        payload = json.loads(findings_file.read_text(encoding="utf-8"))
        finding_ids = {
            str(item.get("final_id", ""))
            for item in payload.get("findings", [])
            if isinstance(item, dict)
        }

    manifest_fids: set[str] = set()
    for file_meta in files_meta.values():
        manifest_fids.update(
            str(fid) for fid in file_meta.get("provenance", {}).get("finding_ids", [])
        )
    retired = {str(fid) for fid in manifest.get("retired_findings", {})}
    registered_fids = manifest_fids | retired

    deadcode: dict[str, Any] = {}
    if deadcode_path and deadcode_path.exists():
        try:
            deadcode = json.loads(deadcode_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            deadcode = {}

    scan: list[FileFacts] = scan_suite(repo_root)

    # ---------- per-file static analysis ----------
    gaps: list[GapEntry] = []
    file_inventory: list[FileInventoryEntry] = []
    body_hashes: dict[str, list[str]] = {}
    name_groups: dict[str, list[str]] = {}
    helper_hashes: dict[str, list[str]] = {}
    analysis_date = _analysis_date(generated_at)

    for facts in sorted(scan, key=lambda f: f.path):
        name = facts.path.rsplit("/", 1)[-1]
        meta = files_meta.get(facts.path, {})
        module = str(meta.get("module", ""))
        test_type = str(meta.get("type", ""))
        violations = violates_naming(name)
        if violations:
            gaps.append(
                gap(
                    "GAP-NAMING-001",
                    module,
                    f"file name violates: {', '.join(violations)}",
                    file=facts.path,
                )
            )
        if facts.loc > STRUCT_LINE_LIMIT or facts.test_count > STRUCT_TEST_LIMIT:
            exception = meta.get("structure_exception")
            if not exception:
                gaps.append(
                    gap(
                        "GAP-STRUCT-001",
                        module,
                        f"{facts.loc} lines / {facts.test_count} tests",
                        file=facts.path,
                    )
                )
        if "time_sleep" in facts.signals:
            if test_type == "unit":
                gaps.append(
                    gap(
                        "GAP-FLAKE-001",
                        module,
                        "time.sleep in unit test",
                        file=facts.path,
                    )
                )
            elif facts.max_sleep_ms > FLAKE_SLEEP_MS:
                gaps.append(
                    gap(
                        "GAP-FLAKE-001",
                        module,
                        f"time.sleep {facts.max_sleep_ms:.0f}ms > {FLAKE_SLEEP_MS}ms",
                        file=facts.path,
                    )
                )
        for helper_name, digest in facts.helper_body_sha1s.items():
            helper_hashes.setdefault(digest, []).append(f"{facts.path}::{helper_name}")
        for func in facts.test_functions:
            body_hashes.setdefault(func.body_sha1, []).append(
                f"{facts.path}::{func.name}"
            )
            norm = re.sub(r"_(e2e|unit|integration|determinism|golden)$", "", func.name)
            name_groups.setdefault(norm, []).append(f"{facts.path}::{func.name}")
            tokens = forbidden_tokens_in(func.name)
            if tokens and func.uses_xfail:
                # finding-ID tokens are required in xfail probe names by the
                # project finding-ID convention (spec preserves it); only
                # non-finding provenance tokens remain violations there.
                tokens = [
                    t
                    for t in tokens
                    if not re.fullmatch(r"_?arch_?|arch_[a-z0-9_]*\d{3}", t)
                ]
            if tokens:
                gaps.append(
                    gap(
                        "GAP-NAMING-001",
                        module,
                        f"function {func.name} has provenance tokens: {', '.join(tokens)}",
                        file=facts.path,
                        node=func.name,
                    )
                )
            for fid in func.xfail_finding_ids:
                if fid not in registered_fids:
                    gaps.append(
                        gap(
                            "GAP-PROV-001",
                            module,
                            f"xfail cites unregistered finding ID {fid}",
                            file=facts.path,
                            node=func.name,
                        )
                    )
            for expiry in func.quarantine_expiries:
                try:
                    expiry_date = date.fromisoformat(expiry.strip()[:10])
                except ValueError:
                    gaps.append(
                        gap(
                            "GAP-QUAR-001",
                            module,
                            f"invalid quarantine expiry {expiry!r}",
                            file=facts.path,
                            node=func.name,
                        )
                    )
                    continue
                if expiry_date < analysis_date:
                    gaps.append(
                        gap(
                            "GAP-QUAR-001",
                            module,
                            f"quarantine expired {expiry} (analysis date {analysis_date.isoformat()})",
                            file=facts.path,
                            node=func.name,
                        )
                    )
        file_inventory.append(
            {
                "file": facts.path,
                "module": module,
                "type": test_type,
                "loc": facts.loc,
                "tests": facts.test_count,
                "finding_ids": [
                    str(fid)
                    for fid in meta.get("provenance", {}).get("finding_ids", [])
                ],
                "signals": sorted(facts.signals),
            }
        )

    facts_by_path = {facts.path: facts for facts in scan}
    for rel, file_meta in sorted(files_meta.items()):
        prov_ids = list(file_meta.get("provenance", {}).get("finding_ids", []))
        if not prov_ids:
            continue
        facts = facts_by_path.get(rel)
        if facts is None:
            gaps.append(
                gap(
                    "GAP-PROV-001",
                    str(file_meta.get("module", "")),
                    "manifest finding IDs map to missing file",
                    file=rel,
                )
            )
        elif facts.test_count == 0:
            gaps.append(
                gap(
                    "GAP-PROV-001",
                    str(file_meta.get("module", "")),
                    f"manifest finding IDs map to no test ({len(prov_ids)} ids)",
                    file=rel,
                )
            )

    for _, nodes in sorted(body_hashes.items()):
        files_involved = sorted({n.split("::")[0] for n in nodes})
        if len(files_involved) > 1:
            gaps.append(
                gap(
                    "GAP-DUP-001",
                    "",
                    f"identical test bodies in {len(files_involved)} files",
                    file=";".join(files_involved[:3]),
                    node=nodes[0],
                )
            )
    for norm, nodes in sorted(name_groups.items()):
        files_involved = sorted({n.split("::")[0] for n in nodes})
        if len(files_involved) > 1:
            gaps.append(
                gap(
                    "GAP-DUP-002",
                    "",
                    f"normalised name '{norm}' in {len(files_involved)} files",
                    file=";".join(files_involved[:3]),
                )
            )
    for _, nodes in sorted(helper_hashes.items()):
        files_involved = sorted({n.split("::")[0] for n in nodes})
        if len(files_involved) > 1:
            gaps.append(
                gap(
                    "GAP-DUP-003",
                    "",
                    f"identical helper bodies in {len(files_involved)} files",
                    file=";".join(files_involved[:3]),
                    node=nodes[0],
                )
            )

    # ---------- per-module metrics ----------
    module_entries: dict[str, ModuleMetrics] = {}
    module_aliases: dict[str, set[str]] = {}
    for module_id in sorted(modules_meta):
        module_aliases.setdefault(module_id, set()).add(module_id)
        module_aliases.setdefault(module_id.rsplit(".", 1)[-1], set()).add(module_id)

    catalog_ids_by_module: dict[str, set[str]] = {}
    for bench_id, spec in sorted((budgets.get("benchmarks") or {}).items()):
        raw_spec: dict[str, Any] = dict(spec)
        declared_raw = raw_spec.get("modules")
        declared = declared_raw if isinstance(declared_raw, list) else []
        for raw_module in [raw_spec.get("module", ""), *declared]:
            if not isinstance(raw_module, str) or not raw_module:
                continue
            for module_id in module_aliases.get(raw_module, set()):
                catalog_ids_by_module.setdefault(module_id, set()).add(str(bench_id))

    results_by_bench_id: dict[str, list[BenchmarkResult]] = {}
    result_ids_by_module: dict[str, set[str]] = {}
    for entry in bench_results:
        bench_id = str(entry.get("id", ""))
        if not bench_id:
            continue
        results_by_bench_id.setdefault(bench_id, []).append(entry)
        raw_module = entry.get("module", "")
        if isinstance(raw_module, str) and raw_module:
            for module_id in module_aliases.get(raw_module, set()):
                result_ids_by_module.setdefault(module_id, set()).add(bench_id)

    for module_id, meta in sorted(modules_meta.items()):
        module_files = [f for f in file_inventory if f["module"] == module_id]
        unit_files = [f for f in module_files if f["type"] == "unit"]
        integration_files = [f for f in module_files if f["type"] == "integration"]
        benchmark_files = [f for f in module_files if f["type"] == "benchmark"]
        unit_tests = sum(f["tests"] for f in unit_files)
        integration_tests = sum(f["tests"] for f in integration_files)
        benchmark_tests = sum(f["tests"] for f in benchmark_files)

        source_globs = list(meta.get("source_globs", []))
        cov = (
            module_coverage(coverage, source_globs)
            if coverage
            else {
                "line_pct": 0.0,
                "statements": 0,
                "covered": 0,
                "missing": 0,
                "files": [],
            }
        )
        measured = bool(coverage) and bool(cov["files"])
        floor = meta.get("coverage_floor", 0)

        durations: list[float] = []
        timeout_violations = 0
        for f in module_files:
            for record in results_by_file.get(f["file"], []):
                duration = float(record["duration_ms"])
                durations.append(duration)
                node_budget = TYPE_NODE_SOFT_BUDGET_MS.get(f["type"], 1000)
                if duration > node_budget:
                    timeout_violations += 1
        durations.sort()
        p95 = (
            durations[min(len(durations) - 1, int(len(durations) * 0.95 + 0.9999) - 1)]
            if durations
            else 0.0
        )

        benchmark_ids = sorted(
            catalog_ids_by_module.get(module_id, set())
            | result_ids_by_module.get(module_id, set())
        )
        executed_ids = [
            bench_id for bench_id in benchmark_ids if bench_id in results_by_bench_id
        ]
        all_passed = all(
            result.get("status") == "pass"
            for bench_id in executed_ids
            for result in results_by_bench_id[bench_id]
        )
        if not benchmark_ids:
            benchmark_status = "none"
        elif len(executed_ids) == len(benchmark_ids) and all_passed:
            benchmark_status = "covered"
        else:
            benchmark_status = "partial"

        tests: ModuleTests = {
            "unit": unit_tests,
            "integration": integration_tests,
            "benchmark": benchmark_tests,
            "total": unit_tests + integration_tests + benchmark_tests,
        }
        module_entries[module_id] = {
            "criticality": str(meta.get("criticality", "medium")),
            "coverage_floor": floor,
            "benchmark_required": bool(meta.get("benchmark_required", False)),
            "test_files": len(module_files),
            "tests": tests,
            "line_pct": cov["line_pct"] if measured else None,
            "coverage_measured": measured,
            "statements": int(cov["statements"]),
            "covered": int(cov["covered"]),
            "missing_lines": int(cov["missing"]),
            "max_test_duration_ms": round(durations[-1], 1) if durations else 0.0,
            "p95_test_duration_ms": round(float(p95), 1),
            "timeout_violations": timeout_violations,
            "benchmarks": benchmark_ids,
            "benchmark_status": benchmark_status,
            "risk_score": 0.0,
            "gap_ids": [],
        }

    # coverage gaps — modules
    for module_id, entry in sorted(module_entries.items()):
        if not coverage or not entry.get("coverage_measured"):
            continue
        floor = entry["coverage_floor"]
        pct = entry["line_pct"] or 0.0
        if entry["statements"] == 0:
            continue
        if pct == 0.0 and entry["statements"] > 0:
            gaps.append(
                gap(
                    "GAP-COV-001",
                    module_id,
                    f"0% line coverage over {entry['statements']} statements",
                )
            )
        elif floor and pct < floor:
            deficit = floor - pct
            severity = "high" if deficit > 15 else "medium"
            gaps.append(
                gap(
                    "GAP-COV-002",
                    module_id,
                    f"{pct}% < floor {floor}% (deficit {round(deficit, 1)}pp)",
                    severity=severity,
                )
            )

    # coverage gaps — files (>=100 statements and <40% covered)
    if coverage:
        for file_path, data in sorted((coverage.get("files") or {}).items()):
            file_summary = data.get("summary", {})
            statements = int(file_summary.get("num_statements", 0))
            pct = float(file_summary.get("percent_covered", 0.0))
            if statements < COV_FILE_MIN_STATEMENTS or pct >= COV_FILE_MAX_PCT:
                continue
            norm = file_path.replace("\\", "/")
            module_id = _module_for_coverage_path(norm, modules_meta)
            gaps.append(
                gap(
                    "GAP-COV-003",
                    module_id,
                    f"{norm}: {round(pct, 1)}% < {COV_FILE_MAX_PCT:.0f}% over {statements} statements",
                    file=norm,
                )
            )

    # type gaps
    for module_id, entry in sorted(module_entries.items()):
        meta = modules_meta[module_id]
        has_source = bool(meta.get("source_globs"))
        total = entry["tests"]["total"]
        if has_source and entry["tests"]["unit"] == 0 and total > 0:
            gaps.append(gap("GAP-TYPE-003", module_id, "tests exist but no unit tests"))
        elif (
            has_source
            and entry["tests"]["unit"] == 0
            and total == 0
            and module_id not in ("architecture", "packaging", "scripts")
        ):
            gaps.append(
                gap("GAP-TYPE-001", module_id, "module has source and 0 unit tests")
            )
        if (
            has_source
            and module_id in INTEGRATION_REQUIRED_MODULES
            and entry["tests"]["integration"] == 0
        ):
            gaps.append(
                gap(
                    "GAP-TYPE-002",
                    module_id,
                    "module has I/O surface and 0 integration tests",
                )
            )
        if module_id in ("scripts", "packaging") and total == 0:
            gaps.append(gap("GAP-SCRIPT-001", module_id, "module has 0 tests"))

    # benchmark gaps
    for module_id, entry in sorted(module_entries.items()):
        if entry["benchmark_required"] and not entry["benchmarks"]:
            gaps.append(
                gap("GAP-BENCH-001", module_id, "benchmark required but none mapped")
            )
    contract_source = _benchmark_contract_source(repo_root)
    for bench_id, spec in sorted((budgets.get("benchmarks") or {}).items()):
        raw_spec: dict[str, Any] = dict(spec)
        budget_obj = raw_spec.get("budget")
        timeout_s = raw_spec.get("timeout_s")
        valid_budget = (
            isinstance(budget_obj, dict)
            and budget_obj.get("op") in ("<=", ">=", "==")
            and isinstance(budget_obj.get("value"), (int, float))
            and not isinstance(budget_obj.get("value"), bool)
        )
        valid_timeout = (
            isinstance(timeout_s, (int, float))
            and not isinstance(timeout_s, bool)
            and timeout_s > 0
        )
        if not valid_budget or not valid_timeout:
            gaps.append(
                gap(
                    "GAP-BENCH-002",
                    str(raw_spec.get("module", "")),
                    f"benchmark {bench_id} missing/invalid budget or timeout_s",
                )
            )
        if bench_id not in contract_source:
            gaps.append(
                gap(
                    "GAP-BENCH-004",
                    str(raw_spec.get("module", "")),
                    f"benchmark {bench_id} has no contract test in benchmarks/tests/",
                )
            )
    for entry in bench_results:
        if entry.get("status") in ("fail", "timeout"):
            gaps.append(
                gap(
                    "GAP-BENCH-003",
                    str(entry.get("module", "")),
                    f"benchmark {entry.get('id')} status={entry.get('status')}",
                )
            )

    # time gaps — per-node soft budget is the type's max clause (spec §8.2)
    for record in test_records:
        file_meta = files_meta.get(record["file"], {})
        test_type = str(file_meta.get("type", "unit"))
        budget = TYPE_NODE_SOFT_BUDGET_MS.get(test_type)
        if budget and record["duration_ms"] > budget and record["outcome"] == "passed":
            gaps.append(
                gap(
                    "GAP-TIME-001",
                    str(file_meta.get("module", "")),
                    f"{record['duration_ms']}ms > {test_type} max soft budget {budget}ms",
                    file=record["file"],
                    node=record["nodeid"],
                )
            )
        if _is_timeout_record(record):
            gaps.append(
                gap(
                    "GAP-TIME-002",
                    str(file_meta.get("module", "")),
                    f"{record['nodeid']} timed out or was killed",
                    file=record["file"],
                    node=record["nodeid"],
                )
            )

    # type-level p95 targets — distribution clause of the same budget rows
    durations_by_type: dict[str, list[float]] = {
        "unit": [],
        "integration": [],
        "benchmark": [],
    }
    for record in test_records:
        test_type = str(files_meta.get(record["file"], {}).get("type", "unit"))
        if test_type in durations_by_type:
            durations_by_type[test_type].append(float(record["duration_ms"]))
    type_p95_ms: dict[str, float] = {}
    for test_type, durs in durations_by_type.items():
        if not durs:
            type_p95_ms[test_type] = 0.0
            continue
        durs.sort()
        p95_val = durs[min(len(durs) - 1, int(len(durs) * 0.95 + 0.9999) - 1)]
        type_p95_ms[test_type] = round(p95_val, 1)
        target = TYPE_P95_TARGET_MS[test_type]
        if p95_val > target:
            gaps.append(
                gap(
                    "GAP-TIME-003",
                    "",
                    f"{test_type} p95 {p95_val:.0f}ms > {target}ms p95 target",
                )
            )

    # marker gaps
    for record in test_records:
        file_meta = files_meta.get(record["file"], {})
        expected = str(file_meta.get("type", ""))
        if not expected:
            continue
        markers = [str(m) for m in record.get("markers", [])]
        type_markers = [m for m in markers if m in TYPE_MARKERS]
        if expected not in type_markers:
            gaps.append(
                gap(
                    "GAP-MARK-001",
                    str(file_meta.get("module", "")),
                    f"missing type marker {expected}",
                    file=record["file"],
                    node=record["nodeid"],
                )
            )
        conflicting = sorted(set(type_markers) - {expected})
        if conflicting:
            gaps.append(
                gap(
                    "GAP-MARK-001",
                    str(file_meta.get("module", "")),
                    f"conflicting type markers {', '.join(conflicting)}",
                    file=record["file"],
                    node=record["nodeid"],
                )
            )

    # findings gaps
    unmapped = sorted(finding_ids - manifest_fids - retired)
    for fid in unmapped:
        gaps.append(
            gap(
                "GAP-FIND-001", "", f"finding {fid} has no test node and is not retired"
            )
        )

    # scoring per module
    module_gaps: dict[str, list[GapEntry]] = {}
    for g in gaps:
        module_gaps.setdefault(g["module"], []).append(g)
    for module_id, entry in sorted(module_entries.items()):
        weighted = sum(
            SEVERITY_WEIGHT.get(g["severity"], 1.0)
            for g in module_gaps.get(module_id, [])
        )
        entry["risk_score"] = risk_score(
            floor=entry["coverage_floor"] if entry.get("coverage_measured") else 0,
            line_pct=(entry["line_pct"] or 0.0),
            unit_tests=entry["tests"]["unit"],
            integration_required=module_id in INTEGRATION_REQUIRED_MODULES,
            integration_tests=entry["tests"]["integration"],
            benchmark_required=entry["benchmark_required"],
            benchmark_count=len(entry["benchmarks"]),
            timeout_violations=entry["timeout_violations"],
            total_tests=max(1, entry["tests"]["total"]),
            weighted_gap_count=weighted,
            criticality=entry["criticality"],
        )
        entry["gap_ids"] = sorted({g["rule"] for g in module_gaps.get(module_id, [])})

    if deadcode:
        for finding in deadcode.get("findings", []):
            kind = finding.get("kind")
            if kind == "zero_caller_nonpublic" and finding.get("confidence") == "high":
                gaps.append(
                    gap(
                        "GAP-DEAD-001",
                        _module_for_coverage_path(str(finding.get("file", "")), modules_meta),
                        f"{finding.get('name')} — {finding.get('detail', '')}",
                        file=str(finding.get("file", "")),
                        node=str(finding.get("symbol", "")),
                    )
                )
            elif kind == "test_only_symbol":
                gaps.append(
                    gap(
                        "GAP-DEAD-003",
                        _module_for_coverage_path(str(finding.get("file", "")), modules_meta),
                        f"{finding.get('name')} — test-only symbol",
                        file=str(finding.get("file", "")),
                        node=str(finding.get("symbol", "")),
                    )
                )
        for pin in deadcode.get("test_pins", []):
            if pin.get("kind") in ("xfail", "skip"):
                gaps.append(
                    gap(
                        "GAP-DEAD-004",
                        "",
                        f"{pin.get('kind')} pin: {pin.get('reason', '')[:80]}",
                        file=str(pin.get("file", "")),
                    )
                )

    # deterministic gap ordering: severity, risk desc, module, rule
    risk_by_module = {m: e["risk_score"] for m, e in module_entries.items()}
    gaps.sort(
        key=lambda g: (
            SEVERITY_ORDER.get(g["severity"], 9),
            -risk_by_module.get(g["module"], 0),
            g["module"],
            g["rule"],
            g["message"],
        )
    )

    summary_raw = results_payload.get("summary", {})
    type_durations: dict[str, float] = {
        "unit": 0.0,
        "integration": 0.0,
        "benchmark": 0.0,
    }
    type_counts: dict[str, int] = {"unit": 0, "integration": 0, "benchmark": 0}
    for record in test_records:
        t = str(files_meta.get(record["file"], {}).get("type", "unit"))
        if t in type_durations:
            type_durations[t] += float(record["duration_ms"])
            type_counts[t] += 1

    known_failures_raw = manifest.get("known_failures", {})
    known_failures: list[KnownFailureRow] = [
        cast(KnownFailureRow, {"nodeid": nodeid, **dict(meta)})
        for nodeid, meta in sorted(known_failures_raw.items())
    ]
    findings_summary: FindingsSummary = {
        "total": len(finding_ids),
        "mapped": len(finding_ids & manifest_fids),
        "retired": len(retired),
        "unmapped": len(unmapped),
    }
    summary: SuiteSummary = {
        "tests_total": int(
            summary_raw.get("total", sum(f["tests"] for f in file_inventory))
        ),
        "passed": int(summary_raw.get("passed", 0)),
        "failed": int(summary_raw.get("failed", 0)),
        "skipped": int(summary_raw.get("skipped", 0)),
        "pass_rate": round(
            100 * summary_raw.get("passed", 0) / max(1, summary_raw.get("total", 1)),
            1,
        ),
        "duration_ms": float(summary_raw.get("duration_ms", 0.0)),
        "type_counts": type_counts,
        "type_durations_ms": {
            k: round(v, 1) for k, v in sorted(type_durations.items())
        },
        "type_p95_ms": {k: type_p95_ms.get(k, 0.0) for k in sorted(type_durations)},
        "type_p95_target_ms": dict(TYPE_P95_TARGET_MS),
        "type_node_soft_budget_ms": dict(TYPE_NODE_SOFT_BUDGET_MS),
        "coverage_line_pct": _global_coverage(coverage),
        "test_files": len(file_inventory),
        "gap_counts": _gap_counts(gaps),
        "benchmark_summary": benchmarks_payload.get("summary", {}),
        "findings": findings_summary,
    }
    payload: SuiteData = {
        "schema": SUITE_DATA_SCHEMA,
        "generated_at": generated_at,
        "summary": summary,
        "modules": module_entries,
        "gaps": gaps,
        "files": sorted(file_inventory, key=lambda f: f["file"]),
        "benchmarks": sorted(bench_results, key=lambda b: str(b.get("id", ""))),
        "split_tasks": list(manifest.get("split_tasks", [])),
        "known_failures": known_failures,
        "data_digest": "",
    }
    if deadcode:
        payload["deadcode"] = {
            "artifact": deadcode.get("artifact", {}),
            "summary": deadcode.get("summary", {}),
            "findings": deadcode.get("findings", []),
            "deprecations": deadcode.get("deprecations", []),
            "test_pins": deadcode.get("test_pins", []),
        }
    payload["data_digest"] = data_digest(cast(dict[str, Any], payload))
    return payload


def _global_coverage(coverage: CoveragePayload) -> float:
    if not coverage:
        return 0.0
    totals = coverage.get("totals", {})
    return round(float(totals.get("percent_covered", 0.0)), 1)


def _gap_counts(gaps: list[GapEntry]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for g in gaps:
        counts[g["severity"]] = counts.get(g["severity"], 0) + 1
    return dict(sorted(counts.items()))
