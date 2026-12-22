"""tests/determinism/support.py — subprocess build helpers for determinism gates."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from tests.support.paths import REPO_ROOT, TESTS_ROOT

FIXTURES = TESTS_ROOT / "fixtures" / "remediation"
_CLI = REPO_ROOT / "batho_cli.py"
_ORDERED_BUILD_HELPER = Path(__file__).resolve().parent / "golden" / "_build_ordered.py"


def copy_fixture(name: str, dest: Path) -> Path:
    source = FIXTURES / name
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(source, dest)
    return dest


def clear_artifact(repo: Path) -> None:
    batho_dir = repo / ".batho"
    if batho_dir.exists():
        shutil.rmtree(batho_dir)


def _subprocess_env(
    seed: int | None, extra: dict[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ)
    if seed is not None:
        env["PYTHONHASHSEED"] = str(seed)
    env["BATHO_NO_PROGRESS"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    if extra:
        env.update(extra)
    return env


def _run(
    args: list[str],
    *,
    cwd: Path,
    seed: int | None,
    timeout: int,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        env=_subprocess_env(seed, extra_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"command failed ({proc.returncode}): {' '.join(args)}\n"
            f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def run_build_subprocess(
    repo: Path,
    *,
    seed: int | None = 0,
    extra_args: tuple[str, ...] = (),
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    args = [
        sys.executable,
        str(_CLI),
        "build",
        "--root",
        str(repo),
        "--full",
        "--no-progress",
        *extra_args,
    ]
    return _run(args, cwd=REPO_ROOT, seed=seed, timeout=timeout)


def run_patch_subprocess(
    repo: Path,
    *,
    seed: int | None = 0,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    args = [
        sys.executable,
        str(_CLI),
        "patch",
        "--root",
        str(repo),
        "--no-progress",
    ]
    return _run(args, cwd=REPO_ROOT, seed=seed, timeout=timeout)


def run_build_with_completion_order(
    repo: Path,
    *,
    order: str,
    seed: int | None = 0,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    args = [
        sys.executable,
        str(_ORDERED_BUILD_HELPER),
        "--root",
        str(repo),
        "--order",
        order,
    ]
    return _run(args, cwd=REPO_ROOT, seed=seed, timeout=timeout)


def read_active_table(repo: Path, logical_name: str) -> list[dict[str, Any]]:
    import json

    import pyarrow.ipc as ipc

    artifact_dir = repo / ".batho" / "artifact"
    meta = json.loads((artifact_dir / "meta.json").read_text(encoding="utf-8"))
    filename = meta["active_files"][logical_name]
    table = ipc.open_file(str(artifact_dir / filename)).read_all()
    return table.to_pylist()
