"""tests/integration/suite/test_suite_report.py — static report contract."""

from __future__ import annotations

import re
from pathlib import Path

from tools.suite.analyzer import analyze
from tools.suite.report import render_report

from tests.support.paths import REPO_ROOT as REPO
SECTIONS = ("overview", "modules", "coverage-gaps", "tests", "duplicates", "benchmarks", "bench-gaps", "gaps", "backlog", "provenance", "methodology")


_CACHE: dict = {}


def _data():
    if "data" not in _CACHE:
        _CACHE["data"] = analyze(REPO, generated_at="2026-01-01T00:00:00Z")
    return _CACHE["data"]


def _render():
    if "html" not in _CACHE:
        _CACHE["html"] = render_report(_data(), generated_at="2026-01-01T00:00:00Z")
    return _CACHE["html"]


def test_report_contains_all_sections_and_embedded_data():
    html = _render()
    for section in SECTIONS:
        assert f"id='{section}'" in html or f'id="{section}"' in html, section
    assert '<script type="application/json" id="suite-data">' in html
    assert "batho.suite.data.v1" in html


def test_report_has_no_external_assets():
    html = _render()
    externals = re.findall(r'(?:src|href)\s*=\s*"(https?:)?//', html)
    assert not externals, f"external references found: {externals}"
    assert "<link" not in html, "no external stylesheets allowed"


def test_report_deterministic_with_fixed_timestamp():
    first = _render()
    second = _render()
    assert first == second


def test_report_escapes_html_in_data():
    import copy

    data = copy.deepcopy(_data())
    data["gaps"].append({
        "rule": "GAP-X", "module": "m", "severity": "low",
        "message": "<script>alert(1)</script>", "file": "", "node": "",
        "effort": "S", "recommendation": "",
    })
    html = render_report(data, generated_at="2026-01-01T00:00:00Z")
    assert "<script>alert(1)</script>" not in html.split('id="suite-data"')[0]
