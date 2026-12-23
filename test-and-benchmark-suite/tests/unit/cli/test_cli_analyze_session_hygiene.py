"""ARCH-TOOL-006: analyze_session dead import, honest determinism claim,
and simplified health formula."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from tests.support.paths import REPO_ROOT

_SCRIPT = REPO_ROOT / "scripts" / "analyze_session.py"


def _load():
    spec = importlib.util.spec_from_file_location("analyze_t006", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _finding(severity: str) -> dict:
    return {
        "detector": "D1",
        "severity": severity,
        "title": "t",
        "evidence": [],
        "rule_violated": "r",
        "root_cause": "c",
        "remedy": "m",
        "waste_estimate": "w",
    }


def test_health_formula_is_equivalent_and_readable() -> None:
    mod = _load()
    kpis = {
        "k3_error_rates": {"tool_failure_rate": 0.25},
        "k4_truncation": {"truncation_rate": 0.10},
        "k5_cache_efficiency": {"cache_hit_ratio": None},
        "k6_tool_use_efficiency": {
            "mcp_batho_calls": 10,
            "duplicate_batho_calls": 2,
        },
    }
    # 0.25*30 + 0.10*15 + 0.20*15 = 7.5 + 1.5 + 3 = 12 -> score 88
    assert mod.health_score(kpis, [])["score"] == 88

    kpis["k5_cache_efficiency"]["cache_hit_ratio"] = 0.5
    # + (1 - 0.5)*10 = +5 -> penalty 17 -> score 83
    assert mod.health_score(kpis, [])["score"] == 83

    kpis["k5_cache_efficiency"]["cache_hit_ratio"] = 0.0
    # + 10 -> penalty 22 -> score 78
    assert mod.health_score(kpis, [])["score"] == 78

    assert mod.health_score(kpis, [_finding("High")])["score"] == 73


def test_dead_ordereddict_import_removed() -> None:
    mod = _load()
    source = _SCRIPT.read_text(encoding="utf-8")
    assert "OrderedDict" not in source
    assert not hasattr(mod, "OrderedDict")


def test_determinism_claim_is_honest(tmp_path: Path) -> None:
    mod = _load()
    path = tmp_path / "sess.json"
    path.write_text(
        json.dumps(
            {
                "id": "sess-honest",
                "message_nodes": [],
                "tool_call_state": [],
            }
        ),
        encoding="utf-8",
    )
    analysis = mod.analyze_file(path, tmp_path, save=False)
    report = mod.render_report(analysis, None)

    assert "Deterministic output" not in report
    assert "identical findings" in report
    assert "generated_at" in report
