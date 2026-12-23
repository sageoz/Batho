"""Full-repo dependency-introspection self-test (integration weight).

Runs the real dependency gate against this repo's own manifests with
``full_scan: true`` — real ``.venv`` introspection across the whole repo,
which takes seconds and belongs to the integration type (120 s budget).
"""

from __future__ import annotations

import pytest

from tests.support.paths import REPO_ROOT

from batho.modules.extraction.scope_manager import ScopeManager


def _accounted_total(stats) -> int:
    return (
        stats.deps_cached
        + stats.deps_gate_dropped
        + stats.deps_manager_disabled
        + stats.deps_no_ecosystem
        + stats.deps_skipped_no_env
        + stats.deps_introspected
        + stats.deps_no_symbols
    )


class TestFullScanSelfTest:
    """Full-repo integration: run the real gate against this repo's manifests.

    The modern form of the old T2 acceptance — with full_scan: true every
    unique declared dep reaches an outcome (attempted, classified, or
    skipped); gate drops must be zero. Environment-independent: deps whose
    env exists introspect for real, the rest land in skipped_no_env —
    either way every dep is accounted and nothing is gate-dropped.
    """

    @pytest.mark.timeout(120)  # CI: real .venv introspection on cold imports
    def test_repo_full_scan_attempts_all_declared(self):
        import tempfile

        from batho.core.config import get_config_with_root
        from batho.modules.dependency import ManifestParser, build_dependency_index

        root = REPO_ROOT
        cfg = dict(get_config_with_root(root).get("dependency", {}))
        cfg.setdefault("introspection", {})["full_scan"] = True
        manifests = ManifestParser().parse_manifests(root)
        unique = {(d.manager.value, d.name, d.version_spec) for d in manifests}

        with tempfile.TemporaryDirectory() as td:
            stats = build_dependency_index(
                root=root,
                scope_manager=ScopeManager(),
                cfg=cfg,
                cache_dir=td,
            )
        assert stats.deps_unique == len(unique) > 0
        assert stats.deps_gate_dropped == 0
        assert stats.deps_manager_disabled == 0
        assert _accounted_total(stats) == stats.deps_unique
