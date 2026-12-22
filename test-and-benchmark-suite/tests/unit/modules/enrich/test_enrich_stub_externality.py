"""Regression tests: target-shape stub externality classification (VB-4).

The pre-fix classifier scanned the IMPORTER scope embedded in the stub id
for dependency-manager tokens — a context every packaged repo's internal
references carry — so 100% of real stubs classified external and the
`hidden` anti-gaming axis could never fire. The classifier is now
target-shape based with population-derived first-party segments.
"""

from __future__ import annotations

from batho.modules.enrich.gap_report import (
    first_party_segments_from_files,
    stub_target_is_external,
)

FIRST_PARTY = frozenset({"myapp", "plugin_api", "tests", "src"})


class TestFirstPartyDerivation:
    def test_top_level_dirs_are_namespaces(self) -> None:
        segs = first_party_segments_from_files(["myapp/cli/main.py", "myapp/utils/x.py"])
        assert "myapp" in segs

    def test_container_dir_second_level_included(self) -> None:
        segs = first_party_segments_from_files(["sdk/plugin_api/engine.py"])
        assert "sdk" in segs
        assert "plugin_api" in segs

    def test_non_container_second_level_excluded(self) -> None:
        segs = first_party_segments_from_files(["myapp/cli/main.py"])
        assert "cli" not in segs

    def test_top_level_module_file_contributes_stem(self) -> None:
        segs = first_party_segments_from_files(["myapp_cli.py"])
        assert "myapp_cli" in segs
        assert "myapp_cli.py" not in segs

    def test_hidden_paths_skipped(self) -> None:
        segs = first_party_segments_from_files([".github/workflows/ci.yml"])
        assert ".github" not in segs

    def test_empty_and_blank_paths_safe(self) -> None:
        assert first_party_segments_from_files([]) == frozenset()
        assert first_party_segments_from_files(["", None, "  "]) == frozenset()

    def test_deterministic_regardless_of_order(self) -> None:
        a = first_party_segments_from_files(["b/y.py", "a/x.py", "sdk/c/z.py"])
        b = first_party_segments_from_files(["sdk/c/z.py", "a/x.py", "b/y.py"])
        assert a == b


class TestStubTargetExternality:
    def test_dotted_first_party_is_internal(self) -> None:
        assert not stub_target_is_external("myapp.cli.main", FIRST_PARTY)
        assert not stub_target_is_external("plugin_api.engine.Rule", FIRST_PARTY)
        assert not stub_target_is_external("tests.conftest.fixture", FIRST_PARTY)

    def test_receiver_shapes_always_internal(self) -> None:
        for target in ("self._build", "this.handle", "super.run"):
            assert not stub_target_is_external(target, FIRST_PARTY)
            assert not stub_target_is_external(target, frozenset())

    def test_relative_imports_always_internal(self) -> None:
        assert not stub_target_is_external(".sibling", FIRST_PARTY)
        assert not stub_target_is_external("..parent.mod", FIRST_PARTY)

    def test_dotted_external_namespaces(self) -> None:
        assert stub_target_is_external("pathlib.Path", FIRST_PARTY)
        assert stub_target_is_external("org.slf4j.LoggerFactory", FIRST_PARTY)
        assert stub_target_is_external("com.google.common.collect", FIRST_PARTY)

    def test_package_manager_shaped_bare_names_external(self) -> None:
        assert stub_target_is_external("prism-react-renderer", FIRST_PARTY)
        assert stub_target_is_external("@docusaurus/types", FIRST_PARTY)

    def test_bare_simple_names_conservative_internal(self) -> None:
        # Ambiguous bare names classify INTERNAL — VB-4 under-credit direction.
        assert not stub_target_is_external("_build_parser", FIRST_PARTY)
        assert not stub_target_is_external("sorted", FIRST_PARTY)

    def test_empty_target_internal(self) -> None:
        assert not stub_target_is_external("", FIRST_PARTY)
        assert not stub_target_is_external(None, FIRST_PARTY)

    def test_case_insensitive_first_party_match(self) -> None:
        assert not stub_target_is_external("MyApp.cli.main", FIRST_PARTY)

    def test_empty_first_party_falls_back_to_shape_only(self) -> None:
        # No derivation available: dotted still external, receivers internal.
        assert stub_target_is_external("pathlib.Path", frozenset())
        assert not stub_target_is_external("self.x", frozenset())


class TestPackagedRepoRegression:
    """The exact failure mode of the pre-fix classifier: internal targets in
    a packaged repo must classify internal even though the stub id's
    importer scope carries the repo's own package-manager token."""

    def test_first_party_target_in_packaged_repo(self) -> None:
        fp = first_party_segments_from_files(["myapp/cli/main.py", "myapp/utils/io.py"])
        # importer scope `myapp pip myapp 2.1.0` must be irrelevant —
        # only the target shape decides.
        assert not stub_target_is_external("myapp.cli.main", fp)
        assert stub_target_is_external("requests.sessions", fp)
