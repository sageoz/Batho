"""ARCH-DEP-004 ordering regression tests.

Manifest discovery and dependency-introspection registration must be
independent of filesystem rglob order and thread completion order; genuine
flat-key collisions use a deterministic tie-break with a debug log.
"""

from __future__ import annotations

from pathlib import Path

import structlog.testing

from batho.core.schemas import PackageManager
from batho.modules.dependency import indexer as indexer_mod
from batho.modules.dependency.indexer import DependencyIndexer
from batho.modules.dependency.manifest_parser import DependencySpec, ManifestParser
from batho.modules.extraction.scope_manager import ScopeManager


def test_arch_dep_004_find_manifests_sorted_independent_of_rglob_order(
    tmp_path: Path, monkeypatch
) -> None:
    for rel in (
        "pyproject.toml",
        "b/pyproject.toml",
        "a/pyproject.toml",
        "a/nested/pyproject.toml",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('[project]\nname="x"\n', encoding="utf-8")

    real_rglob = Path.rglob
    orders: dict[str, list[str]] = {}
    for label, reverse in (("forward", False), ("reversed", True)):
        def _fake_rglob(self, pattern, _reverse=reverse):
            entries = list(real_rglob(self, pattern))
            if _reverse:
                entries.reverse()
            return iter(entries)

        monkeypatch.setattr(Path, "rglob", _fake_rglob)
        found = ManifestParser._find_manifests(tmp_path, "pyproject.toml")
        orders[label] = [p.relative_to(tmp_path).as_posix() for p in found]

    assert orders["forward"] == orders["reversed"]
    assert orders["forward"] == [
        "pyproject.toml",
        "a/pyproject.toml",
        "b/pyproject.toml",
        "a/nested/pyproject.toml",
    ]


def _run_introspection(
    tmp_path: Path,
    order_reversed: bool,
    monkeypatch,
) -> tuple[str | None, list[dict]]:
    root = tmp_path / ("reversed" if order_reversed else "forward")
    (root / ".venv").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["alpha","zeta"]\n',
        encoding="utf-8",
    )
    deps = [
        DependencySpec(
            name="alpha",
            version_spec=">=1",
            manager=PackageManager.PIP,
            language="python",
            source_file=str(root / "pyproject.toml"),
        ),
        DependencySpec(
            name="zeta",
            version_spec=">=1",
            manager=PackageManager.PIP,
            language="python",
            source_file=str(root / "pyproject.toml"),
        ),
    ]
    scope_manager = ScopeManager()
    indexer = DependencyIndexer(
        root,
        scope_manager,
        cfg={"introspection": {"full_scan": True}, "stdlib": {"enabled": False}},
    )
    indexer._introspect_dep = lambda dep, env_path: {"shared": ["Thing"]}

    real_as_completed = indexer_mod.as_completed

    def _as_completed(futures):
        futures_list = list(futures)
        if order_reversed:
            futures_list.reverse()
        return real_as_completed(futures_list)

    monkeypatch.setattr(indexer_mod, "as_completed", _as_completed)
    with structlog.testing.capture_logs() as logs:
        indexer._index_dependencies_parallel(deps)
    info = scope_manager.resolve_symbol("shared.Thing")
    return (info.symbol_id if info else None), logs


def test_arch_dep_004_introspection_registration_independent_of_completion_order(
    tmp_path: Path, monkeypatch
) -> None:
    winner_forward, logs_forward = _run_introspection(tmp_path, False, monkeypatch)
    winner_reversed, logs_reversed = _run_introspection(tmp_path, True, monkeypatch)

    assert winner_forward == winner_reversed
    assert winner_forward == "batho pip zeta >=1 shared/Thing()."
    for logs in (logs_forward, logs_reversed):
        collisions = [
            entry
            for entry in logs
            if entry.get("event") == "flat_symbol_key_collision"
        ]
        assert collisions
        assert all(
            entry.get("winner_symbol_id") == "batho pip zeta >=1 shared/Thing()."
            or entry.get("key") == "shared"
            for entry in collisions
        )
