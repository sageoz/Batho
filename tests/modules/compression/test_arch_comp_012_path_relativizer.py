"""ARCH-COMP-012: PathRelativizer resolves relative inputs against root, no leaks."""

from __future__ import annotations

from pathlib import Path

from batho.modules.compression.bsg_map.relativizer import PathRelativizer


def test_arch_comp_012_relative_input_resolves_against_root_not_cwd(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    sub = root / "sub"
    sub.mkdir(parents=True)
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(sub)

    rel = PathRelativizer(str(root))

    assert rel("a.py") == "a.py"
    assert rel("sub/a.py") == "sub/a.py"
    assert rel("./sub/../a.py") == "a.py"


def test_arch_comp_012_out_of_root_paths_never_leak_absolute_paths(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    rel = PathRelativizer(str(root))

    assert rel("/etc/passwd") == "<external>/passwd"
    assert not rel("/etc/passwd").startswith("/")
    assert rel(str(root / "src" / "a.py")) == "src/a.py"
    assert rel("../escape.py") == "<external>/escape.py"
    assert rel("/etc/passwd") == "<external>/passwd"
