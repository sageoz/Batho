"""T36 tests: capture-group templating in rule metadata actions.

``actions.metadata`` string values may reference the rule's FIRST regex
pattern's capture groups (``{1}``, ``{name}``); ``{{``/``}}`` escape literal
braces; references are validated at load (fail fast) and substituted at
apply from the reused first-match object (zero re-scanning). Values without
brace references pass through byte-identical.
"""

from __future__ import annotations

from pathlib import Path

import batho_plugin.rule_engine as rule_engine
import pytest
from batho_plugin.rule_engine import (
    RuleDefinition,
    _apply_rule_actions,
    _rule_from_plugin_rule,
    _substitute_capture_refs,
    apply_bsg_rules_to_entities,
    validate_plugin_file,
)

from batho.core.schemas import Entity, EntityType


def _templated_rule(
    regex: str,
    metadata: dict,
    *,
    extra_regex: list[dict] | None = None,
) -> RuleDefinition:
    return _rule_from_plugin_rule(
        "test_plugin",
        {
            "rule_id": "capture-tpl",
            "name": "capture-tpl",
            "severity": "info",
            "matchers": {
                "entity_types": ["external_symbol"],
                "regex_patterns": [
                    {"pattern": regex, "target": "name"},
                    *(extra_regex or []),
                ],
            },
            "actions": {"metadata": metadata},
        },
    )


def _entity(name: str, metadata: dict | None = None) -> Entity:
    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=name,
        file="pkg/mod.py",
        start_line=1,
        end_line=1,
        metadata=metadata or {},
    )


def _rule_actions(rule: RuleDefinition, name: str) -> dict:
    """Apply a rule's actions directly, threading the first regex match
    (mirrors the apply loops' capture threading)."""
    matched, first = rule_engine._matches_regex_patterns(
        _entity(name),
        "pkg/mod.py",
        rule.match.regex_patterns,
        {},
    )
    assert matched
    meta: dict = {}
    _apply_rule_actions(rule, _entity(name), "pkg/mod.py", meta, {}, first)
    return meta


# ---------------------------------------------------------------------------
# Substitution semantics
# ---------------------------------------------------------------------------


class TestSubstitution:
    def test_positional_group(self):
        r"""`ext_{1}` with `^([a-zA-Z_]\w*)\.` — group 1 substituted."""
        rule = _templated_rule(r"^([a-zA-Z_]\w*)\.", {"bsg.domain": "ext_{1}"})
        meta = _rule_actions(rule, "pyarrow.ir")
        assert meta["bsg.domain"] == "ext_pyarrow"

    def test_named_group(self):
        """`{name}` for `(?P<name>…)` — named references substitute."""
        rule = _templated_rule(r"^vendor_(?P<owner>[a-z]+)_", {"bsg.owner": "{owner}"})
        meta = _rule_actions(rule, "vendor_acme_mod")
        assert meta["bsg.owner"] == "acme"

    def test_literal_brace_escapes(self):
        """`{{1}}` yields the literal `{1}` (no substitution)."""
        rule = _templated_rule(r"^(\w+)$", {"bsg.tag": "{{1}}"})
        meta = _rule_actions(rule, "abc")
        assert meta["bsg.tag"] == "{1}"

    def test_multiple_patterns_first_supplies_captures(self):
        """The FIRST declared pattern supplies the captures, even with
        several patterns all matching (AND semantics)."""
        rule = _templated_rule(
            r"^([a-z]+)\.",
            {"bsg.prefix": "{1}"},
            extra_regex=[{"pattern": r"\.(ir|api)$", "target": "name"}],
        )
        meta = _rule_actions(rule, "pyarrow.api")
        assert meta["bsg.prefix"] == "pyarrow"

    def test_non_participating_group_empty(self):
        """A group that did not participate substitutes as empty string."""
        rule = _templated_rule(r"^(a)?b$", {"bsg.tag": "x{1}y"})
        meta = _rule_actions(rule, "b")
        assert meta["bsg.tag"] == "xy"

    def test_mixed_static_and_templated_values(self):
        """Static values in the same action map pass through byte-identical;
        ints/bools are untouched."""
        rule = _templated_rule(
            r"^([a-zA-Z_]\w*)\.",
            {"bsg.generated": True, "bsg.weight": 3, "bsg.domain": "ext_{1}"},
        )
        meta = _rule_actions(rule, "pyarrow.ir")
        assert meta["bsg.generated"] is True
        assert meta["bsg.weight"] == 3
        assert meta["bsg.domain"] == "ext_pyarrow"


# ---------------------------------------------------------------------------
# Load-time validation
# ---------------------------------------------------------------------------


class TestLoadValidation:
    def test_reference_without_regex_patterns(self):
        """A capture reference with no regex_patterns fails at load."""
        with pytest.raises(
            rule_engine._CaptureReferenceError, match="no regex_patterns"
        ):
            _rule_from_plugin_rule(
                "test_plugin",
                {
                    "rule_id": "bad-tpl",
                    "name": "bad-tpl",
                    "matchers": {"entity_types": ["external_symbol"]},
                    "actions": {"metadata": {"bsg.domain": "ext_{1}"}},
                },
            )

    def test_zero_group_is_error(self):
        """`{0}` is a validation error (group numbering starts at 1)."""
        with pytest.raises(rule_engine._CaptureReferenceError, match=r"\{0\}"):
            _templated_rule(r"^(\w+)$", {"bsg.tag": "{0}"})

    def test_positional_beyond_group_count_is_error(self):
        """`{2}` against a one-group pattern fails at load."""
        with pytest.raises(rule_engine._CaptureReferenceError, match="1 capture group"):
            _templated_rule(r"^(\w+)$", {"bsg.tag": "{2}"})

    def test_unknown_named_group_is_error(self):
        """`{abc}` with no such named group fails at load."""
        with pytest.raises(
            rule_engine._CaptureReferenceError, match="no such named group"
        ):
            _templated_rule(r"^(\w+)$", {"bsg.tag": "{abc}"})

    def test_malformed_brace_is_error(self):
        """An unterminated/malformed reference fails at load."""
        with pytest.raises(rule_engine._CaptureReferenceError, match="malformed brace"):
            _templated_rule(r"^(\w+)$", {"bsg.tag": "{1"})

    def test_static_brace_values_require_escaping(self):
        """Literal brace text in a value without a real group reference must
        be escaped — unescaped `{docs}` fails at load (fail-fast contract)."""
        with pytest.raises(rule_engine._CaptureReferenceError):
            _templated_rule(r"^(\w+)$", {"bsg.note": "see {docs}"})

    def test_escaped_literal_value_loads(self):
        """Escaped braces validate and substitute to literal text."""
        rule = _templated_rule(r"^(\w+)$", {"bsg.note": "{{docs}}"})
        meta = _rule_actions(rule, "abc")
        assert meta["bsg.note"] == "{docs}"

    def test_validate_plugin_file_reports_capture_errors(self, tmp_path: Path):
        """validate_plugin_file surfaces capture violations as errors with
        valid=False (the refine-skill auto-validate boundary)."""
        plugin = tmp_path / "bad_plugin.yaml"
        plugin.write_text(
            "schema_version: bsg-plugin.v2\n"
            "plugin_id: bad_tpl_plugin\n"
            "name: Bad Tpl Plugin\n"
            "version: 1.0.0\n"
            "enabled: true\n"
            "rules:\n"
            "  - rule_id: bad-tpl\n"
            "    name: bad-tpl\n"
            "    description: capture reference without regex\n"
            "    severity: info\n"
            "    priority: 10\n"
            "    enabled: true\n"
            "    matchers:\n"
            "      entity_types: [external_symbol]\n"
            "    actions:\n"
            "      metadata:\n"
            "        bsg.domain: 'ext_{1}'\n",
            encoding="utf-8",
        )
        result = validate_plugin_file(plugin)
        assert result["valid"] is False
        assert any("capture" in err.lower() or "{1}" in err for err in result["errors"])

    def test_valid_templated_plugin_validates(self, tmp_path: Path):
        """A well-formed templated plugin passes validate_plugin_file."""
        plugin = tmp_path / "good_plugin.yaml"
        plugin.write_text(
            "schema_version: bsg-plugin.v2\n"
            "plugin_id: good_tpl_plugin\n"
            "name: Good Tpl Plugin\n"
            "version: 1.0.0\n"
            "enabled: true\n"
            "rules:\n"
            "  - rule_id: good-tpl\n"
            "    name: good-tpl\n"
            "    description: valid templated rule\n"
            "    severity: info\n"
            "    priority: 10\n"
            "    enabled: true\n"
            "    matchers:\n"
            "      entity_types: [external_symbol]\n"
            "      regex_patterns:\n"
            "        - pattern: '^([a-zA-Z_]\\\\w*)\\\\.'\n"
            "          target: name\n"
            "    actions:\n"
            "      metadata:\n"
            "        bsg.domain: 'ext_{1}'\n",
            encoding="utf-8",
        )
        result = validate_plugin_file(plugin)
        assert result["valid"] is True, result["errors"]


# ---------------------------------------------------------------------------
# End-to-end apply through the engine
# ---------------------------------------------------------------------------


class TestApplyLoop:
    def test_apply_bsg_rules_substitutes_captures(self):
        """apply_bsg_rules_to_entities stamps the substituted value from the
        first-pattern match."""
        rule = _templated_rule(
            r"^([a-zA-Z_]\w*)\.", {"bsg.domain": "ext_{1}", "bsg.generated": True}
        )
        ent = _entity("pyarrow.dataset")
        entities = [ent]
        updated, _audit = apply_bsg_rules_to_entities(
            entities,
            [],
            [rule],
            "repo-root",
            "pkg/mod.py",
        )
        meta = updated[0].metadata
        assert meta["bsg.domain"] == "ext_pyarrow"
        assert meta["bsg.generated"] is True
        assert meta["bsg.rules"] == ["capture-tpl"]

    def test_entities_without_regex_match_keep_literal_value(self):
        """An entity the regex does not match sees no rule fire (the
        templated value is never substituted from a stale match)."""
        rule = _templated_rule(r"^([a-zA-Z_]\w*)\.", {"bsg.domain": "ext_{1}"})
        ent = _entity("plainname")
        updated, _audit = apply_bsg_rules_to_entities(
            [ent],
            [],
            [rule],
            "repo-root",
            "pkg/mod.py",
        )
        assert "bsg.domain" not in updated[0].metadata

    def test_static_values_unchanged_for_all_entities(self):
        """Zero-capture rules are byte-identical to pre-T36 behavior."""
        static_rule = _rule_from_plugin_rule(
            "test_plugin",
            {
                "rule_id": "static-marker",
                "name": "static-marker",
                "matchers": {"file_patterns": ["**/*.py"]},
                "actions": {"metadata": {"bsg.static.tag": "fixed-value"}},
            },
        )
        ent = _entity("anything", {"bsg.static.tag": "fixed-value"})
        updated, _audit = apply_bsg_rules_to_entities(
            [ent],
            [],
            [static_rule],
            "repo-root",
            "pkg/mod.py",
        )
        assert updated[0].metadata["bsg.static.tag"] == "fixed-value"


# ---------------------------------------------------------------------------
# Reused match object (F1.1 — no re-scan)
# ---------------------------------------------------------------------------


class TestMatchReuse:
    def test_matches_regex_patterns_returns_first_match(self):
        """The tuple contract: (matched, first_match) with the first
        declared pattern's match object."""
        rule = _templated_rule(
            r"^([a-z]+)\.",
            {"bsg.tag": "{1}"},
            extra_regex=[{"pattern": r"\.(ir)$", "target": "name"}],
        )
        matched, first = rule_engine._matches_regex_patterns(
            _entity("pyarrow.ir"),
            "pkg/mod.py",
            rule.match.regex_patterns,
            {},
        )
        assert matched is True
        assert first.group(1) == "pyarrow"
        assert first.group(0) == "pyarrow."

    def test_substitution_uses_provided_match_not_rescan(self):
        """_substitute_capture_refs consumes the given match — feeding the
        match object captured at match time yields the same substitution
        the apply loop produced."""
        rule = _templated_rule(r"^([a-zA-Z_]\w*)\.", {"bsg.domain": "ext_{1}"})
        import re as _re

        match = _re.compile(r"^([a-zA-Z_]\w*)\.").search("pyarrow.compute")
        assert rule_engine._substitute_capture_refs("ext_{1}", match) == "ext_pyarrow"
        # A non-match (None) leaves the value untouched — no fabricated text.
        assert rule_engine._substitute_capture_refs("ext_{1}", None) == "ext_{1}"


# ---------------------------------------------------------------------------
# Substitution corner cases
# ---------------------------------------------------------------------------


class TestCornerCases:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("a{1}b", "aGb"),  # basic positional
            ("{1}{2}", "GH"),  # multiple refs
            ("{name}", "G"),  # named ref
            ("{rest}", "H"),  # second named ref
            ("{{}}", "{}"),  # escaped open + escaped close
            ("a}}b", "a}b"),  # escaped close mid-string
            ("{two}", ""),  # non-participating group → empty
            ("{10}", ""),  # absent group → empty
            ("plain", "plain"),  # no refs at all
        ],
    )
    def test_parse_matrix(self, value, expected):
        """Grammar matrix against a fixed two-group named match."""
        import re as _re

        match = _re.compile(r"(?P<name>G)(?P<rest>H)(?:x)?(?:(?P<two>z))?").search("GH")
        assert rule_engine._substitute_capture_refs(value, match) == expected
