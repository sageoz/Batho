"""tests/determinism/test_arch_graph_002_hash_seed.py — hash-seed regression gate.

Builds a multi-file fixture with several contextual stubs/external symbols
under PYTHONHASHSEED=0/1/2 and compares canonical artifact table bytes.
"""

from __future__ import annotations

from pathlib import Path

from tests.determinism.support import (
    clear_artifact,
    copy_fixture,
    run_build_subprocess,
)
from tests.golden.artifact_bytes import (
    diff_artifact_tables,
    repo_artifact_tables,
)


def test_arch_graph_002_hash_seed_order_artifact_bytes_identical(tmp_path: Path) -> None:
    repo = copy_fixture("arch_graph_002_order", tmp_path / "repo")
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
