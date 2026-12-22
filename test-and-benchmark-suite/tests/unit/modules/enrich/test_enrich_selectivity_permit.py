"""tests/unit/modules/enrich/test_enrich_selectivity_permit.py.

Per-file selectivity permit (bsg-plugin.v2 ``selectivity_pct``) and the
Stage-0 publication exemption: the cap a legitimately-broad file needs
travels in the document; files byte-identical to the journal's latest
publication state validate schema-only instead of re-litigating the gate.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from batho_plugin.rule_engine import validate_plugin_content

from batho.core.schemas import Entity, EntityType
from batho.modules.enrich.fixture_gate import fixture_gate
from batho.modules.graph.builder.codegraph import InMemoryGraph
from batho.orchestrator.refine_apply import _partition_targets_by_publication

_FOUR_OF_TWENTY = """\
schema_version: bsg-plugin.v2
plugin_id: permit_probe
name: Permit Probe
version: 1.0.0
enabled: true
{permit_line}rules:
  - rule_id: hit-four
    name: hit-four
    description: matches 4 of 20 sampled entities (20%)
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/m0.py", "**/m1.py", "**/m2.py", "**/m3.py"]
    actions:
      metadata:
        bsg.test.permit: true
"""


def _sample_graph() -> InMemoryGraph:
    entities = {
        f"ent|FUNCTION|pkg/m{i}.py|||||f{i}": Entity(
            type=EntityType.FUNCTION,
            name=f"f{i}",
            file=f"pkg/m{i}.py",
            start_line=1,
            end_line=2,
        )
        for i in range(20)
    }
    return InMemoryGraph(entities=entities, relationships=[])


def _gate_for(body: str, tmp_path: Path) -> dict:
    plugin_path = (tmp_path / "candidate.yaml").resolve()
    plugin_path.write_text(body, encoding="utf-8")
    return fixture_gate(
        plugin_path,
        tmp_path,
        sample_graph=_sample_graph(),
        builtin_rules=[],
    )


def test_broad_rule_fails_default_cap(tmp_path: Path):
    gate = _gate_for(_FOUR_OF_TWENTY.format(permit_line=""), tmp_path)
    assert gate["passed"] is False
    rule = gate["rules"][0]
    assert rule["verdict"] == "fail"
    assert rule["hit_pct"] >= 10


def test_declared_permit_admits_same_rule(tmp_path: Path):
    gate = _gate_for(
        _FOUR_OF_TWENTY.format(permit_line="selectivity_pct: 25\n"), tmp_path
    )
    rule = gate["rules"][0]
    assert rule["verdict"] != "fail", rule
    assert gate["selectivity_pct"] == 25.0
    assert gate["selectivity_passed"] is True


def test_permit_below_hit_rate_still_fails(tmp_path: Path):
    gate = _gate_for(
        _FOUR_OF_TWENTY.format(permit_line="selectivity_pct: 15\n"), tmp_path
    )
    rule = gate["rules"][0]
    assert rule["verdict"] == "fail"


def _doc_with_permit(value) -> dict:
    return {
        "schema_version": "bsg-plugin.v2",
        "plugin_id": "permit_schema_probe",
        "name": "Permit Schema Probe",
        "version": "1.0.0",
        "enabled": True,
        "selectivity_pct": value,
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


def test_schema_accepts_valid_permit() -> None:
    result = validate_plugin_content(_doc_with_permit(25.0), strict=True)
    assert result["valid"] is True, result["errors"]


def test_schema_rejects_permit_above_hard_max() -> None:
    result = validate_plugin_content(_doc_with_permit(51.0), strict=True)
    assert result["valid"] is False
    assert any("selectivity_pct" in e for e in result["errors"]), result


def test_schema_rejects_zero_or_negative_permit() -> None:
    for bad in (0, -5):
        result = validate_plugin_content(_doc_with_permit(bad), strict=True)
        assert result["valid"] is False, bad


def _write_journal(root: Path, plugin_hashes: dict[str, str]) -> None:
    journal_dir = root / ".batho" / "agent"
    journal_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "applied_at": "2026-01-01T00:00:00+00:00",
        "op": "apply_published",
        "payload": {"plugin_hashes": plugin_hashes},
        "schema": "batho.agent_journal.v1",
    }
    (journal_dir / "journal.jsonl").write_text(
        json.dumps(entry) + "\n", encoding="utf-8"
    )


def _digest(path: Path) -> str:
    return hashlib.sha256(
        path.read_text(encoding="utf-8").encode("utf-8")
    ).hexdigest()[:16]


def test_partition_exempts_published_unchanged_file(tmp_path: Path):
    published = tmp_path / "published.yaml"
    published.write_text("schema_version: bsg-plugin.v2\n", encoding="utf-8")
    novel = tmp_path / "novel.yaml"
    novel.write_text("schema_version: bsg-plugin.v2\n# new\n", encoding="utf-8")
    _write_journal(tmp_path, {"published.yaml": _digest(published)})

    exempt, candidates = _partition_targets_by_publication(
        [published, novel], tmp_path
    )
    assert exempt == [published]
    assert candidates == [novel]


def test_partition_changed_file_forfeits_exemption(tmp_path: Path):
    published = tmp_path / "published.yaml"
    published.write_text("schema_version: bsg-plugin.v2\n", encoding="utf-8")
    original_digest = _digest(published)
    published.write_text(
        "schema_version: bsg-plugin.v2\n# one byte of change\n", encoding="utf-8"
    )
    _write_journal(tmp_path, {"published.yaml": original_digest})

    exempt, candidates = _partition_targets_by_publication([published], tmp_path)
    assert exempt == []
    assert candidates == [published]


def test_partition_without_journal_is_all_candidates(tmp_path: Path):
    probe = tmp_path / "probe.yaml"
    probe.write_text("schema_version: bsg-plugin.v2\n", encoding="utf-8")
    exempt, candidates = _partition_targets_by_publication([probe], tmp_path)
    assert exempt == []
    assert candidates == [probe]
