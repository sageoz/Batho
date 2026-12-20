"""tests/determinism/test_arch_graph_015_extraction_order.py — completion-order probe.

Runs a real build of the multi-file remediation fixture through a
test-controlled worker pool that completes files in reversed order, then
compares canonical artifact table bytes (ignoring ARCH-EXTR-003's wall-clock
``created_at`` so the probe isolates ordering).

Baseline note (ARCH-GRAPH-015 / ARCH-XCUT-001): completion order leaks into
file-id assignment and persisted row order, so the probe fails on baseline.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.determinism.support import (
    clear_artifact,
    copy_fixture,
    run_build_with_completion_order,
)
from tests.golden.artifact_bytes import (
    diff_artifact_tables,
    repo_artifact_tables,
)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ARCH-GRAPH-015/ARCH-XCUT-001: extraction completion order leaks into "
        "artifact file_id/row ordering"
    ),
)
def test_arch_graph_015_arch_xcut_001_shuffled_completion_order_bytes_identical(
    tmp_path: Path,
) -> None:
    repo = copy_fixture("shuffled_order", tmp_path / "repo")

    clear_artifact(repo)
    run_build_with_completion_order(repo, order="normal", seed=0)
    normal = repo_artifact_tables(repo, ignore_metadata_keys=("created_at",))

    clear_artifact(repo)
    run_build_with_completion_order(repo, order="reversed", seed=0)
    reversed_order = repo_artifact_tables(repo, ignore_metadata_keys=("created_at",))

    diffs = diff_artifact_tables(normal, reversed_order)
    assert not diffs, (
        "normal vs reversed extraction completion order produced different "
        "artifact bytes:\n" + "\n".join(diffs)
    )
