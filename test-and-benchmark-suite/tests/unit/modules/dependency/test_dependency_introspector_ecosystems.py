"""Unit coverage for ecosystem introspection paths (npm, crate, go, jar, gem)."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from batho.modules.dependency.introspector import (
    ThirdPartyIntrospector,
    _extract_from_files,
    _is_safe_dependency_name,
    _zig_zon_name_matches,
)


def test_safe_name_and_zig_zone_matching_helpers(tmp_path: Path) -> None:
    assert _is_safe_dependency_name("pkg-name") is True
    assert _is_safe_dependency_name("../evil") is False
    assert _is_safe_dependency_name("") is False
    assert _zig_zon_name_matches('  .name = "mylib",\n', "mylib") is True
    assert _zig_zon_name_matches('.name = "other",', "mylib") is False
    f1 = tmp_path / "a.rb"
    f1.write_text("class Foo\n  def bar; end\nend\n", encoding="utf-8")
    symbols = _extract_from_files([f1], [])
    assert isinstance(symbols, list)


def test_introspect_npm_exports_types_and_errors(tmp_path: Path) -> None:
    introspector = ThirdPartyIntrospector()
    empty = tmp_path / "empty"
    empty.mkdir()
    assert introspector.introspect_npm("pkg", env_path=empty) == {}
    assert introspector.introspect_npm("bad name", env_path=empty) == {}
    assert introspector.introspect_npm("../escape", env_path=empty) == {}
    assert introspector.introspect_npm("pkg", env_path=None) == {}

    node_modules = tmp_path / "node_modules"
    pkg_dir = node_modules / "mypkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {
                "exports": {
                    ".": "./index.js",
                    "./sub": {"import": "./esm/sub.js", "types": "./types/sub.d.ts"},
                    "./raw": {"browser": "./browser/raw.js"},
                    "./nested": "path/to/module.js",
                },
                "main": "dist/main.js",
                "typings": "types/index.d.ts",
            }
        ),
        encoding="utf-8",
    )
    (pkg_dir / "index.d.ts").write_text(
        "export declare function foo(): void;\n"
        "export const BAR = 1;\n"
        "export { baz, qux as quux };\n"
        "export default foo;\n"
        "export class _Private {}\n"
        "export interface Thing {}\n",
        encoding="utf-8",
    )
    result = introspector.introspect_npm("mypkg", env_path=node_modules)
    assert result["mypkg"]
    names = set(result["mypkg"])
    assert {"BAR", "baz", "qux", "Thing", "index"} <= names
    assert "_Private" not in names

    dist_pkg = node_modules / "distpkg"
    dist_pkg.mkdir()
    (dist_pkg / "package.json").write_text("{bad json", encoding="utf-8")
    (dist_pkg / "dist").mkdir()
    (dist_pkg / "dist" / "index.d.ts").write_text(
        "export function distFn(): void;\n", encoding="utf-8"
    )
    dist_result = introspector.introspect_npm("distpkg", env_path=node_modules)
    assert "distFn" in dist_result["distpkg"]

    no_dts = node_modules / "nodts"
    no_dts.mkdir()
    (no_dts / "package.json").write_text(
        '{"main": "lib/entry.js"}', encoding="utf-8"
    )
    assert introspector.introspect_npm("nodts", env_path=node_modules) == {
        "nodts": ["entry"]
    }


def test_introspect_crate_with_registry_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    introspector = ThirdPartyIntrospector()
    assert introspector.introspect_crate("bad name", env_path=tmp_path) == {}
    assert introspector.introspect_crate("mycrate", env_path=tmp_path / "missing") == {}

    registry = tmp_path / "registry" / "src" / "index.crates.io-abc"
    crate = registry / "mycrate-1.2.3"
    (crate / "src").mkdir(parents=True)
    (crate / "src" / "lib.rs").write_text(
        "pub fn run() {}\n"
        "pub struct Engine;\n"
        "pub enum State { A }\n"
        "pub trait Service {}\n"
        "pub mod inner;\n"
        "pub use run as start;\n"
        "fn private() {}\n",
        encoding="utf-8",
    )
    (crate / "src" / "main.rs").write_text("pub fn main_entry() {}\n", encoding="utf-8")
    result = introspector.introspect_crate(
        "mycrate", version_spec="1.2", env_path=tmp_path / "registry" / "src"
    )
    assert set(result["mycrate"]) >= {"run", "Engine", "State", "Service", "inner"}

    # crate at root without src/lib.rs falls back to crate dir
    flat = tmp_path / "flat" / "hash" / "mycrate"
    flat.mkdir(parents=True)
    (flat / "lib.rs").write_text("pub fn flat_fn() {}\n", encoding="utf-8")
    flat_result = introspector.introspect_crate("mycrate", env_path=tmp_path / "flat")
    assert flat_result == {"mycrate": ["flat_fn"]}

    empty = tmp_path / "empty-registry"
    (empty / "reg").mkdir(parents=True)
    assert introspector.introspect_crate("nosuch", env_path=empty) == {}

    # CARGO_HOME fallback root when env_path is None
    cargo_home = tmp_path / "cargo-home"
    (cargo_home / "registry" / "src" / "idx").mkdir(parents=True)
    (cargo_home / "registry" / "src" / "idx" / "mycrate-2.0.0" / "src").mkdir(parents=True)
    (cargo_home / "registry" / "src" / "idx" / "mycrate-2.0.0" / "src" / "lib.rs").write_text(
        "pub fn from_cargo() {}\n", encoding="utf-8"
    )
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))
    cargo_result = introspector.introspect_crate("mycrate")
    assert "from_cargo" in cargo_result["mycrate"]


def test_introspect_go_module_exports(tmp_path: Path) -> None:
    introspector = ThirdPartyIntrospector()
    assert introspector.introspect_go_module("bad name", env_path=tmp_path) == {}
    assert introspector.introspect_go_module("mod", env_path=tmp_path / "missing") == {}

    mod_cache = tmp_path / "modcache"
    module_dir = mod_cache / "mod@v1.2.3"
    module_dir.mkdir(parents=True)
    (module_dir / "mod.go").write_text(
        "package mod\n\n"
        "func Exported() {}\n"
        "func unexported() {}\n"
        "type Server struct {}\n"
        "var Global int\n"
        "const Max = 10\n",
        encoding="utf-8",
    )
    result = introspector.introspect_go_module("mod", env_path=mod_cache)
    assert set(result["mod"]) >= {"Exported", "Server", "Global", "Max"}
    assert "unexported" not in result["mod"]

    empty_cache = tmp_path / "empty-cache"
    empty_cache.mkdir()
    assert introspector.introspect_go_module("nomod", env_path=empty_cache) == {}


def _write_jar(path: Path, entries: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in entries.items():
            zf.writestr(name, content)


def test_introspect_jar_sources_binary_and_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    introspector = ThirdPartyIntrospector()
    assert introspector.introspect_jar("") == {}
    assert introspector.introspect_jar("../evil:artifact", env_path=tmp_path) == {}

    repo = tmp_path / "m2"
    version_dir = repo / "com" / "example" / "demo" / "1.0.0"
    _write_jar(
        version_dir / "demo-1.0.0-sources.jar",
        {
            "com/example/Foo.java": "class Foo {}",
            "com/example/Bar.java": "class Bar {}",
            "com/example/lower.java": "class lower {}",
        },
    )
    result = introspector.introspect_jar(
        "com.example:demo", version_spec="1.0", env_path=repo
    )
    assert result == {"com.example:demo": ["Bar", "Foo"]}

    # binary-only artifact with gradle-like group path
    gradle_root = tmp_path / "files-2.1"
    v2 = gradle_root / "com.example" / "binlib" / "2.0.0" / "hash"
    _write_jar(
        v2 / "binlib-2.0.0.jar",
        {
            "com/example/Outer.class": "",
            "com/example/Outer$Inner.class": "",
            "com/example/HelperKt.class": "",
            "com/example/lower.class": "",
        },
    )
    binary = introspector.introspect_jar(
        "com.example:binlib", version_spec="2.0", env_path=gradle_root
    )
    assert binary == {"com.example:binlib": ["Helper", "Outer"]}

    # newest two versions and broken jar tolerated
    broken_dir = repo / "com" / "example" / "broken" / "1.0.0"
    broken_dir.mkdir(parents=True)
    (broken_dir / "broken-1.0.0-sources.jar").write_text("not a zip", encoding="utf-8")
    assert introspector.introspect_jar("com.example:broken", env_path=repo) == {}

    assert introspector._class_names_from_jar(
        broken_dir / "broken-1.0.0-sources.jar", sources=True
    ) == []


def test_introspect_gem_and_resolution_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    introspector = ThirdPartyIntrospector()
    assert introspector.introspect_gem("bad name", env_path=tmp_path) == {}
    assert introspector.introspect_gem("mygem", env_path=tmp_path / "missing") == {}

    gem_home = tmp_path / "gems"
    old_gem = gem_home / "gems" / "mygem-1.0.0" / "lib"
    old_gem.mkdir(parents=True)
    (old_gem / "mygem.rb").write_text("class OldGem; end\n", encoding="utf-8")
    new_lib = gem_home / "gems" / "mygem-1.2.3" / "lib"
    new_lib.mkdir(parents=True)
    (new_lib / "mygem.rb").write_text(
        "module MyMod\n  class GemClass\n    def run; end\n  end\nend\n",
        encoding="utf-8",
    )
    helper_dir = new_lib / "mygem"
    helper_dir.mkdir()
    (helper_dir / "helper.rb").write_text("class Helper; end\n", encoding="utf-8")
    test_dir = new_lib / "spec"
    test_dir.mkdir()
    (test_dir / "gem_spec.rb").write_text("class SpecOnly; end\n", encoding="utf-8")

    result = introspector.introspect_gem(
        "mygem", version_spec="1.2.3", env_path=gem_home
    )
    assert set(result["mygem"]) >= {"MyMod", "GemClass", "run", "Helper"}
    assert "SpecOnly" not in result["mygem"]

    # empty gems root returns {}; gem without lib returns {}
    empty_gem_home = tmp_path / "empty-gems"
    (empty_gem_home / "gems").mkdir(parents=True)
    assert introspector.introspect_gem("mygem", env_path=empty_gem_home) == {}

    nolib = tmp_path / "nolib"
    (nolib / "mygem").mkdir(parents=True)
    assert introspector.introspect_gem("mygem", env_path=nolib) == {}

    # _resolve_gem_dir respects GEM_HOME then BUNDLE_PATH then ~/.gem
    monkeypatch.setenv("GEM_HOME", str(gem_home))
    assert introspector._resolve_gem_dir() == gem_home
    monkeypatch.delenv("GEM_HOME")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.setenv("BUNDLE_PATH", str(bundle))
    assert introspector._resolve_gem_dir() == bundle
    monkeypatch.delenv("BUNDLE_PATH")

    fake_home = tmp_path / "home"
    (fake_home / ".gem" / "ruby" / "3.2.0").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert introspector._resolve_gem_dir() == fake_home / ".gem" / "ruby" / "3.2.0"

    # fallback to gem env gemdir subprocess
    fake_home2 = tmp_path / "home2"
    fake_home2.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home2))
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, f"{tmp_path}\n", ""),
    )
    assert introspector._resolve_gem_dir() == tmp_path
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "err"),
    )
    assert introspector._resolve_gem_dir() is None
