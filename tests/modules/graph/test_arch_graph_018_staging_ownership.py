"""ARCH-GRAPH-018 regression tests: ArrowGraph staging ownership."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder.arrow_graph import ArrowGraph


def _entity(name: str) -> Entity:
    return Entity(
        type=EntityType.FUNCTION,
        name=name,
        file="a.py",
        start_line=1,
        end_line=1,
        id_override=f"e-{name}",
    )


def test_arch_graph_018_second_live_instance_same_dir_fails_fast(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    g1 = ArrowGraph(staging_dir=staging, flush_rows=1)
    g1.add_entity(_entity("first"))
    assert (staging / "entities.stream.arrow").exists()
    try:
        with pytest.raises(RuntimeError, match="already in use"):
            ArrowGraph(staging_dir=staging, flush_rows=1)
        # The live instance keeps its stream file and data.
        assert (staging / "entities.stream.arrow").exists()
        assert g1.get_entity("e-first") is not None
        assert len(g1) == 1
    finally:
        g1.close()
    # Once released, the same directory can be claimed again.
    g3 = ArrowGraph(staging_dir=staging)
    g3.add_entity(_entity("third"))
    assert g3.get_entity("e-third") is not None
    g3.close()


def test_arch_graph_018_stale_artifacts_cleaned_without_live_owner(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "entities.stream.arrow").write_bytes(b"corrupt stale stream")
    (staging / "foreign.txt").write_text("keep", encoding="utf-8")
    (staging / ".arrow_graph_owner").write_text(
        json.dumps({"pid": 2_000_000_000, "token": "dead"}), encoding="utf-8"
    )

    g = ArrowGraph(staging_dir=staging)
    try:
        assert not (staging / "entities.stream.arrow").exists()
        g.add_entity(_entity("fresh"))
        assert g.get_entity("e-fresh") is not None
    finally:
        g.close()
    # Pre-existing foreign content is never removed.
    assert (staging / "foreign.txt").read_text(encoding="utf-8") == "keep"


def test_arch_graph_018_live_foreign_owner_pid_blocks_claim(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (staging / ".arrow_graph_owner").write_text(
            json.dumps({"pid": proc.pid, "token": "live-other-process"}),
            encoding="utf-8",
        )
        with pytest.raises(RuntimeError, match="already in use"):
            ArrowGraph(staging_dir=staging)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_arch_graph_018_same_process_owner_file_is_stale_when_unregistered(
    tmp_path: Path,
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / ".arrow_graph_owner").write_text(
        json.dumps({"pid": os.getpid(), "token": "previous-crashed-instance"}),
        encoding="utf-8",
    )
    g = ArrowGraph(staging_dir=staging)
    g.add_entity(_entity("ok"))
    assert g.get_entity("e-ok") is not None
    g.close()
