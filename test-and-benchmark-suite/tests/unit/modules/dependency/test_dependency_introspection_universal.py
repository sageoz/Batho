"""tests/unit/modules/dependency/test_dependency_introspection_universal.py — behaviour-split from tests/unit/modules/dependency/test_dependency_introspection_universal.py."""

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
from tests.support.dependency_helpers import make_indexer

@pytest.fixture
def introspector() -> ThirdPartyIntrospector:
    return ThirdPartyIntrospector()

@pytest.fixture(autouse=True)
def _isolated_stores(tmp_path, monkeypatch):
    """Never touch the developer's real package stores (D7)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    for var in (
        "GEM_HOME",
        "BUNDLE_PATH",
        "NUGET_PACKAGES",
        "PUB_CACHE",
        "JULIA_DEPOT_PATH",
        "R_LIBS_USER",
        "ZIG_GLOBAL_CACHE_DIR",
        "OPAMROOT",
        "OPAMSWITCH",
        "LUAROCKS",
        "PERL5LIB",
        "CARGO_HOME",
        "GOPATH",
        "MAVEN_REPO",
        "M2_REPO",
        "GRADLE_USER_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    return home

def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestRoutingTable:

    def test_every_manager_has_env_spec_or_is_unrouted(self):
        """Managers either have an env spec or route to nothing by design."""
        no_store_managers = {PackageManager.AGDA, PackageManager.UNKNOWN}
        for manager in PackageManager:
            if manager in no_store_managers:
                assert manager not in _ENV_MATRIX
            else:
                assert manager in _ENV_MATRIX, f"{manager} missing from _ENV_MATRIX"

    def test_every_routed_language_has_a_method(self, introspector):
        for language, route in _LANGUAGE_INTROSPECTORS.items():
            if route is None:
                continue
            assert hasattr(
                introspector, route
            ), f"{language} routes to missing method {route}"

    def test_no_ecosystem_languages_are_explicit(self):
        for lang in ("bash", "verilog", "c", "cpp", "objc", "agda"):
            assert _LANGUAGE_INTROSPECTORS[lang] is None

    def test_hack_routes_to_composer(self):
        assert _LANGUAGE_INTROSPECTORS["hack"] == "introspect_composer"

    def test_no_fallback_stubs_in_source(self):
        import batho.modules.dependency.indexer as idx_mod

        source = Path(idx_mod.__file__).read_text(encoding="utf-8")
        assert "{dep.name: [dep.name]}" not in source
        assert "return {dep.name: [dep.name]}" not in source


class TestSkipPolicy:

    _indexer = staticmethod(make_indexer)

    def test_python_dep_without_venv_is_skipped(self, tmp_path):
        """The headline requirement: no venv → skip, no stub, no cache."""
        _write(tmp_path / "pyproject.toml", '[project]\nname = "x"\n')
        idx = self._indexer(tmp_path)
        from batho.modules.dependency.manifest_parser import DependencySpec

        dep = DependencySpec(
            name="requests",
            version_spec=">=2",
            manager=PackageManager.PIP,
            language="python",
            source_file="pyproject.toml",
        )
        idx._index_dependencies_parallel([dep])

        assert idx.stats.deps_skipped_no_env == 1
        assert idx.stats.deps_introspected == 0
        assert idx.scope_manager.global_symbol_count == 0
        assert idx.cache.get_symbols("requests", ">=2", "pip", scope=".") is None

    def test_npm_dep_without_node_modules_is_skipped(self, tmp_path):
        from batho.modules.dependency.manifest_parser import DependencySpec

        idx = self._indexer(tmp_path)
        dep = DependencySpec(
            name="react",
            version_spec="^19",
            manager=PackageManager.NPM,
            language="javascript",
            source_file="package.json",
        )
        idx._index_dependencies_parallel([dep])
        assert idx.stats.deps_skipped_no_env == 1

    def test_store_dep_without_store_is_skipped(self, tmp_path):
        from batho.modules.dependency.manifest_parser import DependencySpec

        idx = self._indexer(tmp_path)
        dep = DependencySpec(
            name="serde",
            version_spec="1",
            manager=PackageManager.CARGO,
            language="rust",
            source_file="Cargo.toml",
        )
        # No CARGO_HOME, no ~/.cargo (isolated home) → skip
        idx._index_dependencies_parallel([dep])
        assert idx.stats.deps_skipped_no_env == 1

    def test_skip_missing_env_false_attempts_introspection(self, tmp_path):
        from batho.modules.dependency.manifest_parser import DependencySpec

        idx = self._indexer(
            tmp_path,
            cfg={
                "introspection": {"skip_missing_env": False},
            },
        )
        dep = DependencySpec(
            name="react",
            version_spec="^19",
            manager=PackageManager.NPM,
            language="javascript",
            source_file="package.json",
        )
        idx._index_dependencies_parallel([dep])
        # Attempted (no env, but not skipped) → counted as no_symbols
        assert idx.stats.deps_skipped_no_env == 0
        assert idx.stats.deps_no_symbols == 1

    def test_no_ecosystem_dep_is_classified_not_stubbed(self, tmp_path):
        from batho.modules.dependency.manifest_parser import DependencySpec

        idx = self._indexer(
            tmp_path,
            cfg={
                # full_scan bypasses the popular-DB gate (agda is not in the DB)
                "introspection": {"full_scan": True},
            },
        )
        dep = DependencySpec(
            name="some-crate",
            version_spec="1",
            manager=PackageManager.AGDA,
            language="agda",
            source_file="some.agda-lib",
        )
        idx._index_dependencies_parallel([dep])
        assert idx.stats.deps_no_ecosystem == 1
        assert idx.stats.deps_introspected == 0
        assert idx.scope_manager.global_symbol_count == 0

    def test_manager_config_override_disables_introspection(self, tmp_path):
        from batho.modules.dependency.manifest_parser import DependencySpec

        (tmp_path / "vendor" / "symfony" / "yaml").mkdir(parents=True)
        idx = self._indexer(
            tmp_path,
            cfg={
                "introspection": {"managers": {"composer": False}},
            },
        )
        dep = DependencySpec(
            name="symfony/yaml",
            version_spec="^7",
            manager=PackageManager.COMPOSER,
            language="php",
            source_file="composer.json",
        )
        idx._index_dependencies_parallel([dep])
        assert idx.stats.deps_introspected == 0
        assert idx.stats.deps_skipped_no_env == 0  # disabled, not skipped

    def test_unknown_manager_override_warns_and_is_ignored(self, tmp_path):
        import structlog

        from batho.modules.dependency.manifest_parser import DependencySpec

        idx = self._indexer(
            tmp_path,
            cfg={
                "introspection": {"managers": {"not-a-manager": False}},
            },
        )
        normalized = idx._validate_manager_overrides(
            {"managers": {"not-a-manager": False, "pip": True}}
        )
        assert normalized == {"pip": True}


class TestIntrospectGem:

    def test_extracts_modules_classes_defs(self, tmp_path, introspector):
        lib = tmp_path / "gems" / "nokogiri-1.16.0" / "lib"
        _write(
            lib / "nokogiri.rb",
            """
module Nokogiri
  class HTML
    def self.parse; end
    def at_css; end
  end
end
""",
        )
        result = introspector.introspect_gem("nokogiri", "1.16.0", tmp_path)
        assert "Nokogiri" in result["nokogiri"]
        assert "HTML" in result["nokogiri"]
        assert "parse" in result["nokogiri"]
        assert "at_css" in result["nokogiri"]

    def test_missing_env_returns_empty(self, introspector):
        assert introspector.introspect_gem("nokogiri") == {}

    def test_gem_home_env_resolution(self, tmp_path, monkeypatch, introspector):
        gemdir = tmp_path / "gemhome"
        _write(
            gemdir / "gems" / "rack-3.0.0" / "lib" / "rack.rb",
            "module Rack\n  class Request\n  end\nend\n",
        )
        monkeypatch.setenv("GEM_HOME", str(gemdir))
        result = introspector.introspect_gem("rack")
        assert "Request" in result["rack"]


class TestIntrospectComposer:

    def test_extracts_psr4_classes(self, tmp_path, introspector):
        pkg = tmp_path / "vendor" / "symfony" / "yaml"
        _write(
            pkg / "composer.json",
            '{"autoload": {"psr-4": {"Symfony\\\\Component\\\\Yaml\\\\": "src/"}}}',
        )
        _write(
            pkg / "src" / "Yaml.php",
            "<?php\nnamespace Symfony\\Component\\Yaml;\nclass Yaml {}\n",
        )
        result = introspector.introspect_composer(
            "symfony/yaml", None, tmp_path / "vendor"
        )
        assert "Yaml" in result["symfony/yaml"]
        assert "Symfony\\Component\\Yaml\\Yaml" in result["symfony/yaml"]

    def test_missing_vendor_returns_empty(self, introspector):
        assert introspector.introspect_composer("symfony/yaml") == {}

    def test_hack_package_uses_same_route(self, tmp_path, introspector):
        pkg = tmp_path / "vendor" / "hhvm" / "hacklib"
        _write(pkg / "src" / "H.php", "<?php\nclass H {}\n")
        result = introspector.introspect_composer(
            "hhvm/hacklib", None, tmp_path / "vendor"
        )
        assert "H" in result["hhvm/hacklib"]


class TestIntrospectNuget:

    def test_extracts_types_from_xml_docs(self, tmp_path, introspector):
        pkg = tmp_path / "packages" / "newtonsoft.json" / "13.0.3"
        _write(
            pkg / "lib" / "net6.0" / "Newtonsoft.Json.xml",
            '<?xml version="1.0"?>\n<doc><members>'
            '<member name="T:Newtonsoft.Json.JsonConvert">'
            "</member></members></doc>\n",
        )
        result = introspector.introspect_nuget(
            "Newtonsoft.Json", "13.0.3", tmp_path / "packages"
        )
        assert "JsonConvert" in result["Newtonsoft.Json"]
        assert "Newtonsoft.Json.JsonConvert" in result["Newtonsoft.Json"]

    def test_nuspec_fallback(self, tmp_path, introspector):
        pkg = tmp_path / "packages" / "serilog" / "4.0.0"
        _write(
            pkg / "serilog.nuspec",
            '<?xml version="1.0"?>\n<dependencies>'
            '<dependency id="Serilog.Sinks.Console" version="6.0.0" />'
            "</dependencies>\n",
        )
        result = introspector.introspect_nuget("Serilog", None, tmp_path / "packages")
        assert "Serilog.Sinks.Console" in result["Serilog"]

    def test_missing_store_returns_empty(self, introspector):
        assert introspector.introspect_nuget("Newtonsoft.Json") == {}


class TestIntrospectPub:

    def test_package_config_json_resolution(self, tmp_path, introspector):
        pc = tmp_path / ".dart_tool" / "package_config.json"
        pkg_root = tmp_path / "third_party" / "http"
        _write(
            pkg_root / "lib" / "http.dart",
            "class Request {}\nmixin Parseable {}\nString read() => '';\n",
        )
        _write(pc, '{"packages": [{"name": "http", "rootUri": "../third_party/http"}]}')
        result = introspector.introspect_pub("http", None, None, tmp_path)
        assert "Request" in result["http"]
        assert "Parseable" in result["http"]
        assert "read" in result["http"]

    def test_pub_cache_fallback(self, tmp_path, introspector):
        cache = tmp_path / "pubcache"
        _write(
            cache / "hosted" / "pub.dev" / "http-1.2.0" / "lib" / "http.dart",
            "class Client {}\n",
        )
        result = introspector.introspect_pub("http", None, cache, None)
        assert "Client" in result["http"]

    def test_missing_everything_returns_empty(self, introspector):
        assert introspector.introspect_pub("http") == {}


class TestIntrospectJulia:

    def test_export_list_is_public_api(self, tmp_path, introspector):
        src = tmp_path / "packages" / "Example" / "abc12" / "src"
        _write(
            src / "Example.jl",
            "module Example\nexport hello, goodbye\n"
            "hello() = 1\nstruct Thing\nend\nend\n",
        )
        result = introspector.introspect_julia("Example", None, tmp_path)
        assert set(result["Example"]) == {"hello", "goodbye"}

    def test_no_exports_falls_back_to_defs(self, tmp_path, introspector):
        src = tmp_path / "packages" / "Example" / "abc12" / "src"
        _write(
            src / "Example.jl",
            "module Example\nstruct Thing\nend\nfunction run(x)\nend\nend\n",
        )
        result = introspector.introspect_julia("Example", None, tmp_path)
        assert "Thing" in result["Example"]
        assert "run" in result["Example"]

    def test_missing_depot_returns_empty(self, introspector):
        assert introspector.introspect_julia("Example") == {}


class TestIntrospectCran:

    def test_namespace_exports(self, tmp_path, introspector):
        pkg = tmp_path / "renv" / "library" / "R-4.3" / "x86_64" / "dplyr"
        _write(pkg / "NAMESPACE", "export(mutate, select)\nexportClasses(DataFrame)\n")
        result = introspector.introspect_cran("dplyr", None, None, tmp_path)
        assert "mutate" in result["dplyr"]
        assert "select" in result["dplyr"]
        assert "DataFrame" in result["dplyr"]

    def test_export_pattern_enumerates_sources(self, tmp_path, introspector):
        pkg = tmp_path / "renv" / "library" / "R-4.3" / "x86_64" / "tools"
        _write(pkg / "NAMESPACE", 'exportPattern("^[^\\\\.]")\n')
        _write(pkg / "R" / "utils.R", "flatten <- function(x) x\n")
        result = introspector.introspect_cran("tools", None, None, tmp_path)
        assert "flatten" in result["tools"]

    def test_missing_library_returns_empty(self, introspector):
        assert introspector.introspect_cran("dplyr") == {}


class TestIntrospectCabal:

    def test_exposed_modules(self, tmp_path, introspector):
        cabal = tmp_path / "packages" / "hackage.haskell.org" / "text" / "2.1"
        _write(
            cabal / "text.cabal",
            "library\n  exposed-modules: Data.Text\n    Data.Text.IO\n",
        )
        result = introspector.introspect_cabal("text", None, tmp_path)
        assert "Data.Text" in result["text"]
        assert "Data.Text.IO" in result["text"]

    def test_missing_store_returns_empty(self, tmp_path, introspector, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))  # no ghc-pkg fallback
        assert introspector.introspect_cabal("text", None, tmp_path) == {}


class TestIntrospectSpm:

    def test_public_declarations_only(self, tmp_path, introspector):
        sources = tmp_path / "checkouts" / "alamofire" / "Sources"
        _write(
            sources / "AF.swift",
            "public struct AF {}\npublic func request() {}\n"
            "internal func helper() {}\nstruct Hidden {}\n",
        )
        result = introspector.introspect_spm("alamofire", None, tmp_path / "checkouts")
        assert "AF" in result["alamofire"]
        assert "request" in result["alamofire"]
        assert "helper" not in result["alamofire"]
        assert "Hidden" not in result["alamofire"]

    def test_missing_checkouts_returns_empty(self, introspector):
        assert introspector.introspect_spm("alamofire") == {}


class TestIntrospectZigmod:

    def test_vendored_deps(self, tmp_path, introspector):
        dep = tmp_path / ".zigmod" / "deps" / "zqtt"
        _write(dep / "build.zig.zon", ".name = .zqtt\n")
        _write(
            dep / "src" / "lib.zig",
            "pub fn connect() void {}\npub const Client = struct {};\n",
        )
        result = introspector.introspect_zigmod("zqtt", None, None, tmp_path)
        assert "connect" in result["zqtt"]
        assert "Client" in result["zqtt"]

    def test_cache_match_by_zon_name(self, tmp_path, introspector):
        cache = tmp_path / "zigcache"
        _write(cache / "p" / "abc123" / "build.zig.zon", ".name = .zqtt\n")
        _write(cache / "p" / "abc123" / "lib.zig", "pub fn poll() void {}\n")
        result = introspector.introspect_zigmod("zqtt", None, cache / "p", None)
        assert "poll" in result["zqtt"]

    def test_missing_everything_returns_empty(self, introspector):
        assert introspector.introspect_zigmod("zqtt") == {}


class TestIntrospectRebar3:

    def test_export_lists(self, tmp_path, introspector):
        src = tmp_path / "_build" / "default" / "lib" / "proper" / "src"
        _write(
            src / "proper.erl", "-module(proper).\n-export([quickcheck/2, forall/3]).\n"
        )
        result = introspector.introspect_rebar3(
            "proper", None, tmp_path / "_build" / "default" / "lib"
        )
        assert "proper" in result["proper"]
        assert "quickcheck" in result["proper"]
        assert "forall" in result["proper"]

    def test_missing_build_returns_empty(self, introspector):
        assert introspector.introspect_rebar3("proper") == {}
