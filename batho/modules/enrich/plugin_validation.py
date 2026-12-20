"""Plugin validation service — shared stage-1/stage-2 validation orchestration.

Single source of truth for the "validate plugin YAML -> run fixture gate ->
decide pass/fail" flow used by `batho plugins validate`, `refine_apply` Stage 0,
and inline validation callers. Path-based wrappers preserve the legacy result
contracts; content-based wrappers delegate to the inline fixture gate batch.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from batho.modules.enrich.fixture_gate import (
    _candidate_rules_config,
    _failure_result,
    _rule_engine_guard,
    fixture_gate,
    load_gate_builtins,
    load_gate_sample_graph,
    validate_plugin_batch,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="enrich_plugin_validation")


def validate_plugin_schema(path: Path) -> tuple[dict[str, Any], bool]:
    """Stage 1: strict schema validation for one plugin file.

    Returns ``(result, gate_eligible)``. Gate eligibility is lenient
    validity, not strict validity — warnings (e.g. intra-plugin overlap
    hints) shouldn't block fixture testing; the gate's own checks decide
    acceptance. Re-validate non-strictly only when strict already failed.
    """
    from batho_plugin.rule_engine import validate_plugin_file

    result = validate_plugin_file(path, strict=True)
    lenient = (
        result
        if result.get("valid")
        else validate_plugin_file(path, strict=False)
    )
    return result, bool(lenient.get("valid"))


def validate_result_ok(result: dict[str, Any]) -> bool:
    """Legacy acceptance predicate: strict-valid + fixture gate passed."""
    if not result.get("valid"):
        return False
    gate = result.get("gate")
    if gate is not None and not gate.get("passed"):
        return False
    return True


def _ordered_path_candidate_rules(
    pending: list[tuple[Path, dict[str, Any]]],
    root: Path,
    *,
    write_cache: bool,
) -> dict[int, list]:
    """Compile each path candidate's rules once in deterministic source order."""
    from batho_plugin.rule_engine import load_effective_rules

    ordered = sorted(
        enumerate(pending), key=lambda item: Path(item[1][0]).as_posix()
    )
    compiled: dict[int, list] = {}
    for index, (path, _result) in ordered:
        try:
            if write_cache:
                rules, _stats = load_effective_rules(
                    _candidate_rules_config(path), root
                )
            else:
                with _rule_engine_guard(write_cache=False):
                    rules, _stats = load_effective_rules(
                        _candidate_rules_config(path), root
                    )
            compiled[index] = sorted(
                rules, key=lambda rule: (rule.name.lower(), rule.rule_id)
            )
        except Exception as exc:
            LOGGER.warning(
                "plugin_validation_sibling_compile_failed",
                path=Path(path).as_posix(),
                error_type=type(exc).__name__,
                error=str(exc),
            )
            compiled[index] = []
    return compiled


def run_fixture_gates(
    pending: list[tuple[Path, dict[str, Any]]],
    root: Path,
    sample_size: int,
    selectivity_pct: float,
    *,
    write_cache: bool = False,
) -> None:
    """Stage 2: run the fixture gate for each gate-eligible file result.

    The entity sample and builtin rule set are built once and shared across
    files — loading the artifact is the expensive step. Loader failures and
    per-file gate exceptions become gate errors instead of crashing the CLI.
    ENR-06 sibling conflicts are checked across all pending candidates using
    one compiled-rules pass ordered deterministically by source path/rule name.
    """
    root = Path(root)
    try:
        sample_graph, load_err = load_gate_sample_graph(root, sample_size)
    except Exception as exc:
        sample_graph, load_err = None, f"artifact load failed: {exc}"

    gate_builtins = None
    if load_err is None:
        try:
            if write_cache:
                gate_builtins = load_gate_builtins(root)
            else:
                with _rule_engine_guard(write_cache=False):
                    gate_builtins = load_gate_builtins(root)
        except Exception as exc:
            load_err = f"builtin rules load failed: {exc}"

    compiled_siblings: dict[int, list] = {}
    ordered_pending: list[tuple[int, Path]] = []
    if len(pending) > 1 and load_err is None:
        ordered_pending = [
            (index, Path(path))
            for index, (path, _result) in sorted(
                enumerate(pending),
                key=lambda item: Path(item[1][0]).as_posix(),
            )
        ]
        compiled_siblings = _ordered_path_candidate_rules(
            pending, root, write_cache=write_cache
        )

    for index, (path, result) in enumerate(pending):
        if load_err is not None:
            result["gate"] = _failure_result([load_err], selectivity_pct)
            continue
        try:
            others: list = []
            if len(pending) > 1:
                for other_index, _other_path in ordered_pending:
                    if other_index == index:
                        continue
                    others.extend(compiled_siblings.get(other_index, []))
            result["gate"] = fixture_gate(
                path,
                root,
                sample_size=sample_size,
                selectivity_pct=selectivity_pct,
                sample_graph=sample_graph,
                builtin_rules=gate_builtins,
                extra_candidate_rules=others,
                write_cache=write_cache,
            )
        except Exception as exc:
            result["gate"] = _failure_result(
                [f"fixture gate error: {exc}"], selectivity_pct
            )


def validate_plugin_paths(
    paths: list[Path | str],
    root: Path,
    *,
    selectivity_pct: float = 10.0,
    sample_size: int = 2000,
    validate_fixtures: bool = True,
    write_cache: bool = False,
) -> list[dict[str, Any]]:
    """Path-based validation wrapper used by CLI validate and refine_apply.

    Preserves the legacy per-file result shape (stage-1 result plus ``gate``
    for gate-eligible files) and input order.
    """
    root = Path(root)
    results: list[dict[str, Any]] = []
    pending_gate: list[tuple[Path, dict[str, Any]]] = []
    for raw_path in paths:
        path = Path(raw_path)
        result, gate_eligible = validate_plugin_schema(path)
        results.append(result)
        if gate_eligible:
            pending_gate.append((path, result))

    if validate_fixtures:
        if pending_gate:
            run_fixture_gates(
                pending_gate,
                root,
                sample_size,
                selectivity_pct,
                write_cache=write_cache,
            )
    else:
        for result in results:
            result["degraded"] = True
            result["fixture_result"] = None
    return results


def validate_plugin_files(
    paths: list[Path | str],
    root: Path,
    *,
    selectivity_pct: float = 10.0,
    sample_size: int = 2000,
    validate_fixtures: bool = True,
    write_cache: bool = False,
) -> list[dict[str, Any]]:
    """Alias for :func:`validate_plugin_paths` (path-based wrapper)."""
    return validate_plugin_paths(
        paths,
        root,
        selectivity_pct=selectivity_pct,
        sample_size=sample_size,
        validate_fixtures=validate_fixtures,
        write_cache=write_cache,
    )


def validate_plugin_contents(
    files: list[tuple[str, str | dict[str, Any]]],
    root: Path,
    *,
    selectivity_pct: float = 10.0,
    sample_size: int = 2000,
    validate_fixtures: bool = True,
    write_cache: bool = False,
) -> list[dict[str, Any]]:
    """Content-based validation wrapper (inline fixture gate batch)."""
    return validate_plugin_batch(
        files,
        root,
        selectivity_pct=selectivity_pct,
        sample_size=sample_size,
        validate_fixtures=validate_fixtures,
        write_cache=write_cache,
    )


__all__ = [
    "run_fixture_gates",
    "validate_plugin_batch",
    "validate_plugin_contents",
    "validate_plugin_files",
    "validate_plugin_paths",
    "validate_plugin_schema",
    "validate_result_ok",
]