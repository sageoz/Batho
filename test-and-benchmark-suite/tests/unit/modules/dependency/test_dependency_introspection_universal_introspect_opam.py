"""tests/unit/modules/dependency/test_dependency_introspection_universal_introspect_opam.py — behaviour-split from tests/unit/modules/dependency/test_dependency_introspection_universal.py."""

from __future__ import annotations

from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest

from batho.core.schemas import PackageManager

from batho.modules.dependency.indexer import (
    _ENV_MATRIX,
    _LANGUAGE_INTROSPECTORS,
    DependencyIndexer,
)

from batho.modules.dependency.introspector import (
    ThirdPartyIntrospector,
    _is_safe_dependency_name,
)

from batho.modules.extraction.scope_manager import ScopeManager
from tests.integration.modules.dependency.test_dependency_introspection_full_scan import _accounted_total
from tests.unit.modules.dependency.test_dependency_introspection_universal import _isolated_stores
from tests.unit.modules.dependency.test_dependency_introspection_universal import _write
from tests.unit.modules.dependency.test_dependency_introspection_universal import introspector
from tests.support.dependency_helpers import make_indexer





class TestIntrospectOpam:

    def test_mli_interfaces(self, tmp_path, introspector):
        lib = tmp_path / "opam" / "default" / "lib" / "lwt"
        _write(
            lib / "lwt.mli",
            "val sleep : float -> unit Lwt.t\ntype 'a t\nmodule Lwt_list : sig end\nexception Canceled\n",
        )
        result = introspector.introspect_opam("lwt", None, tmp_path / "opam")
        assert "sleep" in result["lwt"]
        assert "t" in result["lwt"]
        assert "Lwt_list" in result["lwt"]
        assert "Canceled" in result["lwt"]

    def test_ml_fallback_when_no_mli(self, tmp_path, introspector):
        lib = tmp_path / "opam" / "default" / "lib" / "cmdliner"
        _write(lib / "cmdliner.ml", "let exit = 0\nlet term = 1\n")
        result = introspector.introspect_opam("cmdliner", None, tmp_path / "opam")
        assert "exit" in result["cmdliner"]
        assert "term" in result["cmdliner"]

    def test_missing_root_returns_empty(self, introspector):
        assert introspector.introspect_opam("lwt") == {}


class TestIntrospectLuarocks:

    def test_module_table_functions(self, tmp_path, introspector):
        share = tmp_path / "luarocks" / "share" / "lua" / "5.4"
        _write(
            share / "lpeg.lua",
            "local M = {}\nfunction M.match(p, s) end\n"
            "function M.compile(p) end\nreturn M\n",
        )
        result = introspector.introspect_luarocks("lpeg", None, tmp_path / "luarocks")
        assert "match" in result["lpeg"]
        assert "compile" in result["lpeg"]

    def test_missing_tree_returns_empty(self, introspector):
        assert introspector.introspect_luarocks("lpeg") == {}


class TestIntrospectCpan:

    def test_package_and_subs(self, tmp_path, introspector):
        root = tmp_path / "perl5" / "lib" / "perl5"
        _write(
            root / "Try" / "Tiny.pm",
            "package Try::Tiny;\nsub try {}\nsub catch {}\nsub _private {}\n",
        )
        result = introspector.introspect_cpan("Try::Tiny", None, root)
        assert "Try::Tiny" in result["Try::Tiny"]
        assert "try" in result["Try::Tiny"]
        assert "catch" in result["Try::Tiny"]
        assert "_private" not in result["Try::Tiny"]

    def test_dist_form_name_resolves_module_file(self, tmp_path, introspector):
        """cpanfile stores Try::Tiny as Try-Tiny; the .pm path must still be
        found (issue d53a8e27c4f6)."""
        root = tmp_path / "perl5" / "lib" / "perl5"
        _write(
            root / "Try" / "Tiny.pm", "package Try::Tiny;\nsub try {}\nsub catch {}\n"
        )
        result = introspector.introspect_cpan("Try-Tiny", None, root)
        assert result
        syms = next(iter(result.values()))
        assert "try" in syms and "catch" in syms

    def test_missing_root_returns_empty(self, introspector):
        assert introspector.introspect_cpan("Try::Tiny") == {}


class TestIntrospectJarGradle:

    def _make_sources_jar(self, path: Path, entries: list[str]) -> None:
        import zipfile

        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as zf:
            for e in entries:
                zf.writestr(e, "// source")

    def test_gradle_store_sources_jar(self, tmp_path, monkeypatch, introspector):
        store = tmp_path / "gradle" / "caches" / "modules-2" / "files-2.1"
        self._make_sources_jar(
            store
            / "org.apache.commons"
            / "commons-lang3"
            / "3.14.0"
            / "abc"
            / "commons-lang3-3.14.0-sources.jar",
            [
                "org/apache/commons/lang3/StringUtils.java",
                "org/apache/commons/lang3/ArrayUtils.java",
            ],
        )
        monkeypatch.setenv("GRADLE_USER_HOME", str(tmp_path / "gradle"))
        result = introspector.introspect_jar("org.apache.commons:commons-lang3", "3.14")
        assert "StringUtils" in result["org.apache.commons:commons-lang3"]
        assert "ArrayUtils" in result["org.apache.commons:commons-lang3"]

    def test_gradle_store_binary_jar_fallback(
        self, tmp_path, monkeypatch, introspector
    ):
        import zipfile

        store = tmp_path / "gradle" / "caches" / "modules-2" / "files-2.1"
        jar = (
            store / "com.google.guava" / "guava" / "33.0.0" / "abc" / "guava-33.0.0.jar"
        )
        jar.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(jar, "w") as zf:
            zf.writestr("com/google/common/collect/ImmutableList.class", b"\x00\x01")
            zf.writestr("com/google/common/base/Strings.class", b"\x00\x01")
        monkeypatch.setenv("GRADLE_USER_HOME", str(tmp_path / "gradle"))
        result = introspector.introspect_jar("com.google.guava:guava", "33")
        assert "ImmutableList" in result["com.google.guava:guava"]
        assert "Strings" in result["com.google.guava:guava"]

    def test_no_store_returns_empty_no_stub(self, introspector):
        result = introspector.introspect_jar("org.example:missing", "1.0")
        assert result == {}  # was {artifact: [artifactId]} before dep-02


class TestCacheVersionBump:

    def test_v1_cache_entry_is_a_miss(self, tmp_path):
        """Old (v1-hash) cache files are never read after the version bump."""
        import hashlib

        import msgpack

        from batho.modules.dependency.resolution_cache import ResolutionCache

        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        legacy_key = hashlib.sha256(b"react:^19:npm:.").hexdigest()[:16]
        legacy_file = cache_dir / "dep" / f"{legacy_key}.msgpack"
        legacy_file.parent.mkdir(exist_ok=True)
        legacy_file.write_bytes(msgpack.packb({"react": ["stub"]}))

        cache = ResolutionCache(cache_dir)
        assert cache.get_symbols("react", "^19", "npm", scope=".") is None


class TestFullScanContract:
    """FS-04 matrix: full_scan ∈ {true, false} × gate outcomes, the pinned
    bucket attribution, and the completeness invariant."""

    _indexer = staticmethod(make_indexer)

    def _dep(
        self,
        name: str = "requests",
        language: str = "python",
        manager=PackageManager.PIP,
    ) -> "DependencySpec":
        from batho.modules.dependency.manifest_parser import DependencySpec

        return DependencySpec(
            name=name,
            version_spec=">=1",
            manager=manager,
            language=language,
            source_file="pyproject.toml",
        )

    def _fake_python(self, monkeypatch, idx) -> dict:
        seen: dict = {}

        def fake(name, version_spec=None, env_path=None, project_root=None):
            seen[name] = env_path
            return {name: ["sym"]}

        monkeypatch.setattr(idx.introspector, "introspect_python", fake)
        return seen

    def _popular_python_package(self) -> str:
        from batho.modules.dependency.popular_packages import PopularPackagesDB

        db = PopularPackagesDB()
        for name in ("requests", "numpy", "pydantic", "pyyaml", "pytest"):
            if db.should_introspect("python", name, False):
                return name
        # fall back to the first DB member for python
        return next(iter(db._package_sets["python"]))

    NON_POPULAR = "zzz-definitely-not-a-popular-package"

    # -- full_scan: false → popular only --------------------------------

    def test_false_popular_dep_introspected(self, tmp_path, monkeypatch):
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path)
        self._fake_python(monkeypatch, idx)
        idx._index_dependencies_parallel([self._dep(self._popular_python_package())])
        assert idx.stats.deps_introspected == 1
        assert idx.stats.deps_gate_dropped == 0
        assert _accounted_total(idx.stats) == idx.stats.deps_unique == 1

    def test_false_non_popular_dep_gate_dropped(self, tmp_path):
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path)
        idx._index_dependencies_parallel([self._dep(self.NON_POPULAR)])
        assert idx.stats.deps_gate_dropped == 1
        assert idx.stats.deps_introspected == 0
        assert _accounted_total(idx.stats) == idx.stats.deps_unique == 1

    def test_false_no_ecosystem_dep_counts_as_gate_dropped(self, tmp_path):
        """Pinned attribution (D4): gate ② runs before route ④, so a
        non-popular bash dep is gate_dropped when full_scan=false."""
        idx = self._indexer(tmp_path)
        idx._index_dependencies_parallel([self._dep(self.NON_POPULAR, language="bash")])
        assert idx.stats.deps_gate_dropped == 1
        assert idx.stats.deps_no_ecosystem == 0

    def test_gate_drop_debug_log_with_hint(self, tmp_path):
        import structlog.testing

        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path)
        with structlog.testing.capture_logs() as logs:
            idx._index_dependencies_parallel([self._dep(self.NON_POPULAR)])
        events = [e for e in logs if e.get("event") == "introspection_gate_dropped"]
        assert events, "gate-drop debug log missing"
        assert "full_scan: true" in events[0]["hint"]

    def test_false_manager_disabled_popular_dep(self, tmp_path):
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(
            tmp_path,
            cfg={
                "introspection": {"managers": {"pip": False}},
            },
        )
        idx._index_dependencies_parallel([self._dep(self._popular_python_package())])
        assert idx.stats.deps_manager_disabled == 1
        assert idx.stats.deps_introspected == 0
        assert _accounted_total(idx.stats) == idx.stats.deps_unique == 1

    # -- full_scan: true → all declared ---------------------------------

    def test_true_non_popular_dep_introspected(self, tmp_path, monkeypatch):
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path, cfg={"introspection": {"full_scan": True}})
        seen = self._fake_python(monkeypatch, idx)
        idx._index_dependencies_parallel([self._dep(self.NON_POPULAR)])
        assert idx.stats.deps_introspected == 1
        assert idx.stats.deps_gate_dropped == 0
        assert self.NON_POPULAR in seen

    def test_true_no_ecosystem_dep_classified(self, tmp_path):
        idx = self._indexer(tmp_path, cfg={"introspection": {"full_scan": True}})
        idx._index_dependencies_parallel([self._dep("anything", language="bash")])
        assert idx.stats.deps_no_ecosystem == 1
        assert idx.stats.deps_gate_dropped == 0

    def test_true_manager_disabled_dep(self, tmp_path):
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(
            tmp_path,
            cfg={
                "introspection": {"full_scan": True, "managers": {"pip": False}},
            },
        )
        idx._index_dependencies_parallel([self._dep(self.NON_POPULAR)])
        assert idx.stats.deps_manager_disabled == 1

    def test_true_venvless_dep_skipped(self, tmp_path):
        idx = self._indexer(tmp_path, cfg={"introspection": {"full_scan": True}})
        idx._index_dependencies_parallel([self._dep(self._popular_python_package())])
        assert idx.stats.deps_skipped_no_env == 1
        assert idx.stats.deps_introspected == 0
        assert _accounted_total(idx.stats) == idx.stats.deps_unique == 1

    def test_cached_dep_accounted_once(self, tmp_path):
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path)
        dep = self._dep(self._popular_python_package())
        idx.cache.put_symbols(
            dep.name,
            dep.version_spec,
            "pip",
            {dep.name: ["sym"]},
            scope=idx._dep_scope_key(dep),
        )
        idx._index_dependencies_parallel([dep])
        assert idx.stats.deps_cached == 1
        assert idx.stats.deps_introspected == 0
        assert _accounted_total(idx.stats) == idx.stats.deps_unique == 1

    def test_unique_count_not_raw_rows(self, tmp_path, monkeypatch):
        """Duplicate manifest rows collapse to one unique dep."""
        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path, cfg={"introspection": {"full_scan": True}})
        self._fake_python(monkeypatch, idx)
        dep = self._dep(self._popular_python_package())
        idx._index_dependencies_parallel([dep, dep, dep])
        assert idx.stats.deps_unique == 1
        assert idx.stats.deps_declared == 0  # raw rows set by run(), not here
        assert _accounted_total(idx.stats) == 1

    # -- invariant --------------------------------------------------------

    def test_no_accounting_mismatch_logged_on_clean_run(self, tmp_path, monkeypatch):
        import structlog.testing

        (tmp_path / ".venv").mkdir()
        idx = self._indexer(tmp_path, cfg={"introspection": {"full_scan": True}})
        self._fake_python(monkeypatch, idx)
        with structlog.testing.capture_logs() as logs:
            idx._index_dependencies_parallel(
                [
                    self._dep(self._popular_python_package()),
                    self._dep(self.NON_POPULAR),
                    self._dep("x", language="bash"),
                ]
            )
        assert not [
            e for e in logs if e.get("event") == "introspection_accounting_mismatch"
        ]
        assert idx.stats.deps_unique == 3
        assert _accounted_total(idx.stats) == 3

    def test_invariant_canary_detects_uncounted_dep(self, tmp_path):
        """A stats object with an uncounted dep must trigger the warning —
        proves the assertion detects future gates added without a bucket."""
        import structlog.testing

        idx = self._indexer(tmp_path)
        idx.stats.deps_unique = 2
        idx.stats.deps_introspected = 1  # one dep unaccounted
        with structlog.testing.capture_logs() as logs:
            idx._assert_accounting_invariant()
        events = [
            e for e in logs if e.get("event") == "introspection_accounting_mismatch"
        ]
        assert events and events[0]["unique"] == 2 and events[0]["accounted"] == 1


class TestSafeDependencyName:
    """``_is_safe_dependency_name`` gates manifest-derived names before they
    reach subprocess argv or glob paths — a leading-dash name would parse as
    a flag in calls like ``ghc-pkg field <name>`` (issue 66778e44a336)."""

    def test_rejects_leading_dash(self):
        assert _is_safe_dependency_name("-x") is False
        assert _is_safe_dependency_name("--help") is False
        assert _is_safe_dependency_name("-") is False

    def test_rejects_traversal_null_and_absolute(self):
        assert _is_safe_dependency_name("../etc") is False
        assert _is_safe_dependency_name("a/../b") is False
        assert _is_safe_dependency_name("a\0b") is False
        assert _is_safe_dependency_name("/abs") is False
        assert _is_safe_dependency_name("a\\b") is False

    def test_accepts_normal_names(self):
        assert _is_safe_dependency_name("numpy") is True
        assert _is_safe_dependency_name("@scope/pkg") is True
        assert _is_safe_dependency_name("a.b-c_d") is True
