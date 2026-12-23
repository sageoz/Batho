"""ARCH-CLI-003: `batho install` must not force-overwrite foreign skill dirs
just because a receipt exists; only explicit `--force` may replace them."""

from __future__ import annotations

import argparse
from pathlib import Path

import batho.install as skills_mod
import batho.install.fetch as fetch_mod


def _ns(**overrides):
    defaults = dict(
        command="install",
        agent=[],
        all=False,
        project=False,
        version=None,
        copy=False,
        force=False,
        no_mcp=True,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _skills_src(tmp_path: Path) -> Path:
    from batho.install.detect import pack_skills

    src = tmp_path / "src" / "skills"
    for name in pack_skills():
        d = src / name
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")
    return src


def _stage_receipt_and_foreign_dir(isolated_home: Path) -> Path:
    from batho.install.receipt import write_receipt

    canonical = isolated_home / ".agents" / "skills"
    foreign = canonical / "batho"
    foreign.mkdir(parents=True)
    (foreign / "USER.md").write_text("user-created skill\n", encoding="utf-8")
    write_receipt("v1.0.0", "global", [str(canonical)])
    return foreign


def test_reinstall_preserves_foreign_dir_without_force(
    isolated_home: Path, empty_path: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    foreign = _stage_receipt_and_foreign_dir(isolated_home)
    src = _skills_src(tmp_path)
    monkeypatch.setattr(skills_mod, "fetch_pack", lambda *a, **k: src)
    monkeypatch.setattr(fetch_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")
    monkeypatch.setattr(skills_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")

    from batho.cli.install import cmd_install

    rc = cmd_install(_ns())
    out = capsys.readouterr()

    assert (foreign / "USER.md").is_file(), "foreign skill dir was overwritten"
    assert (foreign / "SKILL.md").is_file() is False
    assert "skipped(not-ours)" in out.out
    assert rc != 0, "install must fail honestly when a foreign dir blocks it"


def test_explicit_force_overwrites_foreign_dir(
    isolated_home: Path, empty_path: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    foreign = _stage_receipt_and_foreign_dir(isolated_home)
    src = _skills_src(tmp_path)
    monkeypatch.setattr(skills_mod, "fetch_pack", lambda *a, **k: src)
    monkeypatch.setattr(fetch_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")
    monkeypatch.setattr(skills_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")

    from batho.cli.install import cmd_install

    rc = cmd_install(_ns(force=True))
    out = capsys.readouterr()

    assert rc == 0, out.out + out.err
    assert not (foreign / "USER.md").exists()
    assert (foreign / "SKILL.md").is_file()


def test_cli_passes_only_explicit_force(
    isolated_home: Path, empty_path: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    from batho.install.install import InstallResult
    from batho.install.receipt import write_receipt

    write_receipt("v1.0.0", "global", [str(isolated_home / ".agents" / "skills")])
    monkeypatch.setattr(fetch_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")
    monkeypatch.setattr(skills_mod, "resolve_latest_version", lambda *a, **k: "v2.0.0")
    calls: list[dict] = []

    def _fake_install(*a, **k):
        calls.append(k)
        return InstallResult(
            version="v2.0.0", scope="global", records=[], receipt_path=None
        )

    monkeypatch.setattr(skills_mod, "install_pack", _fake_install)
    from batho.cli.install import cmd_install

    assert cmd_install(_ns()) == 0
    assert calls and calls[0].get("force") is False

    assert cmd_install(_ns(force=True)) == 0
    assert calls[-1].get("force") is True
