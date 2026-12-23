"""End-to-end `batho install` CLI tests over a local file:// release tree."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

from tests.support.env import deterministic_env, scrub_batho_env
from tests.support.paths import REPO_ROOT

PACK_SKILLS = (
    "batho",
    "batho-setup",
    "batho-specs",
    "batho-execute",
    "batho-review",
)


def _build_fake_release_tree(root: Path, tag: str = "v1.0.0") -> Path:
    staged = root / "staging" / f"batho-skills-{tag.lstrip('v')}"
    skills = staged / "skills"
    for skill in PACK_SKILLS:
        skill_dir = skills / skill
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")

    tarball = root / "pack.tar.gz"
    with tarfile.open(tarball, "w:gz") as tf:
        tf.add(staged, arcname=f"batho-skills-{tag.lstrip('v')}")

    download_dir = root / "releases" / "download" / tag
    download_dir.mkdir(parents=True)
    asset_name = f"batho-skills-{tag.lstrip('v')}.tar.gz"
    shutil.copy(tarball, download_dir / asset_name)
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    (download_dir / "sha256sums.txt").write_text(
        f"{digest}  {asset_name}\n", encoding="utf-8"
    )
    return root / "releases"


def _install_env(home: Path, receipt_dir: Path, base_url: str) -> dict[str, str]:
    env = scrub_batho_env(deterministic_env())
    empty_bin = home / "empty-bin"
    empty_bin.mkdir(exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "BATHO_RECEIPT_DIR": str(receipt_dir),
            "BATHO_BASE_URL": base_url,
            "PATH": str(empty_bin),
            "PYTHONPATH": f"{REPO_ROOT}{os.pathsep}{REPO_ROOT / 'sdk'}",
        }
    )
    return env


def _run_install(
    project_dir: Path, env: dict[str, str], *argv: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "batho_cli", "install", *argv],
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def test_install_cli_project_scope_end_to_end(tmp_path: Path) -> None:
    releases = _build_fake_release_tree(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    env = _install_env(home, tmp_path / "state", f"file://{releases}")

    proc = _run_install(project, env, "--project", "--no-mcp", "--version", "1.0.0")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    canonical = project / ".agents" / "skills"
    for skill in PACK_SKILLS:
        assert (canonical / skill / "SKILL.md").is_file()
        assert (canonical / skill / ".batho-skill").is_file()
    receipt = json.loads(
        (tmp_path / "state" / "skills-receipt.json").read_text(encoding="utf-8")
    )
    assert receipt["version"] == "v1.0.0"
    assert receipt["scope"] == "project"
    assert receipt["dirs"] == [str(canonical.resolve())]
    assert "skills installed to v1.0.0" in proc.stdout


def test_install_cli_registers_cursor_mcp_and_mirror(tmp_path: Path) -> None:
    releases = _build_fake_release_tree(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    env = _install_env(home, tmp_path / "state", f"file://{releases}")

    proc = _run_install(project, env, "--agent", "cursor", "--version", "1.0.0")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    canonical = home / ".agents" / "skills"
    assert (canonical / "batho" / "SKILL.md").is_file()
    mirror = home / ".cursor" / "skills" / "batho"
    assert mirror.exists()
    if os.name != "nt":
        assert mirror.is_symlink()
        assert mirror.readlink() == canonical / "batho"
    mcp_config = json.loads(
        (home / ".cursor" / "mcp.json").read_text(encoding="utf-8")
    )
    entry = mcp_config["mcpServers"]["batho"]
    assert entry["args"][-1] == "mcp"
    assert "MCP registered" in proc.stdout

    rerun = _run_install(project, env, "--agent", "cursor", "--version", "1.0.0")
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert "already up to date (v1.0.0)" in rerun.stdout
    still = json.loads((home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert still["mcpServers"]["batho"] == entry


def test_install_cli_rejects_pinned_digest_mismatch(tmp_path: Path) -> None:
    releases = _build_fake_release_tree(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    env = _install_env(home, tmp_path / "state", f"file://{releases}")
    env["BATHO_EXPECTED_SHA256"] = "0" * 64

    proc = _run_install(project, env, "--project", "--no-mcp", "--version", "1.0.0")

    assert proc.returncode == 1
    assert "pinned digest mismatch" in proc.stderr
    assert not (project / ".agents" / "skills" / "batho").exists()
    assert not (tmp_path / "state" / "skills-receipt.json").exists()
