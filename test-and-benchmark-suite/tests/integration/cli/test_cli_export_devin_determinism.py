"""ARCH-TOOL-004: export_devin_session must render timestamps in UTC
independent of the machine timezone, and narrow maybe_json's catch."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest

_SCRIPT = REPO_ROOT / "scripts" / "export_devin_session.py"


def _load():
    spec = importlib.util.spec_from_file_location("export_devin_t004", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_parse_ts_is_utc_independent_of_local_tz() -> None:
    code = (
        "import importlib.util\n"
        "from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('ex_tz', {str(_SCRIPT)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "print(mod.parse_ts(0))\n"
        "print(mod.parse_ts(1700000000000))\n"
    )
    env = {**os.environ, "TZ": "America/New_York"}
    out = (
        subprocess.check_output([sys.executable, "-c", code], env=env, text=True)
        .strip()
        .splitlines()
    )
    assert out[0] == datetime.fromtimestamp(0, tz=timezone.utc).isoformat()
    assert out[1] == datetime.fromtimestamp(1_700_000_000, tz=timezone.utc).isoformat()


def test_maybe_json_narrows_catch(monkeypatch) -> None:
    mod = _load()
    assert mod.maybe_json('{"a": 1}') == {"a": 1}
    assert mod.maybe_json("[1, 2]") == [1, 2]
    assert mod.maybe_json("{not json") == "{not json"
    assert mod.maybe_json("plain text") == "plain text"

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected parser failure")

    monkeypatch.setattr(mod.json, "loads", _boom)
    with pytest.raises(RuntimeError):
        mod.maybe_json('{"a": 1}')
