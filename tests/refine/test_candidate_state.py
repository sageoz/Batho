"""tests/refine/test_candidate_state.py — ME-4 public candidate-state tests.

Covers the read-only ``candidate_state`` contract: empty/missing/corrupt
journal degradation, attempt and apply_published baselines, new pending
files, no writes, and parity with ``detect_pending_candidates``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.agent_layer import (
    APPLY_PUBLISHED_OP,
    ATTEMPT_OP,
    journal_path,
)
from batho.modules.agent_layer.journal import append_journal_entries, read_journal
from batho.orchestrator.refine_loop import (
    _hash_text,
    candidate_state,
    detect_pending_candidates,
)

PLUGIN_A = "plugin_id: gen_a\nversion: 1.0.0\n"
PLUGIN_B = "plugin_id: gen_b\nversion: 1.0.0\n"


def _write_plugin(root: Path, filename: str, body: str) -> Path:
    pdir = root / ".batho" / "agent" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / filename
    path.write_text(body, encoding="utf-8")
    return path


def _seed_attempt(
    root: Path,
    *,
    plugin_hashes: dict[str, str],
    attempt_id: str = "att_base",
    entry_id: str | None = None,
) -> None:
    entry: dict = {
        "op": ATTEMPT_OP,
        "payload": {
            "attempt_id": attempt_id,
            "iteration": 0,
            "declared_target": "",
            "proposal": {
                "files": [
                    {"file": name, "sha256": digest}
                    for name, digest in sorted(plugin_hashes.items())
                ]
            },
            "inputs": {"ruleset_hashes": dict(sorted(plugin_hashes.items()))},
            "decision": {"status": "baseline", "reason": "baseline"},
            "cost": {"elapsed_min": 0.1, "llm_calls": 0},
        },
        "source_file": "test",
        "run_uuid": "",
        "member_digest": None,
        "member_ids": [],
    }
    if entry_id is not None:
        entry["entry_id"] = entry_id
    append_journal_entries(root, [entry])


def _seed_apply_published(
    root: Path,
    *,
    plugin_hashes: dict[str, str],
    entry_id: str | None = None,
) -> None:
    entry: dict = {
        "op": APPLY_PUBLISHED_OP,
        "payload": {
            "plugin_hashes": dict(sorted(plugin_hashes.items())),
            "published_files": sorted(plugin_hashes),
            "stripped_files": [],
            "source": "test",
        },
        "source_file": "test",
        "run_uuid": "",
        "member_digest": None,
        "member_ids": [],
    }
    if entry_id is not None:
        entry["entry_id"] = entry_id
    append_journal_entries(root, [entry])


def _snapshot(root: Path) -> tuple[dict[str, tuple[bytes, int]], list[str]]:
    files = {
        p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }
    dirs = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_dir()
    )
    return files, dirs


def test_missing_journal_reports_none_and_all_files_pending(tmp_path: Path) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    b_path = _write_plugin(tmp_path, "b.yaml", PLUGIN_B)
    state = candidate_state(tmp_path)
    assert state["journal_available"] is False
    assert state["plugin_dir"] == ".batho/agent/plugins"
    assert state["baseline_source"] == {"kind": "none", "hash_count": 0}
    assert state["pending_files"] == ["a.yaml", "b.yaml"]
    assert state["pending_hashes"] == {
        "a.yaml": _hash_text(a_path),
        "b.yaml": _hash_text(b_path),
    }
    assert state["pending_hashes"] == detect_pending_candidates(tmp_path)


def test_empty_journal_reports_none_and_all_files_pending(tmp_path: Path) -> None:
    _write_plugin(tmp_path, "b.yaml", PLUGIN_B)
    _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    jpath = journal_path(tmp_path)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text("", encoding="utf-8")

    state = candidate_state(tmp_path)
    assert state["journal_available"] is True
    assert state["baseline_source"] == {"kind": "none", "hash_count": 0}
    assert state["pending_files"] == ["a.yaml", "b.yaml"]
    assert state["pending_hashes"] == detect_pending_candidates(tmp_path)


def test_attempt_baseline_reports_attempt_and_no_pending(tmp_path: Path) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    _seed_attempt(
        tmp_path,
        plugin_hashes={"a.yaml": _hash_text(a_path)},
        attempt_id="att_001",
        entry_id="ent_001",
    )
    state = candidate_state(tmp_path)
    assert state["journal_available"] is True
    assert state["pending_files"] == []
    assert state["pending_hashes"] == {}
    assert state["baseline_source"]["kind"] == "attempt"
    assert state["baseline_source"]["attempt_id"] == "att_001"
    assert state["baseline_source"]["entry_id"] == "ent_001"
    assert state["baseline_source"]["hash_count"] == 1
    assert state["baseline_source"]["recorded_at"] == read_journal(tmp_path)[-1][
        "applied_at"
    ]
    assert state["pending_hashes"] == detect_pending_candidates(tmp_path)


def test_apply_published_baseline_excludes_published_and_reports_new_file(
    tmp_path: Path,
) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    hash_a = _hash_text(a_path)
    _seed_apply_published(
        tmp_path,
        plugin_hashes={"a.yaml": hash_a},
        entry_id="ent_pub",
    )
    state = candidate_state(tmp_path)
    assert state["journal_available"] is True
    assert state["baseline_source"]["kind"] == "apply_published"
    assert state["baseline_source"]["entry_id"] == "ent_pub"
    assert state["baseline_source"]["hash_count"] == 1
    assert state["baseline_source"]["recorded_at"] == read_journal(tmp_path)[-1][
        "applied_at"
    ]
    assert "attempt_id" not in state["baseline_source"]
    assert state["pending_files"] == []
    assert state["pending_hashes"] == {}

    b_path = _write_plugin(tmp_path, "b.yaml", PLUGIN_B)
    hash_b = _hash_text(b_path)
    after_new = candidate_state(tmp_path)
    assert after_new["pending_files"] == ["b.yaml"]
    assert after_new["pending_hashes"] == {"b.yaml": hash_b}
    assert after_new["baseline_source"]["kind"] == "apply_published"
    assert after_new["pending_hashes"] == detect_pending_candidates(tmp_path)


@pytest.mark.parametrize(
    "raw",
    ["not-json\n{\"broken\":\n", "[1, 2]\n", "null\n"],
)
def test_corrupt_journal_no_exception(tmp_path: Path, raw: str) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    jpath = journal_path(tmp_path)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text(raw, encoding="utf-8")

    state = candidate_state(tmp_path)
    assert state["baseline_source"]["kind"] == "none"
    assert state["baseline_source"]["hash_count"] == 0
    assert state["pending_files"] == ["a.yaml"]
    assert state["pending_hashes"] == {"a.yaml": _hash_text(a_path)}


def test_unreadable_journal_reports_unavailable_no_exception(tmp_path: Path) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    jpath = journal_path(tmp_path)
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_bytes(b"\xff\xfe\x00\x01")

    state = candidate_state(tmp_path)
    assert state["journal_available"] is False
    assert state["baseline_source"] == {"kind": "none", "hash_count": 0}
    assert state["pending_files"] == ["a.yaml"]
    assert state["pending_hashes"] == {"a.yaml": _hash_text(a_path)}


def test_candidate_state_performs_no_writes(tmp_path: Path) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    _write_plugin(tmp_path, "b.yaml", PLUGIN_B)
    _seed_attempt(
        tmp_path,
        plugin_hashes={"a.yaml": _hash_text(a_path)},
        attempt_id="att_nowrite",
    )
    before = _snapshot(tmp_path)
    state = candidate_state(tmp_path)
    after = _snapshot(tmp_path)
    assert after == before
    assert state["pending_files"] == ["b.yaml"]


def test_parity_with_detect_pending_candidates(tmp_path: Path) -> None:
    a_path = _write_plugin(tmp_path, "a.yaml", PLUGIN_A)
    b_path = _write_plugin(tmp_path, "b.yaml", PLUGIN_B)
    hash_a = _hash_text(a_path)
    hash_b = _hash_text(b_path)
    assert candidate_state(tmp_path)["pending_hashes"] == (
        detect_pending_candidates(tmp_path)
    )

    _seed_attempt(
        tmp_path,
        plugin_hashes={"a.yaml": hash_a},
        attempt_id="att_parity",
    )
    state = candidate_state(tmp_path)
    assert state["pending_hashes"] == {"b.yaml": hash_b}
    assert state["pending_hashes"] == detect_pending_candidates(tmp_path)

    _seed_apply_published(
        tmp_path,
        plugin_hashes={"a.yaml": hash_a, "b.yaml": hash_b},
    )
    state = candidate_state(tmp_path)
    assert state["pending_hashes"] == {}
    assert state["pending_hashes"] == detect_pending_candidates(tmp_path)
