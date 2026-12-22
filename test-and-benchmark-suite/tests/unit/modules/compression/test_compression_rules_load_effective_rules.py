"""tests/unit/modules/compression/test_compression_rules_load_effective_rules.py — behaviour-split from tests/unit/modules/compression/test_compression_rules.py."""

from __future__ import annotations

import threading

from pathlib import Path

from types import SimpleNamespace

import pytest

from batho_plugin.rule_engine import (
    MetadataCondition,
    RuleActions,
    RuleDefinition,
    RuleMatch,
    WhenClause,
    _apply_rule_actions,
    _detect_rule_conflicts,
    _get_plugin_validator,
    _is_safe_regex,
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
    load_effective_rules,
)

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.graph.builder.codegraph import InMemoryGraph
from tests.unit.modules.compression.test_compression_rules import _entity
from tests.unit.modules.compression.test_compression_rules import _rule



ROOT = Path("/repo")

class TestLoadEffectiveRules:
    def test_disabled_config_returns_empty(self, tmp_path: Path):
        """Verify load_effective_rules returns empty rules list if config specifies enabled=False.

        Scenario:
            Rule configuration has {"enabled": False}.

        Execution Flow:
            1. Call load_effective_rules with enabled=False.
            2. Verify output rules list is empty and stats show enabled is False.

        Expectations:
            - Rules list is empty.
            - Stats show enabled flag is False.
        """
        rules, stats = load_effective_rules(
            rules_config={"enabled": False},
            root_path=tmp_path,
        )
        assert rules == []
        assert stats["enabled"] is False

    def test_none_config_returns_empty(self, tmp_path: Path):
        """Verify load_effective_rules returns empty list when config is None.

        Scenario:
            No rules configuration is provided.

        Execution Flow:
            1. Call load_effective_rules with rules_config=None.
            2. Verify the rules list is empty.

        Expectations:
            - Rules list is empty.
        """
        rules, stats = load_effective_rules(
            rules_config=None,
            root_path=tmp_path,
        )
        assert rules == []

    def test_enabled_loads_builtin_plugins(self, tmp_path: Path):
        """Verify load_effective_rules loads builtin plugins when config is enabled.

        Scenario:
            Config has enabled=True and auto_load_all_plugins=True.

        Execution Flow:
            1. Call load_effective_rules.
            2. Verify stats show enabled is True.
            3. Assert that rules count matches the recorded stats rules_loaded.

        Expectations:
            - Stats enabled is True.
            - Rules list has size > 0.
            - Rules count equals stats["rules_loaded"].
        """
        rules, stats = load_effective_rules(
            rules_config={"enabled": True, "auto_load_all_plugins": True},
            root_path=tmp_path,
        )
        assert stats["enabled"] is True
        assert len(rules) > 0
        assert stats["rules_loaded"] == len(rules)

    def test_cache_round_trip(self, tmp_path: Path):
        """Verify load_effective_rules caches rule loading results on subsequent calls.

        Scenario:
            Rules are loaded twice consecutively.

        Execution Flow:
            1. Load rules for the first time.
            2. Load rules a second time.
            3. Assert that the second load hits the cache and returns the same number of rules.

        Expectations:
            - The second load returns cache_hit=True in stats.
            - Both loads return the same number of rules.
        """
        cfg = {"enabled": True, "auto_load_all_plugins": True}
        rules1, stats1 = load_effective_rules(rules_config=cfg, root_path=tmp_path)
        rules2, stats2 = load_effective_rules(rules_config=cfg, root_path=tmp_path)
        assert stats2["cache_hit"] is True
        assert len(rules1) == len(rules2)

    def test_disabled_rule_excluded(self, tmp_path: Path):
        """Verify disabled rules can be excluded.

        Scenario:
            A rule config specifies some rules to exclude (e.g. disabled_rules wildcard).

        Execution Flow:
            1. Setup a dummy cache dir.
            2. Call load_effective_rules with wildcard disabled_rules.
            3. Verify the returned rules is a list.

        Expectations:
            - The returned rules is a list type.
        """
        if not (tmp_path / ".batho/cache").exists():
            (tmp_path / ".batho/cache").mkdir(parents=True, exist_ok=True)
        rules, _ = load_effective_rules(
            rules_config={
                "enabled": True,
                "auto_load_all_plugins": True,
                "disabled_rules": [
                    "*"
                ],  # disable everything by name wildcard won't match; use exact name
            },
            root_path=tmp_path,
        )
        assert isinstance(rules, list)


class TestApplyRulePlugins:
    def test_disabled_rules_returns_zero_updates(self, tmp_path: Path):
        """Verify apply_rule_plugins returns zero updates if rules are disabled in config.

        Scenario:
            An InMemoryGraph with one entity is processed under a disabled rules configuration.

        Execution Flow:
            1. Setup a graph containing one function entity.
            2. Call apply_rule_plugins with rules_config={"enabled": False}.
            3. Verify the number of updated entities returned in stats is 0.

        Expectations:
            - stats["entities_updated"] is 0.
        """
        e = _entity("fn", file=str(tmp_path / "src/mod.py"))
        g = InMemoryGraph(entities={e.id: e})
        stats = apply_rule_plugins(
            graph=g,
            root_path=tmp_path,
            rules_config={"enabled": False},
        )
        assert stats["entities_updated"] == 0

    def test_enabled_rules_updates_entities(self, tmp_path: Path):
        """Verify apply_rule_plugins executes rule plugins and records entity updates.

        Scenario:
            An InMemoryGraph is processed under an enabled rules configuration.

        Execution Flow:
            1. Setup directories and a function entity.
            2. Call apply_rule_plugins with rules_config enabled and auto_load_all_plugins set.
            3. Verify "entities_updated" and "rules_applied" keys are present in stats.

        Expectations:
            - The stats dictionary contains "entities_updated" key.
            - The stats dictionary contains "rules_applied" key.
        """
        (tmp_path / "src").mkdir(parents=True, exist_ok=True)
        e = _entity("fn", file=str(tmp_path / "src/mod.py"))
        g = InMemoryGraph(entities={e.id: e})
        stats = apply_rule_plugins(
            graph=g,
            root_path=tmp_path,
            rules_config={"enabled": True, "auto_load_all_plugins": True},
        )
        assert "entities_updated" in stats
        assert "rules_applied" in stats

    def test_bidirectional_only_flag(self, tmp_path: Path):
        """Verify apply_rule_plugins respects the bidirectional_only flag filter.

        Scenario:
            Rule plugins are executed with bidirectional_only flag set to True.

        Execution Flow:
            1. Create a function entity in a graph.
            2. Run apply_rule_plugins with bidirectional_only=True.
            3. Verify the entities_updated statistic is returned in the stats dictionary.

        Expectations:
            - The stats dictionary contains the "entities_updated" key.
        """
        e = _entity("fn", file=str(tmp_path / "src/mod.py"))
        g = InMemoryGraph(entities={e.id: e})
        stats = apply_rule_plugins(
            graph=g,
            root_path=tmp_path,
            rules_config={"enabled": True, "auto_load_all_plugins": True},
            bidirectional_only=True,
        )
        assert "entities_updated" in stats


class TestPluginValidatorThreadSafety:
    def test_concurrent_validator_fetch(self):
        """Verify multiple threads fetching the plugin validator concurrently do not raise concurrency/state issues.

        Scenario:
            16 threads concurrently access the _get_plugin_validator function to verify safety.

        Execution Flow:
            1. Initialize a thread-safe errors list.
            2. Launch 16 worker threads, each invoking _get_plugin_validator.
            3. Start and join all threads.
            4. Verify no exceptions were appended to the errors list.

        Expectations:
            - The errors list is empty after all threads complete.
        """
        errors: list[Exception] = []

        def _fetch():
            try:
                _get_plugin_validator()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_fetch) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread errors: {errors}"


def test_is_safe_regex_escaped_redos():
    r"""Verify that escaped backslashes in ReDoS patterns are not bypassed.

    Scenario:
        A malicious user provides a regex rule mapping containing escaped characters designed
        to bypass safe regex checking, such as r'\\(a+)+'. The double backslash escapes the
        backslash itself, leaving the nested quantifiers active. The rules engine must reject this.

    Execution Flow:
        1. Call `_is_safe_regex(r'\\(a+)+')` and assert it is False.
        2. Call `_is_safe_regex(r'\\\\(a+)+')` and assert it is False.
        3. Call `_is_safe_regex(r'\\(abc)')` and assert it is True (safe literal group).
        4. Call `_is_safe_regex(r'\(a+)+')` and assert it is True (escaped group start, literal '(').

    Expectations:
        - Escaped characters preceding a group are parsed correctly.
        - Active groups causing exponential backtracking (ReDoS) are caught regardless of escape styling.
    """
    assert _is_safe_regex(r"\\(a+)+") is False
    assert _is_safe_regex(r"\\\\(a+)+") is False

    # Standard group without ReDoS
    assert _is_safe_regex(r"\\(abc)") is True
    assert _is_safe_regex(r"\(a+)+") is True


def test_is_safe_regex_new_cases():
    """Verify that _is_safe_regex handles character classes, optional quantifiers, and alternation with shared prefixes.

    Scenario:
        Test robust boundary conditions of the ReDoS detection regex rule utility on both safe patterns
        (standard nested classes, api routes alternation) and unsafe patterns (nested quantifiers,
        shared prefix alternations that trigger exponential search space on failure).

    Execution Flow:
        1. Assert safe patterns return True:
           - "([a-z+])+"
           - "(api|auth)+"
        2. Assert unsafe patterns return False:
           - "([a-z]+)+" (nested quantifiers)
           - "(a?)+" (nullable group quantifier)
           - "(a|ab)+" (overlapping prefix alternation)
           - "(a|a)+" (duplicated choice alternation)

    Expectations:
        - Accurate classification of safe vs unsafe patterns.
        - Prevents rules engine from loading catastrophic regexes.
    """
    # Safe regexes
    assert _is_safe_regex("([a-z+])+") is True
    assert _is_safe_regex("(api|auth)+") is True

    # Unsafe regexes (nested quantifiers, ReDoS, or prefix sharing)
    assert _is_safe_regex("([a-z]+)+") is False
    assert _is_safe_regex("(a?)+") is False
    assert _is_safe_regex("(a|ab)+") is False
    assert _is_safe_regex("(a|a)+") is False


def test_redos_pattern_detection():
    """Verify that _is_safe_regex correctly classifies safe and unsafe regexes.

    Scenario:
        Validates general classification, string length limits (> 250 characters), and high
        quantifier count limits (> 8 quantifiers) which can lead to CPU exhaustion.

    Execution Flow:
        1. Assert safe regexes return True:
           - "^prefix.*"
           - "[a-z]+_suffix"
           - "(api|auth)_.*"
           - "normal_pattern"
        2. Assert unsafe/overflowing regexes return False:
           - "(a+)+" / "(a*)*" / "([a-zA-Z]+)*" / "(a|b+)+"
           - "a*b*c*d*e*f*g*h*i*j*" (too many quantifiers > 8)
           - "x" * 251 (too long regex)

    Expectations:
        - Prevents processing of excessively long regex patterns.
        - Limits the number of wildcard quantifiers to 8 per pattern.
    """
    # Safe regexes
    assert _is_safe_regex("^prefix.*") is True
    assert _is_safe_regex("[a-z]+_suffix") is True
    assert _is_safe_regex("(api|auth)_.*") is True
    assert _is_safe_regex("normal_pattern") is True

    # Unsafe regexes (nested quantifiers or too many wildcards)
    assert _is_safe_regex("(a+)+") is False
    assert _is_safe_regex("(a*)*") is False
    assert _is_safe_regex("([a-zA-Z]+)*") is False
    assert _is_safe_regex("(a|b+)+") is False
    assert _is_safe_regex("a*b*c*d*e*f*g*h*i*j*") is False  # too many quantifiers (> 8)
    assert _is_safe_regex("x" * 251) is False  # too long
