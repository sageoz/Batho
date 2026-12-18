"""tests/sdk/test_effective_plugins_dir.py — legacy fallback resolution parity.

Findings 9c98e926dfbf / f28ebecae5db: every spelling of the default
``batho-plugins`` dir (trailing slash, ``./``, ``/.``, absolute) shares the
legacy ``.batho/plugins`` fallback — the gate compares RESOLVED paths, not
raw strings — and `batho plugins validate` resolves the effective plugins
dir through the same centralized helper as runtime rule loading.

(The task brief suggested placing the trailing-slash regression next to
``test_legacy_dot_batho_plugins_fallback`` in
tests/modules/compression/test_custom_rules_dir.py; that file is owned by
another task, so the cases live here instead.)
"""

from __future__ import annotations

from pathlib import Path

import pytest

from batho_plugin.rule_engine import (
    _effective_custom_rules_dir,
    effective_rules_config,
    load_effective_rules,
)

_DEFAULT_SPELLINGS = (
    "batho-plugins",
    "./batho-plugins",
    "batho-plugins/",
    "batho-plugins/.",
)

_PLUGIN_YAML = """schema_version: bsg-plugin.v2
plugin_id: legacy
name: legacy
version: 1.0.0
enabled: true
rules:
  - rule_id: test-legacy-rule
    name: test-legacy-rule
    description: legacy fallback fixture
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/*.py"]
    actions:
      metadata:
        bsg.legacy: true
"""


def _seed_legacy_only(root: Path) -> Path:
    """Only the legacy `.batho/plugins` home exists, with one plugin."""
    legacy = root / ".batho" / "plugins"
    legacy.mkdir(parents=True)
    (legacy / "legacy.yaml").write_text(_PLUGIN_YAML, encoding="utf-8")
    return legacy.resolve()


@pytest.mark.parametrize("spelling", _DEFAULT_SPELLINGS)
def test_default_spelling_shares_legacy_fallback(tmp_path: Path, spelling: str):
    legacy = _seed_legacy_only(tmp_path)
    assert _effective_custom_rules_dir(spelling, tmp_path) == legacy


def test_absolute_default_spelling_shares_legacy_fallback(tmp_path: Path):
    legacy = _seed_legacy_only(tmp_path)
    absolute = str(tmp_path / "batho-plugins")
    assert _effective_custom_rules_dir(absolute, tmp_path) == legacy


def test_nondefault_dir_never_falls_back(tmp_path: Path):
    _seed_legacy_only(tmp_path)
    effective = _effective_custom_rules_dir("custom-plugins", tmp_path)
    assert effective == (tmp_path / "custom-plugins").resolve()


def test_default_present_no_fallback(tmp_path: Path):
    """When the real default dir exists it wins; legacy is ignored."""
    legacy = _seed_legacy_only(tmp_path)
    default = tmp_path / "batho-plugins"
    default.mkdir()
    effective = _effective_custom_rules_dir("batho-plugins", tmp_path)
    assert effective == default.resolve()
    assert effective != legacy


def test_runtime_loads_legacy_via_trailing_slash_spelling(tmp_path: Path):
    """End-to-end: the trailing-slash spelling no longer silently drops
    legacy `.batho/plugins` rules at load time."""
    _seed_legacy_only(tmp_path)
    rules, stats = load_effective_rules(
        rules_config=effective_rules_config(
            {"rules": {"enabled": True, "custom_rules_dir": "batho-plugins/"}}
        ),
        root_path=tmp_path,
        quiet=True,
    )
    assert "test-legacy-rule" in {r.rule_id for r in rules}
    assert stats["custom_dir_files"] == 1
    assert stats["errors"] == []


def test_validate_default_plugins_dir_parity(tmp_path: Path):
    """f28ebecae5db: `batho plugins validate` (no PATH) observes the same
    effective set as runtime — only `.batho/plugins/legacy.yaml` present →
    validate's default dir resolves there instead of erroring 'no plugin
    files'."""
    from batho.cli.plugins import _default_plugins_dir

    legacy = _seed_legacy_only(tmp_path)
    assert _default_plugins_dir(tmp_path) == legacy


def test_agent_default_falls_back_to_interim_home(tmp_path: Path):
    """The current default (`.batho/agent/plugins`) is absent → the 2.0.x
    home `batho-plugins/` is honored before the legacy dir."""
    interim = tmp_path / "batho-plugins"
    interim.mkdir()
    (interim / "interim.yaml").write_text(_PLUGIN_YAML, encoding="utf-8")
    effective = _effective_custom_rules_dir(".batho/agent/plugins", tmp_path)
    assert effective == interim.resolve()


def test_agent_default_falls_back_to_legacy_home(tmp_path: Path):
    """Neither the agent-layer default nor `batho-plugins/` exists → the
    legacy `.batho/plugins` home is honored."""
    legacy = _seed_legacy_only(tmp_path)
    effective = _effective_custom_rules_dir(".batho/agent/plugins", tmp_path)
    assert effective == legacy


def test_agent_default_present_no_fallback(tmp_path: Path):
    """When the agent-layer default exists it wins; older homes are ignored."""
    legacy = _seed_legacy_only(tmp_path)
    agent = tmp_path / ".batho" / "agent" / "plugins"
    agent.mkdir(parents=True)
    effective = _effective_custom_rules_dir(".batho/agent/plugins", tmp_path)
    assert effective == agent.resolve()
    assert effective != legacy


def test_null_custom_rules_dir_loads_agent_home(tmp_path):
    """Unset/null `custom_rules_dir` → the agent-layer plugins dir,
    derived dynamically — a plugin seeded there loads with no config key."""
    agent = tmp_path / ".batho" / "agent" / "plugins"
    agent.mkdir(parents=True)
    (agent / "gen_x.yaml").write_text(_PLUGIN_YAML, encoding="utf-8")
    rules, stats = load_effective_rules(
        effective_rules_config({"rules": {"enabled": True}}),
        root_path=tmp_path,
        quiet=True,
    )
    assert stats["custom_dir_files"] == 1
    assert "test-legacy-rule" in {r.rule_id for r in rules}


def test_empty_custom_rules_dir_disables_agent_home_too(tmp_path):
    """Explicit `custom_rules_dir: ""` disables ALL directory scanning —
    repo home and agent home (the agent home is a directory scan)."""
    agent = tmp_path / ".batho" / "agent" / "plugins"
    agent.mkdir(parents=True)
    (agent / "gen_x.yaml").write_text(_PLUGIN_YAML, encoding="utf-8")
    rules, stats = load_effective_rules(
        effective_rules_config(
            {"rules": {"enabled": True, "custom_rules_dir": ""}}
        ),
        root_path=tmp_path,
        quiet=True,
    )
    assert stats["custom_dir_files"] == 0
    assert "test-legacy-rule" not in {r.rule_id for r in rules}


def test_agent_default_follows_custom_artifact_dir(tmp_path):
    """The null default derives the agent home from paths.artifact_dir —
    a custom artifact dir moves the default plugin home with it."""
    (tmp_path / "batho.yaml").write_text(
        "paths:\n  artifact_dir: .state/artifact\n", encoding="utf-8"
    )
    from batho.core.config.loader import get_config_cached, set_active_root
    from batho.modules.agent_layer import plugins_dir
    from batho.modules.storage.arrow_bundle.bundle import resolve_bundle_dir

    set_active_root(tmp_path)
    get_config_cached()  # construct for this root (reads batho.yaml)

    assert resolve_bundle_dir(tmp_path) == (tmp_path / ".state" / "artifact").resolve()
    derived = plugins_dir(tmp_path)
    assert derived == (tmp_path / ".state" / "agent" / "plugins").resolve()

    from batho_plugin.rule_engine import _agent_plugins_dir_for

    assert _agent_plugins_dir_for(tmp_path) == derived.resolve()
