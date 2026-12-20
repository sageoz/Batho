"""tests/golden/test_arch_extr_003_artifact_golden.py — build/patch byte goldens.

Repeated builds and patches of the single-file fixture run in separate
interpreter processes at the same repository path; canonical active artifact
table bytes are compared (run-log rows, file_tracking timestamps and the
run-scoped ``bsg.index_id`` nonce are excluded).

Baseline note (ARCH-EXTR-003): contextual-stub metadata embeds wall-clock
``created_at``, so both probes fail on baseline and are marked strict-xfail.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.determinism.support import (
    FIXTURES,
    clear_artifact,
    copy_fixture,
    run_build_subprocess,
    run_patch_subprocess,
)
from tests.golden.artifact_bytes import (
    diff_artifact_tables,
    repo_artifact_tables,
)

_APP_SOURCE = (FIXTURES / "single_file" / "app.py").read_text(encoding="utf-8")
_APP_MODIFIED = _APP_SOURCE.replace("return value + 1", "return value + 2")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ARCH-EXTR-003: wall-clock contextual-stub created_at makes repeated "
        "build artifact table bytes differ across processes"
    ),
)
def test_arch_extr_003_build_artifact_golden_byte_identical(tmp_path: Path) -> None:
    assert _APP_MODIFIED != _APP_SOURCE
    repo = copy_fixture("single_file", tmp_path / "repo")

    snapshots: list[dict[str, bytes]] = []
    for _ in range(2):
        (repo / "app.py").write_text(_APP_SOURCE, encoding="utf-8")
        clear_artifact(repo)
        run_build_subprocess(repo, seed=0)
        snapshots.append(repo_artifact_tables(repo))

    diffs = diff_artifact_tables(snapshots[0], snapshots[1])
    assert not diffs, "repeated build artifact bytes differ:\n" + "\n".join(diffs)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ARCH-EXTR-003: wall-clock contextual-stub created_at makes repeated "
        "patch artifact table bytes differ across processes"
    ),
)
def test_arch_extr_003_patch_artifact_golden_byte_identical(tmp_path: Path) -> None:
    assert _APP_MODIFIED != _APP_SOURCE
    repo = copy_fixture("single_file", tmp_path / "repo")

    snapshots: list[dict[str, bytes]] = []
    for _ in range(2):
        (repo / "app.py").write_text(_APP_SOURCE, encoding="utf-8")
        clear_artifact(repo)
        run_build_subprocess(repo, seed=0)
        (repo / "app.py").write_text(_APP_MODIFIED, encoding="utf-8")
        run_patch_subprocess(repo, seed=0)
        snapshots.append(repo_artifact_tables(repo))

    diffs = diff_artifact_tables(snapshots[0], snapshots[1])
    assert not diffs, "repeated patch artifact bytes differ:\n" + "\n".join(diffs)
