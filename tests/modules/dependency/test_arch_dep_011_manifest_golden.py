"""ARCH-DEP-011 regression: manifest-parse golden and poisoned-file isolation."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from batho.modules.dependency.manifest_parser import ManifestParser

_FIXTURE_ROOT = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "dependency"
    / "manifest_tree"
)
_GOLDEN = Path(__file__).resolve().parent / "golden" / "arch_dep_011_manifest_parse.json"

_MANIFEST_FILENAMES = (
    "requirements.txt",
    "pyproject.toml",
    "setup.cfg",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
    "pubspec.yaml",
    "Project.toml",
    "DESCRIPTION",
    "polyglot.csproj",
    "Gemfile",
    "polyglot.gemspec",
    "Package.swift",
    "polyglot.cabal",
    "build.zig.zon",
    "rebar.config",
    "polyglot.opam",
    "polyglot-1.0-1.rockspec",
    "cpanfile",
    "polyglot.agda-lib",
)


def _capture(root: Path) -> dict:
    parser = ManifestParser(workspace_config={})
    deps = parser.parse_manifests(root, config={})
    manifests = ManifestParser.detect_workspace_manifests(root, config={})
    return {
        "dependencies": [
            {
                "manager": dep.manager.value,
                "language": dep.language,
                "kind": dep.kind,
                "name": dep.name,
                "version_spec": dep.version_spec,
                "source_file": Path(dep.source_file)
                .relative_to(root)
                .as_posix(),
            }
            for dep in deps
        ],
        "workspace_manifests": [
            {
                "source_file": path.relative_to(root).as_posix(),
                "manager": meta.manager.value,
                "name": meta.name,
                "version": meta.version,
            }
            for path, meta in manifests
        ],
    }


def _render(data: dict) -> bytes:
    return (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")


def test_arch_dep_011_manifest_parse_golden_byte_identical(
    tmp_path: Path, monkeypatch
) -> None:
    expected = _GOLDEN.read_bytes()
    first = _render(_capture(_FIXTURE_ROOT))
    second = _render(_capture(_FIXTURE_ROOT))
    assert first == second == expected

    copied = tmp_path / "copied"
    shutil.copytree(_FIXTURE_ROOT, copied)
    assert _render(_capture(copied)) == expected

    real_rglob = Path.rglob

    def _reversed_rglob(self, pattern):
        entries = list(real_rglob(self, pattern))
        entries.reverse()
        return iter(entries)

    monkeypatch.setattr(Path, "rglob", _reversed_rglob)
    assert _render(_capture(_FIXTURE_ROOT)) == expected


def test_arch_dep_011_poisoned_manifest_isolated_per_manager(
    tmp_path: Path,
) -> None:
    for filename in _MANIFEST_FILENAMES:
        root = tmp_path / filename.replace(".", "_").replace("*", "star")
        root.mkdir(parents=True)
        expected_names: set[str] = set()
        if filename != "package.json":
            (root / "package.json").write_text(
                json.dumps(
                    {
                        "name": "good-js",
                        "dependencies": {"good-npm-dep": "1.0.0"},
                    }
                ),
                encoding="utf-8",
            )
            expected_names.add("good-npm-dep")
        if filename != "pyproject.toml":
            (root / "pyproject.toml").write_text(
                '[project]\nname = "good-py"\ndependencies = ["good-py-dep>=1"]\n',
                encoding="utf-8",
            )
            expected_names.add("good-py-dep")

        (root / filename).write_bytes(b"\xff\xfe\x00broken\x00manifest\x00")
        deps = ManifestParser(workspace_config={}).parse_manifests(
            root, config={}
        )
        names = {dep.name for dep in deps}
        assert names == expected_names, f"{filename}: {names} != {expected_names}"
        assert all(
            Path(dep.source_file).name != filename for dep in deps
        ), f"{filename}: poisoned manifest leaked a dependency"


def test_arch_dep_011_poisoned_metadata_file_skipped(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_bytes(b"\xff\xfe\x00broken")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "survivor"\nversion = "7.0.0"\n', encoding="utf-8"
    )
    meta = ManifestParser.detect_project_metadata(tmp_path, config={})
    assert meta is not None
    assert (meta.manager.value, meta.name, meta.version) == (
        "pip",
        "survivor",
        "7.0.0",
    )
    manifests = ManifestParser.detect_workspace_manifests(tmp_path, config={})
    assert [path.name for path, _meta in manifests] == ["pyproject.toml"]


@pytest.mark.parametrize(
    "filename",
    [
        "evil.csproj",
        "pom.xml",
    ],
)
def test_arch_dep_011_entity_xml_fixture_is_excluded(
    tmp_path: Path, filename: str
) -> None:
    payload = (_FIXTURE_ROOT / "malicious" / filename).read_text(encoding="utf-8")
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    assert (
        ManifestParser(workspace_config={}).parse_manifests(tmp_path, config={})
        == []
    )
    assert (
        ManifestParser.detect_workspace_manifests(tmp_path, config={}) == []
    )
