"""tools/suite/contracts.py — shared TypedDict models for suite tooling.

Typed contracts for migration reports, the suite manifest, analyzer inputs
and outputs, coverage payloads, and benchmark result bundles. Models are
structural (TypedDict) so JSON payloads validate without runtime wrappers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

Severity = Literal["critical", "high", "medium", "low"]
TestType = Literal["unit", "integration", "benchmark"]
BudgetOp = Literal["<=", ">=", "=="]


class GapRuleMeta(TypedDict):
    severity: Severity
    effort: str
    recommendation: str
    deferred: NotRequired[bool]


class GapEntry(TypedDict):
    rule: str
    module: str
    severity: str
    message: str
    file: str
    node: str
    effort: str
    recommendation: str


class MigrationReport(TypedDict):
    moved: list[tuple[str, str]]
    symbol_renames: dict[str, dict[str, str]]
    path_problems: dict[str, list[str]]
    errors: list[str]


@dataclass(slots=True)
class PlanEntry:
    src: str
    dst: str
    type: str
    module: str
    kinds: list[str] = field(default_factory=list)
    finding_ids: list[str] = field(default_factory=list)
    override: bool = False
    subject: str = ""
    notes: list[str] = field(default_factory=list)


class ProvenanceEntry(TypedDict):
    finding_ids: list[str]
    tasks: list[str]
    specs: list[str]
    legacy_paths: list[str]


class ManifestFileEntry(TypedDict):
    type: str
    module: str
    kinds: list[str]
    soft_budget_ms: int | float
    hard_timeout_ms: int | float
    provenance: ProvenanceEntry
    structure_exception: NotRequired[str]


class ModuleSpec(TypedDict):
    source_globs: list[str]
    criticality: str
    coverage_floor: float
    benchmark_required: bool


class SplitTask(TypedDict):
    file: str
    into: list[str]
    reason: str
    resolved: NotRequired[bool]


class KnownFailure(TypedDict, total=False):
    owner: str
    reason: str
    since: str
    issue: str


class SuiteManifest(TypedDict):
    schema: str
    generated_at: str
    modules: dict[str, ModuleSpec]
    files: dict[str, ManifestFileEntry]
    dedupe: list[dict[str, Any]]
    removed_tests: list[dict[str, Any]]
    split_tasks: list[SplitTask]
    retired_findings: dict[str, str]
    known_failures: NotRequired[dict[str, KnownFailure]]
    dedupe_resolution: NotRequired[dict[str, Any]]


class CoverageSummary(TypedDict, total=False):
    num_statements: int
    covered_lines: int
    missing_lines: int
    excluded_lines: int
    percent_covered: float
    percent_statements_covered: float


class CoverageFileData(TypedDict, total=False):
    executed_lines: list[int]
    summary: CoverageSummary
    missing_lines: list[int]
    excluded_lines: list[int]
    functions: dict[str, Any]
    classes: dict[str, Any]


class CoveragePayload(TypedDict, total=False):
    meta: dict[str, Any]
    files: dict[str, CoverageFileData]
    totals: CoverageSummary


class CoverageFileRow(TypedDict):
    file: str
    statements: int
    covered: int
    missing: int
    pct: float


class ModuleCoverage(TypedDict):
    statements: int
    covered: int
    missing: int
    line_pct: float
    files: list[CoverageFileRow]


class PytestRecord(TypedDict):
    nodeid: str
    file: str
    outcome: str
    duration_ms: float
    markers: list[str]
    error: str


class PytestSummary(TypedDict, total=False):
    total: int
    passed: int
    failed: int
    skipped: int
    duration_ms: float


class PytestResultsPayload(TypedDict, total=False):
    schema: str
    tests: list[PytestRecord]
    summary: PytestSummary


class BudgetThreshold(TypedDict):
    op: str
    value: float


class BenchmarkResult(TypedDict, total=False):
    id: str
    module: str
    metric: str
    unit: str
    value: float
    budget: BudgetThreshold
    timeout_s: float
    duration_ms: float
    repeats: int
    status: str
    exit_code: int
    detail: str
    metrics: dict[str, float]
    volatile: dict[str, Any]


class BenchmarkSummary(TypedDict, total=False):
    total: int
    passed: int
    failed: int
    skipped: int
    timed_out: int
    budget_violations: int
    enforce_failed: int


class BenchmarkPayload(TypedDict, total=False):
    schema: str
    run_id: str
    profile: str
    environment: dict[str, Any]
    results: list[BenchmarkResult]
    summary: BenchmarkSummary


class BudgetSpec(TypedDict, total=False):
    metric: str
    module: str
    modules: list[str]
    unit: str
    budget: BudgetThreshold
    enforce: bool
    implemented: bool
    calibrated_at: str
    environment: dict[str, Any]
    phases: list[str]
    repeats: int
    timeout_s: float


class BudgetsPayload(TypedDict, total=False):
    schema: str
    profiles: dict[str, list[str]]
    benchmarks: dict[str, BudgetSpec]


class FileInventoryEntry(TypedDict):
    file: str
    module: str
    type: str
    loc: int
    tests: int
    finding_ids: list[str]
    signals: list[str]


class ModuleTests(TypedDict):
    unit: int
    integration: int
    benchmark: int
    total: int


class ModuleMetrics(TypedDict):
    criticality: str
    coverage_floor: float
    benchmark_required: bool
    test_files: int
    tests: ModuleTests
    line_pct: float | None
    coverage_measured: bool
    statements: int
    covered: int
    missing_lines: int
    max_test_duration_ms: float
    p95_test_duration_ms: float
    timeout_violations: int
    benchmarks: list[str]
    benchmark_status: str
    risk_score: float
    gap_ids: list[str]


class FindingsSummary(TypedDict):
    total: int
    mapped: int
    retired: int
    unmapped: int


class TypeCounts(TypedDict):
    unit: int
    integration: int
    benchmark: int


class SuiteSummary(TypedDict, total=False):
    tests_total: int
    passed: int
    failed: int
    skipped: int
    pass_rate: float
    duration_ms: float
    type_counts: dict[str, int]
    type_durations_ms: dict[str, float]
    type_p95_ms: dict[str, float]
    type_p95_target_ms: dict[str, int]
    type_node_soft_budget_ms: dict[str, int]
    coverage_line_pct: float
    test_files: int
    gap_counts: dict[str, int]
    benchmark_summary: BenchmarkSummary
    findings: FindingsSummary


class KnownFailureRow(TypedDict, total=False):
    nodeid: str
    owner: str
    reason: str
    since: str


class SuiteData(TypedDict, total=False):
    schema: str
    generated_at: str
    summary: SuiteSummary
    modules: dict[str, ModuleMetrics]
    gaps: list[GapEntry]
    files: list[FileInventoryEntry]
    benchmarks: list[BenchmarkResult]
    split_tasks: list[SplitTask]
    known_failures: list[KnownFailureRow]
    data_digest: str
    deadcode: dict[str, Any]
