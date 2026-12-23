"""tests/unit/suite/test_suite_skill_contracts.py — skill pack integrity."""

from __future__ import annotations

import re
from pathlib import Path

from tests.support.paths import REPO_ROOT as REPO
SKILLS = ("batho-suite",)


def _frontmatter(text: str) -> dict:
    match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert match, "missing YAML frontmatter"
    import yaml

    return yaml.safe_load(match.group(1))


def test_all_skills_exist_with_frontmatter():
    for skill in SKILLS:
        path = REPO / ".agents" / "skills" / skill / "SKILL.md"
        assert path.exists(), f"missing {path}"
        meta = _frontmatter(path.read_text(encoding="utf-8"))
        assert meta.get("name") == skill
        assert "USE" in meta.get("description", ""), "description needs USE clause"
        assert "DO NOT USE" in meta.get("description", "")
        assert meta.get("metadata", {}).get("version")


def test_skill_references_exist():
    expected = {
        "batho-suite": (
            "commands.md",
            "report-schema.md",
            "gap-rules.md",
            "scoring.md",
            "playbook.md",
            "benchmark-catalog.md",
            "budgets.md",
            "authoring.md",
            "rename-rules.md",
            "dedupe-playbook.md",
            "verification.md",
            "llm-analysis-schema.md",
            "deprecation-playbook.md",
        ),
    }
    for skill, refs in expected.items():
        for ref in refs:
            path = REPO / ".agents" / "skills" / skill / "references" / ref
            assert path.exists(), f"missing {path}"


def test_referenced_commands_exist():
    suite_skill = (REPO / ".agents" / "skills" / "batho-suite" / "SKILL.md").read_text()
    assert "python -m test-and-benchmark-suite.tools.suite" in suite_skill
    assert "python -m test-and-benchmark-suite.benchmarks" in suite_skill
    assert (REPO / "test-and-benchmark-suite" / "tools" / "suite" / "__main__.py").exists()
    assert (REPO / "test-and-benchmark-suite" / "benchmarks" / "__main__.py").exists()


def test_retired_skill_names_are_absent():
    """The four pre-unification skills were consolidated into batho-suite;
    their directories must not reappear — stale duplicates would shadow the
    routing table."""
    for retired in (
        "batho-test-suite",
        "batho-test-gaps",
        "batho-benchmark",
        "batho-test-restructure",
    ):
        assert not (REPO / ".agents" / "skills" / retired).exists(), retired


def test_llm_analysis_schema_reference_matches_validator():
    """The skill's schema reference and the deterministic validator must agree
    on the schema token — a drift between them silently breaks phase 2."""
    ref = (
        REPO / ".agents" / "skills" / "batho-suite" / "references" / "llm-analysis-schema.md"
    ).read_text(encoding="utf-8")
    assert "batho.suite.llm_analysis.v1" in ref
    import sys

    sys.path.insert(0, str(REPO / "test-and-benchmark-suite"))
    from tools.suite.llm_analysis import LLM_ANALYSIS_SCHEMA

    assert LLM_ANALYSIS_SCHEMA == "batho.suite.llm_analysis.v1"
