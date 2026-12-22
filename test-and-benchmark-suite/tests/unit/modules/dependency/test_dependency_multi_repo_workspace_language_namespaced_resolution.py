"""tests/unit/modules/dependency/test_dependency_multi_repo_workspace_language_namespaced_resolution.py — behaviour-split from tests/unit/modules/dependency/test_dependency_multi_repo_workspace.py."""

import json

from pathlib import Path

import pytest

from batho.core.schemas import PackageManager

from batho.modules.dependency.indexer import (
    DependencyIndexer,
    build_workspace_manifest_rows,
)

from batho.modules.dependency.manifest_parser import DependencySpec, ManifestParser

from batho.modules.dependency.resolution_cache import ResolutionCache

from batho.modules.extraction.scope_manager import ScopeManager
from tests.unit.modules.dependency.test_dependency_language_manifest_coverage import _write
from tests.unit.modules.dependency.test_dependency_multi_repo_workspace import _dep
from tests.unit.modules.dependency.test_dependency_multi_repo_workspace import _indexer
from tests.unit.modules.dependency.test_dependency_multi_repo_workspace import _package_json
from tests.unit.modules.dependency.test_dependency_multi_repo_workspace import _pyproject






class TestLanguageNamespacedResolution:

    def _sm(self):
        from batho.modules.extraction.scope_manager import ScopeManager

        sm = ScopeManager()
        sm.add_external_symbol("os", "batho stdlib python python os/", "module")
        sm.add_external_symbol("python:os", "batho stdlib python python os/", "module")
        sm.add_external_symbol("javascript:os", "batho npm nodejs 20.x os/", "module")
        return sm

    def test_hint_selects_language(self):
        sm = self._sm()
        assert sm.resolve_symbol("os", "python").symbol_id.endswith("python os/")
        assert sm.resolve_symbol("os", "javascript").symbol_id.endswith(
            "nodejs 20.x os/"
        )

    def test_sibling_language_fallback(self):
        sm = self._sm()
        assert sm.resolve_symbol("os", "typescript").symbol_id.endswith(
            "nodejs 20.x os/"
        )

    def test_unhinted_uses_flat(self):
        sm = self._sm()
        assert sm.resolve_symbol("os").symbol_id.endswith("python os/")

    def test_strict_and_dotpath_thread_hint(self):
        sm = self._sm()
        sm.add_external_symbol(
            "os.getcwd", "batho stdlib python python os/getcwd().", "function"
        )
        sm.add_external_symbol(
            "python:os.getcwd", "batho stdlib python python os/getcwd().", "function"
        )
        assert sm.resolve_symbol_strict("os.getcwd", "python") is not None
        assert sm.resolve_symbol_dotpath("os.getcwd", "python").symbol_id.endswith(
            "os/getcwd()."
        )

    def test_failed_lookup_keyed_by_hint(self):
        from batho.modules.extraction.scope_manager import ScopeManager

        sm = ScopeManager()
        assert sm.resolve_symbol_strict("ghost", "python") is None
        # flat lookup for the same name must not be poisoned by the hint miss
        sm.add_external_symbol("ghost", "batho pip x 1 x/", "module")
        assert sm.resolve_symbol_strict("ghost") is not None


class TestConfigOverrides:
    """T6: project.package override + workspace.manifest_dirs allow/deny."""

    def test_project_package_override_wins(self, tmp_path):
        _write(tmp_path / "package.json", _package_json("nested", "9.9"))
        config = {
            "project": {
                "package": {"manager": "pip", "name": "overridden", "version": "3.0.0"}
            }
        }
        meta = ManifestParser.detect_project_metadata(tmp_path, config=config)
        assert (meta.manager, meta.name, meta.version) == (
            PackageManager.PIP,
            "overridden",
            "3.0.0",
        )

    def test_override_replaces_root_dir_in_map(self, tmp_path):
        from batho.modules.dependency import manifest_parser as mp

        _write(tmp_path / "pyproject.toml", _pyproject("auto"))
        _write(tmp_path / "sub" / "package.json", _package_json("sub"))
        config = {
            "project": {
                "package": {"manager": "cargo", "name": "forced", "version": "2.0"}
            }
        }
        packages = mp.ManifestParser.detect_workspace_packages(tmp_path, config=config)
        assert packages["."][0].name == "forced"
        assert packages["."][0].manager.value == "cargo"
        assert packages["sub"][0].name == "sub"

    def test_no_config_means_auto_detection(self, tmp_path):
        from batho.modules.dependency import manifest_parser as mp

        _write(tmp_path / "pyproject.toml", _pyproject("auto"))
        meta = mp.ManifestParser.detect_project_metadata(tmp_path, config={})
        assert meta.name == "auto"

    def test_manifest_dirs_deny_excludes_tree(self, tmp_path):
        from batho.modules.dependency import manifest_parser as mp

        _write(tmp_path / "pyproject.toml", _pyproject("root"))
        _write(tmp_path / "docs-site" / "package.json", _package_json("docs"))
        config = {"workspace": {"manifest_dirs": {"deny": ["docs-site"]}}}
        found = mp.ManifestParser.find_manifests(
            tmp_path, "package.json", config=config
        )
        assert found == []
        # root manifest unaffected by the deny rule
        assert (
            mp.ManifestParser.detect_project_metadata(tmp_path, config=config).name
            == "root"
        )

    def test_manifest_dirs_allowlist(self, tmp_path):
        from batho.modules.dependency import manifest_parser as mp

        _write(tmp_path / "other" / "package.json", _package_json("other"))
        _write(tmp_path / "keep" / "package.json", _package_json("kept"))
        config = {"workspace": {"manifest_dirs": ["sub"]}}
        # allowlist excludes both root and docs-site manifests
        assert (
            mp.ManifestParser.find_manifests(tmp_path, "package.json", config=config)
            == []
        )
