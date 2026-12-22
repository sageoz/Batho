"""tools/suite/results_merge.py — merge sharded pytest result payloads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PYTEST_RESULTS_SCHEMA = "batho.suite.pytest_results.v1"
REQUIRED_RECORD_KEYS = frozenset(
    {"nodeid", "file", "outcome", "duration_ms", "markers", "error"}
)


class ResultsMergeError(ValueError):
    """Raised when sharded pytest results cannot be merged safely."""


def merge_result_payloads(
    shard_payloads: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    """Merge validated shard payloads into one deterministic results payload."""
    merged: dict[str, dict[str, Any]] = {}
    origins: dict[str, str] = {}

    for shard, payload in shard_payloads:
        if payload.get("schema") != PYTEST_RESULTS_SCHEMA:
            raise ResultsMergeError(
                f"{shard}: schema mismatch {payload.get('schema')!r}"
            )
        tests = payload.get("tests")
        if not isinstance(tests, list):
            raise ResultsMergeError(f"{shard}: tests is not a list")
        for index, record in enumerate(tests):
            if not isinstance(record, dict):
                raise ResultsMergeError(
                    f"{shard}: test record {index} is not an object"
                )
            missing = sorted(REQUIRED_RECORD_KEYS - set(record))
            if missing:
                raise ResultsMergeError(
                    f"{shard}: test record {index} missing keys {missing}"
                )
            nodeid = record["nodeid"]
            if not isinstance(nodeid, str) or not nodeid:
                raise ResultsMergeError(
                    f"{shard}: test record {index} has invalid nodeid"
                )
            if nodeid in merged:
                raise ResultsMergeError(
                    f"duplicate nodeid {nodeid!r} in shards "
                    f"{origins[nodeid]!r} and {shard!r}"
                )
            merged[nodeid] = dict(record)
            origins[nodeid] = shard

    records = [merged[nodeid] for nodeid in sorted(merged)]
    return {
        "schema": PYTEST_RESULTS_SCHEMA,
        "tests": records,
        "summary": {
            "total": len(records),
            "passed": sum(1 for record in records if record["outcome"] == "passed"),
            "failed": sum(1 for record in records if record["outcome"] == "failed"),
            "skipped": sum(
                1 for record in records if record["outcome"] in ("skipped", "xfail")
            ),
            "duration_ms": round(
                sum(float(record["duration_ms"]) for record in records), 1
            ),
        },
    }


def merge_result_files(
    paths: list[Path],
    out_path: Path,
    *,
    expected_shards: int | None = None,
) -> dict[str, Any]:
    """Load shard result files, merge them, and write the combined payload."""
    if expected_shards is not None and len(paths) != expected_shards:
        raise ResultsMergeError(
            f"expected {expected_shards} shard result files, got {len(paths)}"
        )
    shard_payloads: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(paths):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ResultsMergeError(f"{path}: cannot read results JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ResultsMergeError(f"{path}: results root is not an object")
        shard_payloads.append((path.parent.name or path.as_posix(), payload))

    merged = merge_result_payloads(shard_payloads)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(merged, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return merged
