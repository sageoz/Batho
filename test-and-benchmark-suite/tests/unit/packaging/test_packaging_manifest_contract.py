"""Unit coverage for static wheel/sdist packaging configuration."""

from __future__ import annotations

import tomllib
from pathlib import Path

from tests.support.paths import REPO_ROOT


def test_wheel_packages_and_console_script_mapping() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["name"] == "batho"
    assert project["scripts"]["batho"] == "batho_cli:main"

    wheel = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["packages"] == ["batho", "sdk/batho_plugin"]
    assert wheel["force-include"]["batho_cli.py"] == "batho_cli.py"

    assert (REPO_ROOT / "batho" / "__init__.py").is_file()
    assert (REPO_ROOT / "sdk" / "batho_plugin" / "__init__.py").is_file()
    assert (REPO_ROOT / "batho_cli.py").is_file()
    # sdk is a workspace parent only; it must not ship as a top-level package.
    assert not (REPO_ROOT / "sdk" / "__init__.py").exists()


def test_sdist_excludes_test_suite_and_caches() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    excludes = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]["exclude"]
    assert "test-and-benchmark-suite/" in excludes
    assert "docs-site/" in excludes
    assert ".github/" in excludes

    # Config templates consumed by the runtime are present at repo root.
    for name in ("batho.yaml.example", "pyproject.toml", "uv.lock"):
        assert (REPO_ROOT / name).is_file(), name


def test_first_party_package_versions_are_consistent() -> None:
    import batho

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert getattr(batho, "__version__", None) == version
    sdk_pyproject = tomllib.loads(
        (REPO_ROOT / "sdk" / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert sdk_pyproject["project"]["name"] == "batho-plugin-sdk"
