"""tools/suite/verify.py — fast suite verification (manifest/naming/budgets)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import yaml

from .contracts import ManifestFileEntry, SuiteManifest
from .inventory import scan_suite
from .layout import budgets_path as default_budgets_path, manifest_path as default_manifest_path
from .manifest import validate_manifest
from .naming import forbidden_tokens_in, violates_naming

_ARCH_XFAIL_TOKEN_RE = re.compile(r"_?arch_?|arch_[a-z0-9_]*\d{3}")


def verify_naming(repo_root: Path) -> list[str]:
    problems: list[str] = []
    for facts in scan_suite(repo_root):
        for violation in violates_naming(Path(facts.path).name):
            problems.append(f"{facts.path}: {violation}")
        for func in facts.test_functions:
            tokens = forbidden_tokens_in(func.name)
            if tokens and func.uses_xfail:
                tokens = [t for t in tokens if not _ARCH_XFAIL_TOKEN_RE.fullmatch(t)]
            if tokens:
                problems.append(
                    f"{facts.path}::{func.name}: provenance tokens {', '.join(tokens)}"
                )
    return sorted(problems)


def verify_budgets(repo_root: Path, budgets_path: Path | None = None) -> list[str]:
    path = budgets_path or default_budgets_path(repo_root)
    if not path.exists():
        return [f"budgets file missing: {path}"]
    try:
        payload: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        return [f"budgets YAML invalid: {exc}"]
    if not isinstance(payload, dict):
        return ["budgets root is not a mapping"]
    problems: list[str] = []
    benchmarks = payload.get("benchmarks")
    if not isinstance(benchmarks, dict) or not benchmarks:
        problems.append("benchmarks catalog missing/empty")
        benchmarks = {}
    for bench_id, raw_spec in sorted(cast(dict[str, Any], benchmarks).items()):
        if not isinstance(raw_spec, dict):
            problems.append(f"{bench_id}: spec is not an object")
            continue
        spec = cast(dict[str, Any], raw_spec)
        metric = spec.get("metric")
        if not isinstance(metric, str) or not metric:
            problems.append(f"{bench_id}: missing metric")
        module = spec.get("module")
        modules = spec.get("modules", [])
        module_names = [module] if isinstance(module, str) else []
        if isinstance(modules, list):
            module_names.extend(m for m in modules if isinstance(m, str))
        if not module_names:
            problems.append(f"{bench_id}: missing module")
        budget = spec.get("budget")
        if not isinstance(budget, dict):
            problems.append(f"{bench_id}: missing budget")
        else:
            if budget.get("op") not in ("<=", ">=", "=="):
                problems.append(f"{bench_id}: invalid budget op {budget.get('op')!r}")
            value = budget.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                problems.append(f"{bench_id}: invalid budget value {value!r}")
        timeout_s = spec.get("timeout_s")
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or timeout_s <= 0
        ):
            problems.append(f"{bench_id}: missing/invalid timeout_s")
        repeats = spec.get("repeats", 1)
        if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats <= 0:
            problems.append(f"{bench_id}: invalid repeats {repeats!r}")

    profiles = payload.get("profiles", {})
    if isinstance(profiles, dict):
        catalog = set(benchmarks)
        for profile, members in sorted(cast(dict[str, Any], profiles).items()):
            if not isinstance(members, list):
                problems.append(f"profile {profile}: members are not a list")
                continue
            unknown = sorted(set(str(m) for m in members) - catalog)
            if unknown:
                problems.append(f"profile {profile}: unknown benchmarks {unknown}")
    else:
        problems.append("profiles is not a mapping")
    return sorted(problems)


def verify_manifest_coverage(
    repo_root: Path, manifest_path: Path | None = None
) -> list[str]:
    path = manifest_path or default_manifest_path(repo_root)
    try:
        manifest = cast(SuiteManifest, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return []
    manifest_paths = set(manifest.get("files", {}))
    discovered = {facts.path for facts in scan_suite(repo_root)}
    problems: list[str] = []
    for rel in sorted(discovered - manifest_paths):
        problems.append(f"test file missing from manifest: {rel}")
    for rel in sorted(manifest_paths - discovered):
        problems.append(f"manifest entry has no test file: {rel}")
    return problems


def manifest_file_summary(repo_root: Path, manifest_path: Path) -> dict[str, Any]:
    manifest = cast(
        SuiteManifest, json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    files: dict[str, ManifestFileEntry] = manifest.get("files", {})
    return {
        "schema": manifest.get("schema", ""),
        "files": len(files),
        "modules": len(manifest.get("modules", {})),
        "split_tasks": len(manifest.get("split_tasks", [])),
        "open_split_tasks": sum(
            1 for task in manifest.get("split_tasks", []) if not task.get("resolved")
        ),
        "dedupe": len(manifest.get("dedupe", [])),
        "removed_tests": len(manifest.get("removed_tests", [])),
        "retired_findings": len(manifest.get("retired_findings", {})),
        "known_failures": len(manifest.get("known_failures", {})),
    }


def verify_repo(
    repo_root: Path,
    manifest_path: Path | None = None,
    budgets_path: Path | None = None,
) -> dict[str, list[str]]:
    manifest_file = manifest_path or default_manifest_path(repo_root)
    manifest_problems = validate_manifest(repo_root, manifest_file)
    manifest_problems += verify_manifest_coverage(repo_root, manifest_file)
    return {
        "manifest": sorted(manifest_problems),
        "naming": verify_naming(repo_root),
        "budgets": verify_budgets(repo_root, budgets_path),
    }
