"""ARCH-TOOL-005: analyze_session isolates every per-file failure and
continues analyzing the remaining inputs."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from tests.support.paths import REPO_ROOT

_SCRIPT = REPO_ROOT / "scripts" / "analyze_session.py"

_VALID_EXPORT = {
    "id": "sess-good",
    "message_nodes": [
        {
            "node_id": "n1",
            "created_at": 1700000000000,
            "chat_message": {
                "role": "user",
                "message_id": "m1",
                "metadata": {"is_user_input": True},
            },
        }
    ],
    "tool_call_state": [],
}


def _load():
    spec = importlib.util.spec_from_file_location("analyze_t005", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_bad_inputs_do_not_abort_batch(tmp_path: Path, capsys) -> None:
    mod = _load()
    good = tmp_path / "good.json"
    good.write_text(json.dumps(_VALID_EXPORT), encoding="utf-8")

    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe\x00\x80not-utf8")

    malformed = tmp_path / "malformed.json"
    malformed.write_text(
        json.dumps({"id": "bad", "message_nodes": [123], "tool_call_state": []}),
        encoding="utf-8",
    )

    directory = tmp_path / "a-directory"
    directory.mkdir()

    out_dir = tmp_path / "analysis"
    rc = mod.main(
        [
            str(binary),
            str(malformed),
            str(directory),
            str(good),
            "--out-dir",
            str(out_dir),
        ]
    )
    captured = capsys.readouterr()

    assert rc == 2
    assert "failed to analyze" in captured.err
    assert "=== sess-good" in captured.out
    saved = list(out_dir.glob("analysis_sess-good_*.json"))
    assert saved, "valid input was not analyzed/saved after bad inputs"
