"""ARCH-SDK-001 regression tests: raw schema validation before normalization.

Raw v2 YAML must satisfy bsg-plugin-schema-v2.json (top-level + rule +
matcher/action required/forbidden keys) before any normalization. Unsupported
schema versions fail closed; fixture documents never enter production rule
discovery.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin import rule_engine
from batho_plugin.rule_engine import validate_plugin_content


def _valid_doc() -> dict:
    return {
        "schema_version": "bsg-plugin.v2",
        "plugin_id": "raw_schema_probe",
        "name": "Raw Schema Probe",
        "version": "1.0.0",
        "enabled": True,
        "rules": [
            {
                "rule_id": "probe-rule",
                "name": "probe-rule",
                "description": "valid rule",
                "severity": "info",
                "priority": 10,
                "enabled": True,
                "matchers": {"name_patterns": ["*"]},
                "actions": {"metadata": {"bsg.domain": "probe"}},
            }
        ],
    }


def test_raw_unknown_top_level_key_rejected_in_both_modes() -> None:
    doc = _valid_doc()
    doc["unexpected_top_key"] = {"anything": True}
    for strict in (False, True):
        result = validate_plugin_content(doc, strict=strict)
        assert result["valid"] is False, (strict, result)
        assert any("unexpected_top_key" in e for e in result["errors"]), result


def test_raw_unknown_nested_keys_rejected_in_both_modes() -> None:
    doc = _valid_doc()
    rule = doc["rules"][0]
    rule["unexpected_rule_key"] = 1
    rule["matchers"]["unexpected_matcher_key"] = True
    rule["actions"]["unexpected_action_key"] = True
    result = validate_plugin_content(doc)
    assert result["valid"] is False
    assert any(
        tok in " ".join(result["errors"])
        for tok in (
            "unexpected_rule_key",
            "unexpected_matcher_key",
            "unexpected_action_key",
        )
    ), result


def test_raw_missing_required_top_and_rule_fields_rejected() -> None:
    doc = _valid_doc()
    del doc["rules"]
    for strict in (False, True):
        assert validate_plugin_content(doc, strict=strict)["valid"] is False

    doc = _valid_doc()
    rule = doc["rules"][0]
    for key in (
        "description",
        "severity",
        "priority",
        "enabled",
        "matchers",
        "actions",
    ):
        rule.pop(key)
    for strict in (False, True):
        result = validate_plugin_content(doc, strict=strict)
        assert result["valid"] is False, (strict, result)
        assert result["errors"]


def test_raw_top_level_metadata_fields_required() -> None:
    for missing in ("plugin_id", "name", "version", "enabled"):
        doc = _valid_doc()
        del doc[missing]
        result = validate_plugin_content(doc)
        assert result["valid"] is False, missing
        assert result["errors"]


def test_unsupported_schema_versions_fail_closed() -> None:
    for version in ("bsg-plugin.v1", "bsg-plugin.v9", "bsg-plugin.v2.1"):
        doc = _valid_doc()
        doc["schema_version"] = version
        result = validate_plugin_content(doc)
        assert result["valid"] is False, version
        assert any("schema_version" in e for e in result["errors"]), result


def test_v2_document_cannot_be_reinterpreted_as_single_rule_or_list() -> None:
    rule = _valid_doc()["rules"][0]
    as_list = validate_plugin_content([rule])
    assert as_list["valid"] is False
    as_rule_mapping = dict(rule, schema_version="bsg-plugin.v2")
    assert validate_plugin_content(as_rule_mapping)["valid"] is False


def test_fixture_documents_are_not_discovered_as_packaged_rules(
    tmp_path: Path, monkeypatch
) -> None:
    catalog = rule_engine._discover_packaged_plugins({"enabled": False})
    assert "gap_coverage" not in catalog
    assert "integrity" not in catalog

    core_dir = tmp_path / "core"
    core_dir.mkdir()
    (core_dir / "fixture_only.yaml").write_text(
        "schema_version: bsg-plugin.v2\n"
        "plugin_id: fixture_only\n"
        "name: Fixture Only\n"
        "version: 1.0.0\n"
        "enabled: true\n"
        "given:\n  entities: []\n"
        "expect:\n  matches: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rule_engine, "_sdk_core_dir", lambda: core_dir)
    catalog = rule_engine._discover_packaged_plugins({"enabled": False})
    assert "fixture_only" not in catalog


def test_fixture_packaged_plugin_without_rules_is_not_rule_plugin(
    tmp_path: Path,
) -> None:
    from batho_plugin.packs import _is_rule_plugin_file

    fixture = tmp_path / "fixture.yaml"
    fixture.write_text(
        "schema_version: bsg-plugin.v2\n"
        "plugin_id: fixture_doc\n"
        "name: Fixture Doc\n"
        "version: 1.0.0\n"
        "given: {}\n"
        "expect: {}\n",
        encoding="utf-8",
    )
    assert not _is_rule_plugin_file(fixture)
