"""batho-calibrate runtime — graph-quality profiling, rule fitness scoring,
and plugin fixture gating.

Moved in-repo so `batho build`/`patch` emit `enrich_profile` + `enrich_score`
+ `community_review` run-artifact rows, `.batho/report/overview.md`, and
`.batho/review/review.md` automatically, and `batho plugins validate` runs
the fixture gate — the agent skill stays a thin consumer (reads report
files, calls CLI verbs) with no batho imports.
"""

from batho.modules.enrich.community_review import (
    build_community_review_bundle,
    render_community_section,
)
from batho.modules.enrich.fixture_gate import (
    fixture_gate,
    load_gate_builtins,
    load_gate_sample_graph,
)
from batho.modules.enrich.gap_report import (
    build_gap_report,
    render_gaps_section,
    render_overview_md,
)
from batho.modules.enrich.report import collect_enrich_artifacts, write_enrich_reports
from batho.modules.enrich.scoring import build_score_report, render_fitness_section

__all__ = [
    "build_gap_report",
    "render_overview_md",
    "render_gaps_section",
    "build_score_report",
    "render_fitness_section",
    "build_community_review_bundle",
    "render_community_section",
    "fixture_gate",
    "load_gate_builtins",
    "load_gate_sample_graph",
    "collect_enrich_artifacts",
    "write_enrich_reports",
]
