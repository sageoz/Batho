"""Plugin-pack-hygiene guardrail (T-C).

Generated plugins (``bsg.generated: true``) are per-repo calibrate output:
they are legitimate ONLY in ``rules.custom_rules_dir``. Packaged packs
(core/external) are product surface and must never ship them — the pack
loader rejects them with a loud warning instead of silently cataloging.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin.rule_engine import (
    _discover_packaged_plugins,
    _packaged_plugin_is_generated,
    load_effective_rules,
)


def _write_plugin(directory: Path, filename: str, plugin_id: str, generated: bool) -> Path:
    path = directory / filename
    generated_block = (
        "        bsg.generated: true\n"
        "        bsg.gen.reason: \"per-repo calibration\"\n"
        if generated
        else ""
    )
    path.write_text(
        f"""schema_version: bsg-plugin.v2
plugin_id: {plugin_id}
name: Test {plugin_id}
version: 1.0.0
enabled: true
rules:
  - rule_id: {plugin_id}-rule
    name: {plugin_id}-rule
    description: Fixture rule
    severity: warning
    priority: 10
    enabled: true
    matchers:
      file_patterns:
        - "**/{plugin_id}.txt"
    actions:
      metadata:
{generated_block}        bsg.test.{plugin_id}: true
""",
        encoding="utf-8",
    )
    return path


class TestPackagedGeneratedGuardrail:
    def test_helper_detects_generated_marker(self, tmp_path: Path):
        generated = _write_plugin(tmp_path, "gen.yaml", "gen_x", generated=True)
        clean = _write_plugin(tmp_path, "clean.yaml", "clean_x", generated=False)
        assert _packaged_plugin_is_generated(generated)
        assert not _packaged_plugin_is_generated(clean)

    def test_packaged_generated_plugin_rejected(self, tmp_path: Path, monkeypatch):
        """A generated plugin in a packaged pack is excluded from the catalog
        with a loud warning — never silently cataloged."""
        import structlog

        sdk_core = tmp_path / "core"
        sdk_core.mkdir()
        _write_plugin(sdk_core, "clean_product.yaml", "clean_product", generated=False)
        _write_plugin(sdk_core, "leaked_generated.yaml", "leaked_gen", generated=True)
        monkeypatch.setattr(
            "batho_plugin.rule_engine._sdk_core_dir", lambda: sdk_core
        )

        with structlog.testing.capture_logs() as logs:
            catalog = _discover_packaged_plugins(external_cfg={"enabled": False})

        assert "clean_product" in catalog
        assert "leaked_gen" not in catalog
        assert any(
            e.get("event") == "packaged_generated_plugin_rejected" for e in logs
        )

    def test_custom_dir_generated_plugin_accepted(self, tmp_path: Path):
        """The custom rules dir is the legitimate home — generated plugins
        load there with custom_dir attribution."""
        plugin_dir = tmp_path / "plugins"
        plugin_dir.mkdir()
        _write_plugin(plugin_dir, "gen_domain.yaml", "gen_domain", generated=True)

        rules, stats = load_effective_rules(
            rules_config={
                "enabled": True,
                "auto_load_all_plugins": False,
                "builtin_plugins": [],
                "custom_rules_dir": str(plugin_dir),
            },
            root_path=tmp_path,
        )

        rule_ids = {r.rule_id for r in rules}
        assert "gen_domain-rule" in rule_ids
        assert any("custom_dir:gen_domain.yaml" in r.plugin for r in rules)
        assert stats["errors"] == []

    def test_packaged_clean_plugins_unaffected(self, tmp_path: Path, monkeypatch):
        """The guardrail only touches generated content — clean packaged
        plugins catalog exactly as before."""
        sdk_core = tmp_path / "core"
        sdk_core.mkdir()
        _write_plugin(sdk_core, "a.yaml", "prod_a", generated=False)
        _write_plugin(sdk_core, "b.yaml", "prod_b", generated=False)
        monkeypatch.setattr(
            "batho_plugin.rule_engine._sdk_core_dir", lambda: sdk_core
        )

        catalog = _discover_packaged_plugins(external_cfg={"enabled": False})

        assert set(catalog) == {"a", "b"}


class TestPackagedGeneratedYamlParsing:
    """3666db14336c: the guardrail parses YAML (strict ``is True`` on the
    parsed boolean) instead of text-scanning lines."""

    def _write(self, tmp_path: Path, body: str) -> Path:
        path = tmp_path / "candidate.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    def test_yaml_boolean_variants_detected(self, tmp_path: Path):
        """``yes``/``on`` parse to True — the old substring scan missed
        variants without the literal 'true'."""
        yes = self._write(
            tmp_path, "rules:\n  - actions:\n      metadata:\n        bsg.generated: yes\n"
        )
        assert _packaged_plugin_is_generated(yes)
        on = self._write(
            tmp_path, "rules:\n  - actions:\n      metadata:\n        bsg.generated: on\n"
        )
        assert _packaged_plugin_is_generated(on)

    def test_integer_one_is_not_generated(self, tmp_path: Path):
        """Strict ``is True`` identity: YAML ``1`` parses to int, not bool."""
        path = self._write(
            tmp_path, "rules:\n  - actions:\n      metadata:\n        bsg.generated: 1\n"
        )
        assert not _packaged_plugin_is_generated(path)

    def test_space_before_colon_detected(self, tmp_path: Path):
        path = self._write(
            tmp_path, "rules:\n  - actions:\n      metadata:\n        bsg.generated : true\n"
        )
        assert _packaged_plugin_is_generated(path)

    def test_quoted_key_detected(self, tmp_path: Path):
        path = self._write(
            tmp_path, "rules:\n  - actions:\n      metadata:\n        'bsg.generated': true\n"
        )
        assert _packaged_plugin_is_generated(path)

    def test_comment_containing_true_is_not_generated(self, tmp_path: Path):
        """The old scan false-positived on ``false # no longer true``."""
        path = self._write(
            tmp_path,
            "rules:\n  - actions:\n      metadata:\n"
            "        bsg.generated: false # no longer true\n",
        )
        assert not _packaged_plugin_is_generated(path)

    def test_top_level_plugin_metadata_detected(self, tmp_path: Path):
        path = self._write(
            tmp_path, "metadata:\n  bsg.generated: true\nrules: []\n"
        )
        assert _packaged_plugin_is_generated(path)

    def test_unparseable_file_fails_closed(self, tmp_path: Path):
        """Unreadable/unparseable → treated as generated (rejected loudly),
        never silently cataloged."""
        from structlog.testing import capture_logs

        path = self._write(tmp_path, "rules: [unclosed\n  - {broken\n")
        with capture_logs() as logs:
            assert _packaged_plugin_is_generated(path)
        assert any(
            e.get("event") == "packaged_plugin_unreadable" for e in logs
        )

    def test_missing_file_fails_closed(self, tmp_path: Path):
        assert _packaged_plugin_is_generated(tmp_path / "nonexistent.yaml")
