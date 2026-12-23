"""tests/integration/modules/extraction/test_extraction_package_roots_alias_candidates.py — behaviour-split from tests/integration/modules/extraction/test_extraction_package_roots.py."""

from pathlib import Path

import pytest

from batho.modules.extraction import package_roots

from batho.modules.extraction.package_roots import (
    alias_candidates,
    build_module_suffix_index,
    derived_module_variants,
    manifest_roots_and_aliases,
    marker_chain_parts,
    reset_caches,
)
from tests.integration.modules.extraction.test_extraction_package_roots import _fresh_caches
from tests.integration.modules.extraction.test_extraction_package_roots import _mkpkg



class _FakeInfo:
    def __init__(self, key, symbol_type="MODULE", external=False):
        self.symbol_id = key
        self.symbol_type = symbol_type
        self.is_external = external

class _FakeScope:
    def __init__(self, entries):
        self._entries = entries

    def iter_global_symbols(self):
        return iter(self._entries)

class TestAliasCandidates:
    def test_wildcard_rewrite(self):
        out = alias_candidates("@/components/x.Button", [("@/", "src/")])
        assert "src.components.x.Button" in out

    def test_exact_alias(self):
        out = alias_candidates("~/lib.util.f", [("~/lib", "src/lib")])
        assert "src.lib.util.f" in out

    def test_no_match_passthrough(self):
        out = alias_candidates("app.x.Y", [("@/", "src/")])
        assert out == ["app.x.Y"]

    def test_exact_alias_segment_boundary(self):
        """Exact key `app` must not rewrite `apple.x` — prefix alone is not
        a match; only a full name or a `.`/`/` boundary counts."""
        pairs = [("app", "src/app")]
        assert alias_candidates("apple.x.Y", pairs) == ["apple.x.Y"]
        assert "src.app.x.Y" in alias_candidates("app.x.Y", pairs)
        assert "src.app.x.Y" in alias_candidates("app/x/Y", pairs)
        assert "src.app" in alias_candidates("app", pairs)

    def test_go_module_alias_boundary(self):
        """Dotted go-module pair still rewrites on a segment boundary."""
        pairs = [("github.com.acme.svc", "svc")]
        assert "svc.foo.Bar" in alias_candidates("github.com.acme.svc.foo.Bar", pairs)
        assert alias_candidates("github.com.acme.svcx.foo", pairs) == [
            "github.com.acme.svcx.foo"
        ]

    def test_wildcard_verbatim_append_unchanged(self):
        """Wildcard pairs (sub ends with "/") keep verbatim-append semantics
        — `app*` legitimately matches `apple`."""
        out = alias_candidates("apple.x", [("app", "src/")])
        assert "src.le.x" in out

    def test_root_manifest_alias_no_leading_dot(self):
        """A root-level manifest pair (sub == "") must produce a rooted
        candidate, not a leading-dot name whose empty first segment can
        never match the suffix index."""
        pairs = [("github.com.acme.svc", "")]
        out = alias_candidates("github.com.acme.svc.pkg.foo.Bar", pairs)
        assert "pkg.foo.Bar" in out
        assert not any(c.startswith(".") or not c for c in out)
        # Exact module match rewrites to nothing — emit no empty candidate.
        assert alias_candidates("github.com.acme.svc", pairs) == ["github.com.acme.svc"]


class TestCacheResetOrdering:
    """EXT-04: package-root evidence caches are process-wide and must be
    reset BEFORE build_graph's results loop consumes them — pre-fix the
    reset ran inside _register_project_symbols, after first consumers."""

    def test_reset_runs_before_first_evidence_read(self, tmp_path: Path):
        import batho.modules.graph.builder.codegraph as cg
        from batho.orchestrator.build import BuildOptions, run_build

        root = tmp_path / "repo"
        _mkpkg(root, "outer/pkg/mod.py", "def func():\n    return 1\n")

        events: list[str] = []
        real_reset = package_roots.reset_caches
        real_marker = package_roots._dir_has_marker
        real_variants = package_roots.derived_module_variants

        def spy_reset():
            events.append("reset")
            return real_reset()

        def spy_marker(d):
            events.append("marker")
            return real_marker(d)

        def spy_variants(r, parts):
            events.append("variants")
            return real_variants(r, parts)

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(cg, "reset_package_root_caches", spy_reset)
        monkeypatch.setattr(package_roots, "_dir_has_marker", spy_marker)
        monkeypatch.setattr(package_roots, "derived_module_variants", spy_variants)
        try:
            assert run_build(BuildOptions(root=root, force_full=True)).success
        finally:
            monkeypatch.undo()

        assert "reset" in events, "build_graph never reset the caches"
        first_reset = events.index("reset")
        consumers = [i for i, e in enumerate(events) if e in ("marker", "variants")]
        assert consumers, "no evidence consumer observed"
        assert first_reset < min(
            consumers
        ), f"evidence consumed before reset: {events[:12]}"

    def test_config_roots_do_not_leak_across_roots(self, tmp_path: Path):
        """Root A's `indexer.package_roots` must not shape root B's module
        registrations — the configured_roots() read must be config-derived
        per call, never process-global (EXT-12)."""
        from batho.modules.storage.arrow_bundle.reader import (
            BathoBundleReader,
        )
        from batho.orchestrator.build import BuildOptions, run_build

        root_a = tmp_path / "a"
        _mkpkg(root_a, "outer/a1.py", "def one():\n    return 1\n")
        (root_a / "batho.yaml").write_text(
            "indexer:\n  package_roots:\n    - outer\n", encoding="utf-8"
        )
        assert run_build(BuildOptions(root=root_a, force_full=True)).success

        # B: two same-stem modules make the bare `x` suffix ambiguous —
        # if A's ("outer",) root leaked, `x.thing` would falsely resolve to
        # outer.x.thing via the registered `x` variant.
        root_b = tmp_path / "b"
        _mkpkg(root_b, "outer/x.py", "def thing():\n    return 1\n")
        _mkpkg(root_b, "other/x.py", "def other_thing():\n    return 2\n")
        _mkpkg(root_b, "user.py", "import x\n\ndef use():\n    return x.thing()\n")
        assert run_build(BuildOptions(root=root_b, force_full=True)).success

        reader = BathoBundleReader(root_b / ".batho" / "artifact")
        unresolved = [
            r["target_id"]
            for r in reader._get_table("rels_views").to_pylist()
            if str(r["target_id"]).startswith("unresolved:")
        ]
        assert any("x.thing" in t for t in unresolved), (
            "x.thing should stay unresolved (ambiguous `x` module); "
            "a leaked configured root resolved it to outer.x.thing"
        )
