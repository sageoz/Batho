"""tests/unit/orchestrator/test_orchestrator_plugin_retire.py.

Retired lifecycle state (the frozen-file migration escape hatch): retired
files never load, never shadow active rules in collision scans, never
re-enter trial candidate detection, and never validate as Stage-0 targets —
they stay on disk as the audit trail. `batho plugins retire` flips the
state text-level so author comments survive.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from batho.cli.plugins import _cmd_retire
from batho.orchestrator.refine_loop import (
    _hash_text,
    detect_pending_candidates,
    scan_plugin_hashes,
)
from batho_plugin.rule_discovery import (
    INACTIVE_PLUGIN_STATES,
    _plugin_file_state,
    _rule_ids_by_plugin_file,
)

RETIRABLE_PLUGIN = """\
# authored by the refinement loop — comments must survive the flip
schema_version: bsg-plugin.v2
plugin_id: gen_legacy
name: Gen Legacy
version: 1.0.0
enabled: true
rules:
  - rule_id: legacy-live
    name: legacy-live
    description: still correct
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["**/src/**"]
    actions:
      metadata:
        bsg.domain: app
  - rule_id: legacy-dead
    name: legacy-dead
    description: keys on a path the repo restructure removed
    severity: info
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["tests/**"]
    actions:
      metadata:
        bsg.domain: testing
"""


def _write(root: Path, name: str, body: str) -> Path:
    pdir = root / ".batho" / "agent" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / name
    path.write_text(body, encoding="utf-8")
    return path


def _ns(**kw) -> argparse.Namespace:
    kw.setdefault("json", False)
    kw.setdefault("reason", "")
    kw.setdefault("root", Path("."))
    return argparse.Namespace(**kw)


@pytest.fixture(autouse=True)
def _quiet_logs():
    """Route structlog away from stdout so --json output parses cleanly."""
    from batho.utils.logging import configure_logging

    configure_logging(quiet=True)


class TestPluginFileState:
    def test_retired_state_read_back(self, tmp_path: Path):
        path = _write(tmp_path, "p.yaml", RETIRABLE_PLUGIN + "state: retired\n")
        assert _plugin_file_state(path) == "retired"

    def test_inactive_states_constant(self):
        assert "discarded" in INACTIVE_PLUGIN_STATES
        assert "retired" in INACTIVE_PLUGIN_STATES
        assert "active" not in INACTIVE_PLUGIN_STATES


class TestCollisionScanSkipsTombstones:
    def test_retired_file_contributes_no_rule_ids(self, tmp_path: Path):
        retired = _write(
            tmp_path, "old.yaml", RETIRABLE_PLUGIN + "state: retired\n"
        )
        active = _write(tmp_path, "new.yaml", RETIRABLE_PLUGIN)
        ids = _rule_ids_by_plugin_file([retired, active])
        # both files declare the same ids — but only the active one counts
        assert ids.get("legacy-live") == active
        assert ids.get("legacy-dead") == active

    def test_active_file_unaffected(self, tmp_path: Path):
        active = _write(tmp_path, "new.yaml", RETIRABLE_PLUGIN)
        ids = _rule_ids_by_plugin_file([active])
        assert "legacy-live" in ids


class TestCandidateDetectionSkipsTombstones:
    def test_scan_plugin_hashes_excludes_inactive(self, tmp_path: Path):
        _write(tmp_path, "active.yaml", RETIRABLE_PLUGIN)
        _write(tmp_path, "retired.yaml", RETIRABLE_PLUGIN + "state: retired\n")
        _write(tmp_path, "discarded.yaml", RETIRABLE_PLUGIN + "state: discarded\n")
        scanned = scan_plugin_hashes(tmp_path)
        assert sorted(scanned) == ["active.yaml"]

    def test_retired_file_never_becomes_candidate(self, tmp_path: Path):
        # the flip changes the file's bytes — without the state filter the
        # hash diff would re-enter the tombstone as a trial candidate.
        active = _write(tmp_path, "active.yaml", RETIRABLE_PLUGIN)
        retired = _write(tmp_path, "retired.yaml", RETIRABLE_PLUGIN)
        pre_flip_hash = _hash_text(retired)
        retired.write_text(
            RETIRABLE_PLUGIN + "state: retired\nstate_reason: superseded\n",
            encoding="utf-8",
        )
        assert _hash_text(retired) != pre_flip_hash

        # even with a baseline that records the PRE-flip hash, the retired
        # file must not surface as a candidate
        assert active.name in scan_plugin_hashes(tmp_path)
        candidates = detect_pending_candidates(tmp_path)
        assert "retired.yaml" not in candidates
        # the never-published active file IS a candidate (no baseline)
        assert "active.yaml" in candidates


class TestRetireCli:
    def test_flip_writes_state_and_preserves_comments(
        self, tmp_path: Path, capsys
    ):
        path = _write(tmp_path, "legacy.yaml", RETIRABLE_PLUGIN)
        rc = _cmd_retire(
            _ns(path=path, reason="migrated to gen_domain_taxonomy_src")
        )
        assert rc == 0
        text = path.read_text(encoding="utf-8")
        assert "state: retired" in text
        assert 'state_reason: "migrated to gen_domain_taxonomy_src"' in text
        # text-level edit: the author's header comment survives
        assert "# authored by the refinement loop" in text
        # rules content untouched
        assert "legacy-live" in text and "legacy-dead" in text

    def test_idempotent_second_run(self, tmp_path: Path, capsys):
        path = _write(tmp_path, "legacy.yaml", RETIRABLE_PLUGIN)
        assert _cmd_retire(_ns(path=path)) == 0
        capsys.readouterr()
        assert _cmd_retire(_ns(path=path)) == 0
        out = capsys.readouterr().out
        assert "already retired" in out

    def test_refuses_discarded_file(self, tmp_path: Path, capsys):
        path = _write(
            tmp_path, "rejected.yaml", RETIRABLE_PLUGIN + "state: discarded\n"
        )
        rc = _cmd_retire(_ns(path=path))
        assert rc == 1
        assert "already 'discarded'" in capsys.readouterr().err

    def test_missing_file_errors(self, tmp_path: Path, capsys):
        rc = _cmd_retire(_ns(path=tmp_path / "nope.yaml"))
        assert rc == 1
        assert "no such file" in capsys.readouterr().err

    def test_non_yaml_rejected(self, tmp_path: Path, capsys):
        txt = tmp_path / "notes.txt"
        txt.write_text("not a plugin", encoding="utf-8")
        rc = _cmd_retire(_ns(path=txt))
        assert rc == 1
        assert "not a plugin YAML" in capsys.readouterr().err

    def test_json_output_contract(self, tmp_path: Path, capsys):
        path = _write(tmp_path, "legacy.yaml", RETIRABLE_PLUGIN)
        rc = _cmd_retire(_ns(path=path, json=True, reason="test migration"))
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["rules_unloaded"] == 2
        assert payload["plugin_id"] == "gen_legacy"
        assert payload["rule_ids"] == ["legacy-dead", "legacy-live"]
        assert payload["reason"] == "test migration"

    def test_default_reason_when_omitted(self, tmp_path: Path, capsys):
        path = _write(tmp_path, "legacy.yaml", RETIRABLE_PLUGIN)
        assert _cmd_retire(_ns(path=path)) == 0
        assert 'state_reason: "superseded by migration"' in path.read_text(
            encoding="utf-8"
        )
