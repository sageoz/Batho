"""tests/unit/suite/test_suite_llm_analysis.py.

Validation contract for the LLM analysis artifact: strict keys, enum values,
digest staleness classification, and graceful loading of missing/corrupt files.
"""

from __future__ import annotations

import json

from tools.suite.llm_analysis import (
    LLM_ANALYSIS_SCHEMA,
    digest_status,
    load_llm_analysis,
    validate_llm_analysis,
)


def _valid_payload() -> dict:
    return {
        "schema": LLM_ANALYSIS_SCHEMA,
        "generated_at": "2026-12-22T00:00:00+00:00",
        "agent": "devin-cli",
        "input_digest": "abc123",
        "executive_summary": "Suite is green; coverage concentrated in mcp.",
        "sections": [
            {
                "id": "coverage-hotspots",
                "title": "Coverage hotspots",
                "narrative": "The tools_impl legacy surface drives the gap.",
                "tone": "warning",
                "evidence_refs": ["GAP-COV-003"],
            }
        ],
        "triage": [
            {
                "subject": "cold_build budget miss",
                "verdict": "noise",
                "reasoning": "single spike on shared runner",
            }
        ],
        "future_scope": [
            {
                "title": "shard coverage lane",
                "rationale": "coverage job is the PR critical path",
                "impact": "2 min faster PRs",
                "effort": "M",
            }
        ],
        "deprecation_proposals": [
            {"target": "batho/mcp/tools_impl/common.py", "evidence": "zero callers"}
        ],
    }


def test_valid_payload_passes():
    assert validate_llm_analysis(_valid_payload()) == []


def test_minimal_payload_passes():
    payload = {
        "schema": LLM_ANALYSIS_SCHEMA,
        "generated_at": "2026-12-22T00:00:00+00:00",
        "agent": "devin-cli",
        "executive_summary": "short",
    }
    assert validate_llm_analysis(payload) == []


def test_wrong_schema_rejected():
    payload = _valid_payload()
    payload["schema"] = "batho.suite.llm_analysis.v0"
    errors = validate_llm_analysis(payload)
    assert any("$.schema" in error for error in errors)


def test_unknown_top_key_rejected():
    payload = _valid_payload()
    payload["hallucinated"] = True
    errors = validate_llm_analysis(payload)
    assert any("unknown key 'hallucinated'" in error for error in errors)


def test_missing_required_key_rejected():
    payload = _valid_payload()
    del payload["executive_summary"]
    errors = validate_llm_analysis(payload)
    assert any("executive_summary" in error for error in errors)


def test_section_tone_enum_enforced():
    payload = _valid_payload()
    payload["sections"][0]["tone"] = "angry"
    errors = validate_llm_analysis(payload)
    assert any("tone" in error for error in errors)


def test_section_duplicate_ids_rejected():
    payload = _valid_payload()
    payload["sections"].append(dict(payload["sections"][0]))
    errors = validate_llm_analysis(payload)
    assert any("duplicate section id" in error for error in errors)


def test_section_evidence_refs_must_be_strings():
    payload = _valid_payload()
    payload["sections"][0]["evidence_refs"] = ["GAP-COV-003", 42]
    errors = validate_llm_analysis(payload)
    assert any("evidence_refs" in error for error in errors)


def test_triage_verdict_enum_enforced():
    payload = _valid_payload()
    payload["triage"][0]["verdict"] = "maybe"
    errors = validate_llm_analysis(payload)
    assert any("verdict" in error for error in errors)


def test_future_effort_enum_enforced():
    payload = _valid_payload()
    payload["future_scope"][0]["effort"] = "XL"
    errors = validate_llm_analysis(payload)
    assert any("effort" in error for error in errors)


def test_empty_input_digest_rejected():
    payload = _valid_payload()
    payload["input_digest"] = ""
    errors = validate_llm_analysis(payload)
    assert any("input_digest" in error for error in errors)


def test_digest_status_classification():
    payload = {"input_digest": "aaa"}
    assert digest_status(payload, "aaa") == "current"
    assert digest_status(payload, "bbb") == "stale"
    assert digest_status({}, "aaa") == "unknown"


def test_load_missing_file_returns_none(tmp_path):
    payload, errors = load_llm_analysis(tmp_path / "absent.json")
    assert payload is None
    assert errors == []


def test_load_corrupt_file_reports_error(tmp_path):
    path = tmp_path / "llm-analysis.json"
    path.write_text("{not json", encoding="utf-8")
    payload, errors = load_llm_analysis(path)
    assert payload is None
    assert errors and "invalid JSON" in errors[0]


def test_load_valid_file_roundtrip(tmp_path):
    path = tmp_path / "llm-analysis.json"
    path.write_text(json.dumps(_valid_payload()), encoding="utf-8")
    payload, errors = load_llm_analysis(path)
    assert errors == []
    assert payload["agent"] == "devin-cli"
