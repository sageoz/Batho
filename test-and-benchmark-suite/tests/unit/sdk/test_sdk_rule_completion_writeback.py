"""tests/sdk/test_rule_completion_writeback.py — write-back-gated hit attribution.

Finding 39baf312f965: the completion pass must count hits only for entities
whose write-back succeeded, and the ``stub_meta_channel`` merge must be
gated on the same success — otherwise a tolerated write-back failure
recreates the phantom-hit divergence the pass exists to close.
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin.rule_engine import RuleDefinition, _rule_from_plugin_rule

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.rule_completion import run_rule_completion_pass


def _synth_rule() -> RuleDefinition:
    return _rule_from_plugin_rule(
        "test_plugin",
        {
            "rule_id": "synth-marker",
            "name": "synth-marker",
            "severity": "info",
            "priority": 10,
            "enabled": True,
            "matchers": {"file_patterns": ["**/*.py"]},
            "actions": {"metadata": {"bsg.test.marker": True}},
        },
    )


def _postpass_stub_rule() -> RuleDefinition:
    """References a post-pass key → qualifies as a stub postpass rule."""
    return _rule_from_plugin_rule(
        "test_plugin",
        {
            "rule_id": "stub-marker",
            "name": "stub-marker",
            "severity": "info",
            "priority": 10,
            "enabled": True,
            "matchers": {
                "entity_types": ["external_symbol"],
                "metadata_conditions": [
                    {
                        "key": "stub_resolution_state",
                        "operator": "eq",
                        "value": "pending",
                    }
                ],
            },
            "actions": {"metadata": {"bsg.test.stub_marker": True}},
        },
    )


def _entity(name: str, metadata: dict, *, stub: bool = False) -> Entity:
    return Entity(
        type=EntityType.EXTERNAL_SYMBOL,
        name=name,
        file="pkg/a.py",
        start_line=1,
        end_line=1,
        metadata=metadata,
        # contextual stubs are recognized via the stable "unresolved:" prefix
        id_override=f"unresolved:test:{name}" if stub else None,
    )


class _FailingGraph:
    """Backend whose mutation API always raises (compacted-Arrow analogue)."""

    def __init__(self, entities: dict) -> None:
        self.entities = entities

    def update_entity(self, eid, ent) -> None:
        raise RuntimeError("backend is read-only")


class _DictGraph:
    """Plain dict-backed graph — write-back succeeds via item assignment."""

    def __init__(self, entities: dict) -> None:
        self.entities = entities


def test_writeback_failure_counts_no_phantom_hits(tmp_path: Path) -> None:
    ent = _entity("ghost", {"synthesized": True})
    graph = _FailingGraph({ent.id: ent})
    result = run_rule_completion_pass(graph, [_synth_rule()], tmp_path)
    assert result["evaluated"] == 1
    assert result["hits"] == {}, "failed write-back must not count as a hit"


def test_writeback_success_counts_hits(tmp_path: Path) -> None:
    ent = _entity("ghost", {"synthesized": True})
    graph = _DictGraph({ent.id: ent})
    result = run_rule_completion_pass(graph, [_synth_rule()], tmp_path)
    assert result["hits"] == {"synth-marker": 1}
    assert graph.entities[ent.id].metadata.get("bsg.test.marker") is True


def test_stub_channel_merge_gated_on_writeback(tmp_path: Path) -> None:
    """On write-back failure the stub branch must not merge into
    ``stub_meta_channel`` — the two persistence channels never diverge."""
    ent = _entity(
        "monkeypatch.setattr",
        {"stub_resolution_state": "pending"},
        stub=True,
    )
    graph = _FailingGraph({ent.id: ent})
    channel: dict = {}
    result = run_rule_completion_pass(
        graph, [_postpass_stub_rule()], tmp_path, stub_meta_channel=channel
    )
    assert result["hits"] == {}
    assert channel == {}, "failed write-back must not reach the stub channel"


def test_stub_channel_merge_on_writeback_success(tmp_path: Path) -> None:
    ent = _entity(
        "monkeypatch.setattr",
        {"stub_resolution_state": "pending"},
        stub=True,
    )
    graph = _DictGraph({ent.id: ent})
    channel: dict = {}
    result = run_rule_completion_pass(
        graph, [_postpass_stub_rule()], tmp_path, stub_meta_channel=channel
    )
    assert result["hits"] == {"stub-marker": 1}
    assert channel.get(ent.id, {}).get("bsg.test.stub_marker") is True
