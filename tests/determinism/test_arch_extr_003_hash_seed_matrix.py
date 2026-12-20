"""tests/determinism/test_arch_extr_003_hash_seed_matrix.py — subprocess hash-seed determinism gate.

Builds the single-file remediation fixture under PYTHONHASHSEED=0/1/2 in
separate interpreter processes and compares canonical artifact table bytes.

Baseline note (ARCH-EXTR-003): contextual stubs embed a wall-clock
``created_at`` in persisted metadata, so the probe intentionally fails on
baseline. ``xfail(strict=True)`` keeps the default suite green while ensuring
a fix clears the marker (XPASS is a failure until the probe is promoted).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.determinism.support import (
    clear_artifact,
    copy_fixture,
    read_active_table,
    run_build_subprocess,
)
from tests.golden.artifact_bytes import (
    diff_artifact_tables,
    repo_artifact_tables,
)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ARCH-EXTR-003: contextual-stub metadata embeds wall-clock created_at, "
        "so real build artifact table bytes differ across processes"
    ),
)
def test_arch_extr_003_hash_seed_matrix_artifact_bytes_identical(tmp_path: Path) -> None:
    repo = copy_fixture("single_file", tmp_path / "repo")
    snapshots: dict[int, dict[str, bytes]] = {}
    for seed in (0, 1, 2):
        clear_artifact(repo)
        run_build_subprocess(repo, seed=seed)
        snapshots[seed] = repo_artifact_tables(repo)

    reference = snapshots[0]
    for seed in (1, 2):
        diffs = diff_artifact_tables(reference, snapshots[seed])
        assert not diffs, (
            f"build artifact bytes differ for PYTHONHASHSEED=0 vs {seed}:\n"
            + "\n".join(diffs)
        )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ARCH-EXTR-003: contextual-stub metadata_json contains the wall-clock "
        "created_at key"
    ),
)
def test_arch_extr_003_contextual_stub_metadata_has_no_created_at(tmp_path: Path) -> None:
    repo = copy_fixture("single_file", tmp_path / "repo")
    clear_artifact(repo)
    run_build_subprocess(repo, seed=0)

    rows = read_active_table(repo, "agent_views")
    stub_rows = [
        row
        for row in rows
        if row.get("metadata_json")
        and "contextual_stub" in str(row["metadata_json"])
    ]
    assert stub_rows, "fixture must produce at least one contextual stub"

    offending = []
    for row in stub_rows:
        metadata = json.loads(row["metadata_json"])
        if "created_at" in metadata:
            offending.append((row["entity_id"], metadata["created_at"]))
    assert not offending, (
        "contextual-stub metadata embeds wall-clock created_at: "
        + ", ".join(f"{eid}={ts!r}" for eid, ts in offending)
    )
