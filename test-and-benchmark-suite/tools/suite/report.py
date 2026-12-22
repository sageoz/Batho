"""tools/suite/report.py — single-file static HTML report assembly.

Renders ``suite-data.json`` into one self-contained enterprise dashboard:
inline CSS, inline JS, embedded data, inline SVG icons, no external assets.
Two content planes share the frame but never mix: deterministic machine data
(no badge) and LLM-authored analysis (persistently badged, only rendered when
``llm-analysis.json`` validates against ``batho.suite.llm_analysis.v1``).
Output is deterministic for identical input data + generated-at + LLM artifact.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

from .gaps import DEFERRED_RULES
from .llm_analysis import digest_status, load_llm_analysis

STATIC_DIR = Path(__file__).parent / "static"

SEVERITIES = ["critical", "high", "medium", "low"]

ICONS = {
    "gauge": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z"/><path d="M12 12l4.5-4.5"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/></svg>',
    "grid": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>',
    "shield": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    "beaker": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M10 2v7L4.5 19a2 2 0 0 0 1.8 3h11.4a2 2 0 0 0 1.8-3L14 9V2"/><path d="M8.5 2h7"/><path d="M7 16h10"/></svg>',
    "copy": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
    "trash": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
    "pulse": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>',
    "spark": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M12 3v3m0 12v3M5.6 5.6l2.2 2.2m8.4 8.4 2.2 2.2M3 12h3m12 0h3M5.6 18.4l2.2-2.2m8.4-8.4 2.2-2.2"/></svg>',
    "doc": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M16 13H8m8 4H8m8-8H8"/></svg>',
    "layers": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="15" height="15"><path d="M12 2 2 7l10 5 10-5-10-5z"/><path d="m2 17 10 5 10-5"/><path d="m2 12 10 5 10-5"/></svg>',
    "moon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>',
    "sun": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="14" height="14"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4m11.4-11.4 1.4-1.4"/></svg>',
    "logo": '<svg viewBox="0 0 24 24" fill="none" stroke="#3b82f6" stroke-width="2" width="22" height="22"><path d="M12 2 2 7l10 5 10-5-10-5z"/><path d="m2 17 10 5 10-5"/><path d="m2 12 10 5 10-5"/></svg>',
}


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def chip(text: str, cls: str = "") -> str:
    return f'<span class="chip {esc(cls)}">{esc(text)}</span>'


def bar(pct: float, width: int = 90) -> str:
    cls = (
        "bar-fill-good"
        if pct >= 70
        else ("bar-fill-warn" if pct >= 40 else "bar-fill-bad")
    )
    return f'<div class="bar" style="width:{width}px"><div class="{cls}" style="width:{min(100, max(0, pct))}%"></div></div>'


def render_kpi(label: str, value: str, cls: str = "") -> str:
    return f'<div class="kpi {cls}"><div class="v">{esc(value)}</div><div class="l">{esc(label)}</div></div>'


def md_lite(text: str) -> str:
    """Minimal safe markdown: escape everything, then restore a small formatting
    subset (headers, bold, italic, code, lists, paragraphs). No raw HTML ever
    survives — the input is agent-authored and therefore untrusted."""
    escaped = esc(text)
    blocks: list[str] = []
    for chunk in re.split(r"\n\s*\n", escaped):
        chunk = chunk.strip()
        if not chunk:
            continue
        lines = chunk.splitlines()

        def inline(segment: str) -> str:
            segment = re.sub(r"`([^`]+)`", r"<code>\1</code>", segment)
            segment = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", segment)
            segment = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<em>\1</em>", segment)
            return segment

        if all(line.lstrip().startswith(("- ", "* ")) for line in lines):
            items = "".join(
                f"<li>{inline(line.lstrip()[2:])}</li>" for line in lines
            )
            blocks.append(f"<ul>{items}</ul>")
        elif all(re.match(r"^\d+[.)]\s", line.lstrip()) for line in lines):
            items = "".join(
                f"<li>{inline(re.sub(r'^\d+[.)]\s+', '', line.lstrip()))}</li>"
                for line in lines
            )
            blocks.append(f"<ol>{items}</ol>")
        elif chunk.startswith("#"):
            level = min(len(chunk) - len(chunk.lstrip("#")), 4)
            body = chunk.lstrip("#").strip()
            blocks.append(f"<h{max(level, 4)}>{inline(body)}</h{max(level, 4)}>")
        else:
            blocks.append(f"<p>{inline(' '.join(lines))}</p>")
    return "".join(blocks)


def sparkline(values: list[float], width: int = 90, height: int = 22) -> str:
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    step = width / (len(values) - 1)
    points = " ".join(
        f"{round(i * step, 1)},{round(height - 2 - (v - lo) / span * (height - 5), 1)}"
        for i, v in enumerate(values)
    )
    return (
        f'<svg class="spark" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<polyline points="{points}" fill="none" stroke="var(--accent-strong)" stroke-width="1.5"/></svg>'
    )


def load_benchmark_history(path: Path | None) -> dict[str, list[float]]:
    """Latest value per workload per run, in run order — for trend sparklines."""
    if path is None or not path.exists():
        return {}
    series: dict[str, list[float]] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                run = json.loads(line)
            except json.JSONDecodeError:
                continue
            for result in run.get("results", []):
                value = result.get("value")
                if isinstance(value, (int, float)):
                    series.setdefault(str(result.get("id", "")), []).append(float(value))
    except OSError:
        return {}
    return {key: vals[-12:] for key, vals in sorted(series.items())}


# ---------------------------------------------------------------------------
# section builders
# ---------------------------------------------------------------------------


def build_executive(
    summary: dict[str, Any],
    modules: dict[str, dict[str, Any]],
    gaps: list[dict[str, Any]],
    benchmarks: list[dict[str, Any]],
    deadcode: dict[str, Any],
    llm_block: str,
) -> str:
    pass_rate = summary.get("pass_rate", 0.0)
    cov = summary.get("coverage_line_pct", 0.0)
    bench_passed = summary.get("benchmark_summary", {}).get("passed", 0)
    bench_total = summary.get("benchmark_summary", {}).get("total", 0)
    open_gaps = sum(summary.get("gap_counts", {}).values())
    dead_summary = deadcode.get("summary", {}) if deadcode else {}
    dead_total = sum(
        int(dead_summary.get(key, 0))
        for key in ("zero_caller_nonpublic", "zero_caller_public", "test_only_symbol")
    )

    def hp(cls: str) -> str:
        return cls

    health = f"""
<div class="exec-health">
  <div class="health-pill {hp('good' if pass_rate >= 95 else ('warn' if pass_rate >= 80 else 'bad'))}"><span class="hp-v">{pass_rate}%</span><span class="hp-l">pass rate</span></div>
  <div class="health-pill {hp('good' if cov >= 70 else ('warn' if cov >= 50 else 'bad'))}"><span class="hp-v">{cov}%</span><span class="hp-l">line coverage</span></div>
  <div class="health-pill {hp('good' if bench_total and bench_passed == bench_total else ('warn' if bench_passed else 'bad'))}"><span class="hp-v">{bench_passed}/{bench_total}</span><span class="hp-l">benchmarks</span></div>
  <div class="health-pill {hp('warn' if open_gaps else 'good')}"><span class="hp-v">{open_gaps}</span><span class="hp-l">open gaps</span></div>
  <div class="health-pill {hp('warn' if dead_total else 'good')}"><span class="hp-v">{dead_total}</span><span class="hp-l">dead-code candidates</span></div>
  <div class="health-pill"><span class="hp-v">{summary.get('tests_total', 0)}</span><span class="hp-l">tests</span></div>
</div>"""

    # benchmark report card
    bench_rows: list[str] = []
    for b in benchmarks:
        budget = b.get("budget", {})
        status = str(b.get("status", ""))
        bench_rows.append(
            f"<tr><td class='mono'>{esc(b.get('id', ''))}</td>"
            f"<td data-v='{b.get('value', 0)}'>{b.get('value', 0)} {esc(b.get('unit', ''))}</td>"
            f"<td class='mono'>{esc(budget.get('op', ''))} {esc(budget.get('value', ''))}</td>"
            f"<td data-v='{esc(status)}'>{chip(status, status)}</td></tr>"
        )
    bench_card = (
        "<table><thead><tr><th>workload</th><th data-sort='num'>value</th><th>budget</th><th>status</th></tr></thead><tbody>"
        + "".join(bench_rows)
        + "</tbody></table>"
        if bench_rows
        else '<div class="empty-note">no benchmark results in this input</div>'
    )

    # benchmark gaps + coverage of benchmarks
    bench_gaps = [g for g in gaps if g["rule"].startswith("GAP-BENCH")]
    bench_gap_html = (
        "".join(
            f"<tr><td class='mono'>{esc(g.get('module') or '—')}</td><td class='mono'>{esc(g['rule'])}</td>"
            f"<td>{esc(g['message'])}</td></tr>"
            for g in bench_gaps
        )
        or "<tr><td colspan='3' class='count-note'>no benchmark gaps open</td></tr>"
    )
    bench_cov_rows: list[str] = []
    for module_id, entry in sorted(modules.items()):
        status = entry.get("benchmark_status", "none")
        if entry.get("benchmark_required") or status != "none":
            cls = {"covered": "pass", "partial": "skip", "none": "fail"}.get(status, "skip")
            bench_cov_rows.append(
                f"<tr><td class='mono'>{esc(module_id)}</td><td data-v='{esc(status)}'>{chip(status, cls)}</td>"
                f"<td class='mono'>{esc(', '.join(entry.get('benchmarks', [])) or '—')}</td></tr>"
            )
    bench_cov_html = (
        "<table><thead><tr><th>module</th><th>status</th><th>benchmarks</th></tr></thead><tbody>"
        + "".join(bench_cov_rows)
        + "</tbody></table>"
        if bench_cov_rows
        else '<div class="empty-note">no module benchmark requirements</div>'
    )

    # unit/integration coverage card
    type_counts = summary.get("type_counts", {})
    type_rows = "".join(
        f"<tr><td>{chip(t, t)}</td><td data-v='{type_counts.get(t, 0)}'>{type_counts.get(t, 0)}</td>"
        f"<td data-v='{round(type_counts.get(t, 0) * 100 / max(1, sum(type_counts.values())), 1)}'>"
        f"{round(type_counts.get(t, 0) * 100 / max(1, sum(type_counts.values())), 1)}%</td></tr>"
        for t in ("unit", "integration", "benchmark")
    )
    deficit_rows = "".join(
        f"<tr><td class='mono'>{esc(module_id)}</td><td data-v='{entry.get('line_pct') or 0}'>"
        f"{bar(entry['line_pct'])} {entry['line_pct']}%</td>"
        f"<td data-v='{entry.get('coverage_floor', 0)}'>{entry.get('coverage_floor', 0)}%</td></tr>"
        for module_id, entry in sorted(modules.items())
        if entry.get("line_pct") is not None and entry.get("line_pct", 100) < entry.get("coverage_floor", 0)
    ) or "<tr><td colspan='3' class='count-note'>no modules below their coverage floor</td></tr>"

    # dead code / deprecation removal card
    dead_rows: list[str] = []
    if deadcode:
        high_conf = [
            f for f in deadcode.get("findings", []) if f.get("confidence") == "high"
        ][:8]
        dead_rows = [
            f"<tr><td class='mono'>{esc(f['name'])}</td><td class='mono'>{esc(f['file'])}:{f.get('line', 0)}</td>"
            f"<td>{chip(f['kind'].replace('_', ' '), 'low')}</td></tr>"
            for f in high_conf
        ]
    dead_table = (
        "<table><thead><tr><th>symbol</th><th>location</th><th>kind</th></tr></thead><tbody>"
        + ("".join(dead_rows) or "<tr><td colspan='3' class='count-note'>no high-confidence removal candidates</td></tr>")
        + "</tbody></table>"
    )
    dead_stats = (
        f"<div class='count-note' style='margin-bottom:8px'>"
        f"zero-caller non-public: <strong>{dead_summary.get('zero_caller_nonpublic', 0)}</strong> · "
        f"public review queue: <strong>{dead_summary.get('zero_caller_public', 0)}</strong> · "
        f"test-only: <strong>{dead_summary.get('test_only_symbol', 0)}</strong> · "
        f"deprecated markers: <strong>{dead_summary.get('deprecated_markers', 0)}</strong> · "
        f"test pins: <strong>{dead_summary.get('unconditional_test_pins', 0)}</strong>"
        f"</div>"
        if deadcode
        else '<div class="empty-note">dead-code analysis not in this input — run <code>python -m test-and-benchmark-suite.tools.suite deadcode</code> then analyze</div>'
    )

    return f"""
<div class="exec-grid">
  <div class="exec-card span-12"><h3>suite health</h3>{health}</div>
  {llm_block}
  <div class="exec-card span-6"><h3>benchmark report</h3>{bench_card}</div>
  <div class="exec-card span-6"><h3>benchmark gaps ({len(bench_gaps)})</h3>
    <table><thead><tr><th>module</th><th>rule</th><th>evidence</th></tr></thead><tbody>{bench_gap_html}</tbody></table></div>
  <div class="exec-card span-4"><h3>test type coverage</h3>
    <table><thead><tr><th>type</th><th data-sort='num'>tests</th><th data-sort='num'>share</th></tr></thead><tbody>{type_rows}</tbody></table></div>
  <div class="exec-card span-4"><h3>modules below coverage floor</h3>
    <table><thead><tr><th>module</th><th>coverage</th><th data-sort='num'>floor</th></tr></thead><tbody>{deficit_rows}</tbody></table></div>
  <div class="exec-card span-4"><h3>benchmark coverage</h3>{bench_cov_html}</div>
  <div class="exec-card span-12"><h3>deprecation &amp; dead-code removal</h3>{dead_stats}{dead_table}</div>
</div>"""


def build_llm_sections(llm_payload: dict[str, Any] | None, errors: list[str], suite_digest: str) -> tuple[str, str]:
    """Returns (intelligence_section_html, executive_ai_block_html)."""
    if llm_payload is None and not errors:
        empty = """
<div class="panel"><h3>AI analysis layer</h3>
<div class="empty-note">no LLM analysis artifact — generate one with the
<code>batho-suite</code> skill phase 2, writing
<code>reports/suite/llm-analysis.json</code>, then re-run
<code>python -m test-and-benchmark-suite.tools.suite report</code></div></div>"""
        return empty, ""

    if errors:
        rows = "".join(f"<li class='mono'>{esc(e)}</li>" for e in errors[:12])
        invalid = f"""
<div class="panel"><h3>AI analysis layer — invalid artifact</h3>
<span class="ai-badge invalid">{ICONS['spark']} invalid artifact</span>
<div class="ai-narrative"><p>the LLM analysis artifact failed validation and was not rendered:</p><ul>{rows}</ul></div></div>"""
        return invalid, ""

    assert llm_payload is not None
    status = digest_status(llm_payload, suite_digest)
    badge_cls = "stale" if status == "stale" else ""
    badge_text = {
        "current": "AI-generated · non-deterministic",
        "stale": "AI-generated · STALE — input digest mismatch",
        "unknown": "AI-generated · input digest unrecorded",
    }[status]
    agent = esc(llm_payload.get("agent", "unknown agent"))
    generated = esc(llm_payload.get("generated_at", ""))

    def section_html(sec: dict[str, Any]) -> str:
        tone = sec.get("tone", "info")
        refs = "".join(
            f"<span class='evidence-ref'>{esc(r)}</span>" for r in sec.get("evidence_refs", [])
        )
        refs_html = f"<div style='margin-top:8px'>{refs}</div>" if refs else ""
        return f"""
<div class="ai-section" style="margin-bottom:16px">
  <div class="ai-tone-strip {esc(tone)}"></div>
  <h3>{esc(sec.get('title', ''))}</h3>
  <div class="ai-narrative">{md_lite(sec.get('narrative', ''))}</div>
  {refs_html}
</div>"""

    sections = "".join(section_html(sec) for sec in llm_payload.get("sections", []))

    triage_rows = "".join(
        f"<tr><td>{esc(t.get('subject', ''))}</td><td>{chip(t.get('verdict', ''), 'skip' if t.get('verdict') in ('noise', 'flake') else 'bad')}</td>"
        f"<td>{esc(t.get('reasoning', ''))}</td></tr>"
        for t in llm_payload.get("triage", [])
    )
    triage_html = (
        f"<div class='ai-panel'><span class='ai-badge'>{ICONS['spark']} triage</span><h3>triage verdicts</h3>"
        f"<table><thead><tr><th>subject</th><th>verdict</th><th>reasoning</th></tr></thead><tbody>{triage_rows}</tbody></table></div>"
        if triage_rows
        else ""
    )

    future_rows = "".join(
        f"<tr><td>{esc(f.get('title', ''))}</td><td>{esc(f.get('rationale', ''))}</td>"
        f"<td>{esc(f.get('impact', ''))}</td><td>{chip(f.get('effort', ''), 'effort')}</td></tr>"
        for f in llm_payload.get("future_scope", [])
    )
    future_html = (
        f"<div class='ai-panel'><span class='ai-badge'>{ICONS['spark']} roadmap</span><h3>future scope &amp; improvements</h3>"
        f"<table><thead><tr><th>proposal</th><th>rationale</th><th>impact</th><th>effort</th></tr></thead><tbody>{future_rows}</tbody></table></div>"
        if future_rows
        else ""
    )

    deprecation_rows = "".join(
        f"<tr><td class='mono'>{esc(d.get('target', ''))}</td><td>{esc(d.get('evidence', ''))}</td><td>{esc(d.get('risk', ''))}</td></tr>"
        for d in llm_payload.get("deprecation_proposals", [])
    )
    deprecation_html = (
        f"<div class='ai-panel'><span class='ai-badge'>{ICONS['spark']} removal proposals</span><h3>deprecation proposals</h3>"
        f"<table><thead><tr><th>target</th><th>evidence</th><th>risk</th></tr></thead><tbody>{deprecation_rows}</tbody></table></div>"
        if deprecation_rows
        else ""
    )

    intelligence = f"""
<div class="ai-panel">
  <span class="ai-badge {badge_cls}">{ICONS['spark']} {badge_text}</span>
  <div class="ai-meta">agent: {agent} · generated: {generated}</div>
  <div class="ai-narrative">{md_lite(llm_payload.get('executive_summary', ''))}</div>
</div>
{sections and f"<div class='ai-panel'><span class='ai-badge {badge_cls}'>{ICONS['spark']} analysis sections</span>{sections}</div>"}
{triage_html}
{future_html}
{deprecation_html}"""

    executive_block = f"""
  <div class="exec-card span-12" style="border-color: var(--ai-border); background: var(--ai-bg)">
    <span class="ai-badge {badge_cls}">{ICONS['spark']} {badge_text}</span>
    <div class="ai-narrative">{md_lite(llm_payload.get('executive_summary', ''))}</div>
  </div>"""
    return intelligence, executive_block


def render_report(
    data: dict[str, Any],
    *,
    generated_at: str | None = None,
    llm_path: Path | None = None,
    history_path: Path | None = None,
) -> str:
    css = (STATIC_DIR / "report.css").read_text(encoding="utf-8")
    js = (STATIC_DIR / "report.js").read_text(encoding="utf-8")
    summary: dict[str, Any] = data.get("summary", {})
    modules: dict[str, dict[str, Any]] = data.get("modules", {})
    gaps: list[dict[str, Any]] = data.get("gaps", [])
    files: list[dict[str, Any]] = data.get("files", [])
    benchmarks: list[dict[str, Any]] = data.get("benchmarks", [])
    deadcode: dict[str, Any] = data.get("deadcode", {})
    findings: dict[str, Any] = summary.get("findings", {})
    ts = generated_at or str(data.get("generated_at", ""))
    suite_digest = str(data.get("data_digest", ""))
    history = load_benchmark_history(history_path)

    llm_payload: dict[str, Any] | None = None
    llm_errors: list[str] = []
    if llm_path is not None:
        llm_payload, llm_errors = load_llm_analysis(llm_path)
    intelligence_html, executive_ai_block = build_llm_sections(
        llm_payload, llm_errors, suite_digest
    )

    # ---------- overview ----------
    pass_rate = summary.get("pass_rate", 0.0)
    cov = summary.get("coverage_line_pct", 0.0)
    failed = summary.get("failed", 0)
    kpis = "".join(
        [
            render_kpi("tests collected", str(summary.get("tests_total", 0))),
            render_kpi(
                "pass rate",
                f"{pass_rate}%",
                "good" if pass_rate >= 95 else ("warn" if pass_rate >= 80 else "bad"),
            ),
            render_kpi("failed", str(failed), "bad" if failed else "good"),
            render_kpi(
                "line coverage",
                f"{cov}%",
                "good" if cov >= 70 else ("warn" if cov >= 50 else "bad"),
            ),
            render_kpi("test files", str(summary.get("test_files", 0))),
            render_kpi("open gaps", str(sum(summary.get("gap_counts", {}).values()))),
            render_kpi(
                "benchmarks",
                f"{summary.get('benchmark_summary', {}).get('passed', 0)}/{summary.get('benchmark_summary', {}).get('total', 0)} pass",
            ),
            render_kpi(
                "findings mapped",
                f"{findings.get('mapped', 0)}/{findings.get('total', 0)}",
                "warn" if findings.get("unmapped") else "good",
            ),
        ]
    )

    type_counts: dict[str, int] = summary.get("type_counts", {})
    type_durations: dict[str, float] = summary.get("type_durations_ms", {})
    total_tests = max(1, sum(type_counts.values()))
    type_rows: list[str] = []
    for t in ("unit", "integration", "benchmark"):
        count = type_counts.get(t, 0)
        dur = type_durations.get(t, 0.0)
        pct = round(100 * count / total_tests, 1)
        type_rows.append(
            f"<tr><td>{chip(t, t)}</td><td data-v='{count}'>{count}</td><td data-v='{pct}'>{bar(pct)} {pct}%</td>"
            f"<td data-v='{dur}'>{round(dur / 1000, 1)} s</td></tr>"
        )
    type_table = (
        "<table><thead><tr><th>type</th><th data-sort='num'>tests</th><th>share</th><th data-sort='num'>duration</th></tr></thead><tbody>"
        + "".join(type_rows)
        + "</tbody></table>"
    )

    risk_rows: list[str] = []
    for module_id, entry in sorted(
        modules.items(), key=lambda kv: (-kv[1].get("risk_score", 0), kv[0])
    )[:8]:
        score = entry.get("risk_score", 0)
        color = "red" if score >= 60 else ("yellow" if score >= 30 else "green")
        risk_rows.append(
            f"<tr><td class='mono'>{esc(module_id)}</td><td data-v='{score}' class='risk-cell' style='color:var(--{color})'>{score}</td>"
            f"<td data-v='{entry.get('line_pct') or 0}'>{(bar(entry['line_pct']) + ' ' + str(entry['line_pct']) + '%') if entry.get('line_pct') is not None else '<span class=count-note>n/a</span>'}</td>"
            f"<td data-v='{entry['tests']['total']}'>{entry['tests']['total']}</td>"
            f"<td>{len(entry.get('gap_ids', []))} rules</td></tr>"
        )
    risk_table = (
        "<table><thead><tr><th>module</th><th data-sort='num'>risk</th><th>coverage</th><th data-sort='num'>tests</th><th>gap rules</th></tr></thead><tbody>"
        + "".join(risk_rows)
        + "</tbody></table>"
    )

    # ---------- modules matrix ----------
    mod_rows: list[str] = []
    for module_id, entry in sorted(modules.items()):
        t = entry["tests"]
        bench_badges = (
            " ".join(chip(b, "benchmark") for b in entry.get("benchmarks", []))
            or '<span class="count-note">—</span>'
        )
        mod_rows.append(
            f"<tr><td class='mono'>{esc(module_id)}</td>"
            f"<td>{chip(entry.get('criticality', ''), '')}</td>"
            f"<td data-v='{entry.get('risk_score', 0)}' class='risk-cell'>{entry.get('risk_score', 0)}</td>"
            f"<td data-v='{entry.get('line_pct') or 0}'>{(bar(entry['line_pct']) + ' ' + str(entry['line_pct']) + '%') if entry.get('line_pct') is not None else '<span class=count-note>n/a</span>'}</td>"
            f"<td data-v='{entry.get('coverage_floor', 0)}'>{entry.get('coverage_floor', 0)}%</td>"
            f"<td data-v='{entry.get('missing_lines', 0)}'>{entry.get('missing_lines', 0)}</td>"
            f"<td data-v='{t.get('unit', 0)}'>{t.get('unit', 0)}</td>"
            f"<td data-v='{t.get('integration', 0)}'>{t.get('integration', 0)}</td>"
            f"<td data-v='{t.get('benchmark', 0)}'>{t.get('benchmark', 0)}</td>"
            f"<td data-v='{entry.get('test_files', 0)}'>{entry.get('test_files', 0)}</td>"
            f"<td data-v='{entry.get('p95_test_duration_ms', 0)}'>{entry.get('p95_test_duration_ms', 0)}</td>"
            f"<td>{bench_badges}</td></tr>"
        )
    modules_table = f"""
<div class="table-wrap"><table id='modules-table'><thead><tr>
<th>module</th><th>criticality</th><th data-sort='num'>risk</th><th>coverage</th><th data-sort='num'>floor</th><th data-sort='num'>missing lines</th>
<th data-sort='num'>unit</th><th data-sort='num'>integ</th><th data-sort='num'>bench</th><th data-sort='num'>files</th><th data-sort='num'>p95 ms</th><th>benchmarks</th>
</tr></thead><tbody>{''.join(mod_rows)}</tbody></table></div>"""

    # ---------- gaps ----------
    gap_rows: list[str] = []
    for g in gaps:
        gap_rows.append(
            f"<tr><td data-v='{esc(g['severity'])}'>{chip(g['severity'], g['severity'])}</td>"
            f"<td class='mono'>{esc(g['rule'])}</td><td class='mono'>{esc(g['module'] or '—')}</td>"
            f"<td>{esc(g['message'])}</td><td class='mono'>{esc((g.get('file') or '')[:90])}</td>"
            f"<td>{chip(g.get('effort', ''), 'effort')}</td><td>{esc(g.get('recommendation', ''))}</td></tr>"
        )
    gaps_table = f"""
<div class="filter-row">
  <input data-filter="gaps-table" placeholder="filter gaps…"/>
  <select data-filter="gaps-table" data-col="0"><option value="">all severities</option>{''.join(f'<option value="{s}">{s}</option>' for s in SEVERITIES)}</select>
  <span class="count-note" data-for="gaps-table">{len(gap_rows)} rows</span>
</div>
<div class="table-wrap"><table id="gaps-table"><thead><tr><th>severity</th><th>rule</th><th>module</th><th>finding</th><th>file</th><th>effort</th><th>recommendation</th></tr></thead>
<tbody>{''.join(gap_rows)}</tbody></table></div>"""

    # ---------- test inventory ----------
    file_rows: list[str] = []
    for f in files:
        file_rows.append(
            f"<tr><td class='mono'>{esc(f['file'])}</td><td data-v='{esc(f['type'])}'>{chip(f['type'], f['type'])}</td>"
            f"<td class='mono'>{esc(f['module'])}</td><td data-v='{f['tests']}'>{f['tests']}</td><td data-v='{f['loc']}'>{f['loc']}</td>"
            f"<td data-v='{len(f.get('finding_ids', []))}'>{len(f.get('finding_ids', []))}</td></tr>"
        )
    tests_table = f"""
<div class="filter-row">
  <input data-filter="tests-table" placeholder="filter files…"/>
  <select data-filter="tests-table" data-col="1"><option value="">all types</option><option value="unit">unit</option><option value="integration">integration</option><option value="benchmark">benchmark</option></select>
  <span class="count-note" data-for="tests-table">{len(file_rows)} rows</span>
</div>
<div class="table-wrap"><table id="tests-table"><thead><tr><th>file</th><th>type</th><th>module</th><th data-sort='num'>tests</th><th data-sort='num'>lines</th><th data-sort='num'>findings</th></tr></thead>
<tbody>{''.join(file_rows)}</tbody></table></div>"""

    # ---------- benchmarks ----------
    bench_rows: list[str] = []
    for b in benchmarks:
        budget: dict[str, Any] = b.get("budget", {})
        series = history.get(str(b.get("id", "")), [])
        spark = sparkline(series) if series else '<span class="count-note">—</span>'
        bench_rows.append(
            f"<tr><td class='mono'>{esc(b.get('id', ''))}</td><td class='mono'>{esc(b.get('module', ''))}</td>"
            f"<td class='mono'>{esc(b.get('metric', ''))}</td><td data-v='{b.get('value', 0)}'>{b.get('value', 0)} {esc(b.get('unit', ''))}</td>"
            f"<td class='mono'>{esc(budget.get('op', ''))} {esc(budget.get('value', ''))}</td>"
            f"<td data-v='{esc(b.get('status', ''))}'>{chip(b.get('status', ''), b.get('status', ''))}</td>"
            f"<td>{spark}</td>"
            f"<td data-v='{b.get('timeout_s', 0)}'>{b.get('timeout_s', 0)}s</td><td data-v='{b.get('duration_ms', 0)}'>{round(b.get('duration_ms', 0) / 1000, 1)}s</td></tr>"
        )
    bench_table = (
        "<div class='table-wrap'><table><thead><tr><th>benchmark</th><th>module</th><th>metric</th><th data-sort='num'>value</th><th>budget</th><th>status</th><th>trend</th><th data-sort='num'>timeout</th><th data-sort='num'>duration</th></tr></thead><tbody>"
        + "".join(bench_rows)
        + "</tbody></table></div>"
        if bench_rows
        else '<div class="empty-note">no benchmark results — run <code>python -m test-and-benchmark-suite.benchmarks run --profile quick</code></div>'
    )

    # ---------- backlog ----------
    backlog_rows: list[str] = []
    for index, g in enumerate(gaps[:40], start=1):
        backlog_rows.append(
            f"<tr><td data-v='{index}'>{index}</td><td data-v='{esc(g['severity'])}'>{chip(g['severity'], g['severity'])}</td>"
            f"<td class='mono'>{esc(g['rule'])}</td><td class='mono'>{esc(g['module'] or '—')}</td>"
            f"<td>{esc(g['recommendation'])}</td><td>{chip(g.get('effort', ''), 'effort')}</td><td>{esc(g['message'][:110])}</td></tr>"
        )
    backlog_table = (
        "<div class='table-wrap'><table><thead><tr><th>#</th><th>severity</th><th>rule</th><th>module</th><th>action</th><th>effort</th><th>evidence</th></tr></thead><tbody>"
        + "".join(backlog_rows)
        + "</tbody></table></div>"
    )

    # ---------- provenance ----------
    split_tasks: list[dict[str, Any]] = data.get("split_tasks", [])
    split_rows = "".join(
        f"<tr><td class='mono'>{esc(t['file'])}</td><td>{esc(t['reason'])}</td><td class='mono'>{esc(', '.join(t.get('into', [])[:3]))}</td></tr>"
        for t in split_tasks
    )
    prov_html = f"""
<div class="two-col">
<div class="panel"><h3>finding coverage</h3>
<table><tbody>
<tr><td>findings total</td><td data-v='{findings.get('total', 0)}'>{findings.get('total', 0)}</td></tr>
<tr><td>mapped to tests</td><td data-v='{findings.get('mapped', 0)}'>{findings.get('mapped', 0)}</td></tr>
<tr><td>retired</td><td data-v='{findings.get('retired', 0)}'>{findings.get('retired', 0)}</td></tr>
<tr><td>unmapped</td><td data-v='{findings.get('unmapped', 0)}'>{findings.get('unmapped', 0)}</td></tr>
</tbody></table></div>
<div class="panel"><h3>deferred split tasks ({len(split_tasks)})</h3>
<div class="table-wrap"><table><thead><tr><th>file</th><th>reason</th><th>into</th></tr></thead><tbody>{split_rows}</tbody></table></div></div>
</div>"""

    methodology = f"""
<div class="panel"><h3>methodology</h3>
<table><tbody>
<tr><td>schema</td><td class="mono">{esc(data.get('schema', ''))}</td></tr>
<tr><td>generated at</td><td class="mono">{esc(ts)}</td></tr>
<tr><td>data digest</td><td class="mono">{esc(data.get('data_digest', ''))}</td></tr>
<tr><td>inputs</td><td class="mono">pytest-results.json, coverage.json, benchmarks.json, dead-code.json, suite_manifest.json, ARCHITECTURE_FINDINGS.json, budgets.yaml</td></tr>
<tr><td>determinism</td><td>sorted rows, rounded metrics, volatile timings excluded from digest</td></tr>
<tr><td>deferred gap rules</td><td class="mono">{esc(', '.join(sorted(DEFERRED_RULES)) or 'none')}</td></tr>
<tr><td>LLM layer</td><td class="mono">{'present — batho.suite.llm_analysis.v1' if llm_payload and not llm_errors else 'absent'}</td></tr>
</tbody></table></div>"""

    # ---------- coverage gaps detail ----------
    cov_gaps = [g for g in gaps if g["rule"].startswith("GAP-COV")]
    cov_gap_rows: list[str] = []
    for g in cov_gaps:
        cov_gap_rows.append(
            f"<tr><td class='mono'>{esc(g['module'] or '—')}</td><td class='mono'>{esc(g['rule'])}</td>"
            f"<td>{esc(g['message'])}</td><td>{esc(g.get('recommendation', ''))}</td></tr>"
        )
    below_floor: list[str] = []
    for module_id, entry in sorted(modules.items()):
        pct = entry.get("line_pct")
        floor = entry.get("coverage_floor", 0)
        if pct is not None and pct < floor:
            deficit = round(floor - pct, 1)
            below_floor.append(
                f"<tr><td class='mono'>{esc(module_id)}</td><td data-v='{pct}'>{bar(pct)} {pct}%</td>"
                f"<td data-v='{floor}'>{floor}%</td><td data-v='{deficit}'>{deficit}pp</td>"
                f"<td data-v='{entry.get('missing_lines', 0)}'>{entry.get('missing_lines', 0)}</td></tr>"
            )
    cov_gaps_html = f"""
<div class="panel"><h3>modules below coverage floor ({len(below_floor)})</h3>
{('<div class="table-wrap"><table><thead><tr><th>module</th><th>coverage</th><th data-sort="num">floor</th><th data-sort="num">deficit</th><th data-sort="num">missing lines</th></tr></thead><tbody>' + ''.join(below_floor) + '</tbody></table></div>') if below_floor else '<div class="empty-note">no modules below floor</div>'}
</div>
<div class="panel"><h3>coverage gap rules ({len(cov_gaps)})</h3>
{('<div class="table-wrap"><table><thead><tr><th>module</th><th>rule</th><th>evidence</th><th>recommendation</th></tr></thead><tbody>' + ''.join(cov_gap_rows) + '</tbody></table></div>') if cov_gap_rows else '<div class="empty-note">no coverage gaps</div>'}
</div>"""

    # ---------- duplicates ----------
    dup_gaps = [g for g in gaps if g["rule"].startswith("GAP-DUP")]
    dup_rows: list[str] = []
    for g in dup_gaps:
        dup_rows.append(
            f"<tr><td class='mono'>{esc(g['rule'])}</td><td class='mono'>{esc(g['module'] or '—')}</td>"
            f"<td>{esc(g['message'])}</td><td class='mono'>{esc((g.get('file') or '')[:100])}</td>"
            f"<td>{esc(g.get('recommendation', ''))}</td></tr>"
        )
    resolved_splits = [t for t in split_tasks if t.get("resolved")]
    open_splits = [t for t in split_tasks if not t.get("resolved")]
    dup_html = f"""
<div class="two-col">
<div class="panel"><h3>duplicate groups open ({len(dup_gaps)})</h3>
{('<div class="table-wrap"><table><thead><tr><th>rule</th><th>module</th><th>evidence</th><th>file</th><th>recommendation</th></tr></thead><tbody>' + ''.join(dup_rows) + '</tbody></table></div>') if dup_rows else '<div class="empty-note">no open duplicate groups</div>'}
</div>
<div class="panel"><h3>consolidation status</h3>
<table><tbody>
<tr><td>split tasks open</td><td data-v='{len(open_splits)}'>{len(open_splits)}</td></tr>
<tr><td>split tasks resolved</td><td data-v='{len(resolved_splits)}'>{len(resolved_splits)}</td></tr>
<tr><td>duplicate groups open</td><td data-v='{len(dup_gaps)}'>{len(dup_gaps)}</td></tr>
</tbody></table></div>
</div>"""

    # ---------- deadcode section ----------
    deadcode_html = build_deadcode_section(deadcode)

    # ---------- benchmark gaps ----------
    bench_gap_rows: list[str] = []
    bench_gaps_list = [g for g in gaps if g["rule"].startswith("GAP-BENCH")]
    for g in bench_gaps_list:
        bench_gap_rows.append(
            f"<tr><td class='mono'>{esc(g['module'] or '—')}</td><td class='mono'>{esc(g['rule'])}</td>"
            f"<td>{esc(g['message'])}</td><td>{esc(g.get('recommendation', ''))}</td></tr>"
        )
    matrix_rows: list[str] = []
    for module_id, entry in sorted(modules.items()):
        status = entry.get("benchmark_status", "none")
        cls = {"covered": "pass", "partial": "skip", "none": "fail"}.get(status, "skip")
        benches = ", ".join(entry.get("benchmarks", [])) or "—"
        if entry.get("benchmark_required") or status != "none":
            matrix_rows.append(
                f"<tr><td class='mono'>{esc(module_id)}</td><td data-v='{esc(status)}'>{chip(status, cls)}</td>"
                f"<td>{chip('required', 'effort') if entry.get('benchmark_required') else ''}</td>"
                f"<td class='mono'>{esc(benches)}</td></tr>"
            )
    bench_gaps_html = f"""
<div class="panel"><h3>module × benchmark coverage</h3>
{('<div class="table-wrap"><table><thead><tr><th>module</th><th>status</th><th>requirement</th><th>benchmarks</th></tr></thead><tbody>' + ''.join(matrix_rows) + '</tbody></table></div>') if matrix_rows else '<div class="empty-note">no benchmark coverage requirements</div>'}
</div>
<div class="panel"><h3>benchmark gap rules ({len(bench_gaps_list)})</h3>
{('<div class="table-wrap"><table><thead><tr><th>module</th><th>rule</th><th>evidence</th><th>recommendation</th></tr></thead><tbody>' + ''.join(bench_gap_rows) + '</tbody></table></div>') if bench_gap_rows else '<div class="empty-note">no benchmark gaps</div>'}
</div>"""

    executive_html = build_executive(
        summary, modules, gaps, benchmarks, deadcode, executive_ai_block
    )

    embedded = json.dumps(data, sort_keys=True).replace("</", "<\\/")

    sections: dict[str, tuple[str, str, str]] = {
        "executive": ("Executive", "gauge", executive_html),
        "overview": ("Overview", "grid", f"<div class='kpi-grid'>{kpis}</div><div class='two-col'><div class='panel'><h3>test types</h3>{type_table}</div><div class='panel'><h3>highest-risk modules</h3>{risk_table}</div></div>"),
        "modules": ("Modules", "layers", f"<div class='panel'><h3>module coverage matrix</h3>{modules_table}</div>"),
        "coverage-gaps": ("Coverage gaps", "shield", cov_gaps_html),
        "tests": ("Test inventory", "beaker", f"<div class='panel'><h3>test inventory ({len(files)} files)</h3>{tests_table}</div>"),
        "duplicates": ("Duplicates", "copy", dup_html),
        "deadcode": ("Dead code", "trash", deadcode_html),
        "benchmarks": ("Benchmarks", "pulse", f"<div class='panel'><h3>benchmark dashboard</h3>{bench_table}</div>"),
        "bench-gaps": ("Benchmark gaps", "pulse", bench_gaps_html),
        "gaps": ("Gap analysis", "shield", f"<div class='panel'><h3>gap analysis ({len(gaps)})</h3>{gaps_table}</div>"),
        "backlog": ("Backlog", "doc", f"<div class='panel'><h3>improvement backlog (top 40)</h3>{backlog_table}</div>"),
        "intelligence": ("AI intelligence", "spark", intelligence_html),
        "provenance": ("Provenance", "doc", prov_html),
        "methodology": ("Methodology", "doc", methodology),
    }

    nav_groups: list[tuple[str, list[str]]] = [
        ("Executive", ["executive", "overview"]),
        ("Quality", ["modules", "coverage-gaps", "tests", "duplicates", "deadcode"]),
        ("Performance", ["benchmarks", "bench-gaps"]),
        ("Analysis", ["gaps", "backlog", "intelligence"]),
        ("Meta", ["provenance", "methodology"]),
    ]
    ai_dot = "<span class='ai-dot'></span>" if llm_payload and not llm_errors else ""
    nav_html = ""
    for label, ids in nav_groups:
        nav_html += f"<div class='nav-group-label'>{esc(label)}</div>"
        for sid in ids:
            title, icon, _ = sections[sid]
            dot = ai_dot if sid == "intelligence" else ""
            nav_html += (
                f"<button class='nav-item' data-target='{sid}' onclick=\"navTo('{sid}')\">"
                f"{ICONS[icon]}{esc(title)}{dot}</button>"
            )

    section_html = "".join(
        f"<section id='{sid}'>{body}</section>" for sid, (_, _, body) in sections.items()
    )

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="dark"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Batho Test &amp; Benchmark Suite Report</title>
<style>{css}</style></head>
<body>
<div class="layout">
<aside class="sidebar">
  <div class="brand">{ICONS['logo']}<span class="brand-name">Batho Suite<span class="brand-sub">test &amp; benchmark report</span></span></div>
  {nav_html}
  <div class="sidebar-footer">
    <button class="theme-toggle">{ICONS['moon']}<span class="sun">{ICONS['sun']}</span> theme</button>
  </div>
</aside>
<main class="main">
<div class="topbar">
  <h1>Test &amp; Benchmark Suite</h1>
  <span class="meta">generated {esc(ts)} · schema {esc(data.get('schema', ''))} · digest {esc(suite_digest[:16])}…</span>
</div>
{section_html}
<footer class="report-footer">Batho suite report — static single file, no external assets, no network. Embedded data digest: {esc(suite_digest)}</footer>
</main>
</div>
<script type="application/json" id="suite-data">{embedded}</script>
<script>{js}</script>
</body></html>"""


def build_deadcode_section(deadcode: dict[str, Any]) -> str:
    if not deadcode:
        return """<div class="panel"><h3>dead code &amp; deprecation</h3>
<div class="empty-note">no dead-code analysis in this input — run
<code>python -m test-and-benchmark-suite.tools.suite deadcode</code>
then re-run analyze</div></div>"""

    artifact = deadcode.get("artifact", {})
    summary = deadcode.get("summary", {})
    findings = deadcode.get("findings", [])
    deprecations = deadcode.get("deprecations", [])
    pins = deadcode.get("test_pins", [])

    stale_note = ""
    if artifact.get("available") and not artifact.get("fresh"):
        stale_note = (
            '<div class="empty-note" style="color:var(--warn)">graph artifact is '
            "stale — findings reflect the last <code>batho build</code>, not the "
            "current tree; rebuild for precision</div>"
        )
    if not artifact.get("available"):
        stale_note = (
            '<div class="empty-note" style="color:var(--warn)">graph artifact '
            "unavailable — only textual detectors ran</div>"
        )

    kpis = "".join(
        [
            render_kpi("high-confidence dead", str(sum(1 for f in findings if f.get("confidence") == "high")), "warn"),
            render_kpi("non-public zero-caller", str(summary.get("zero_caller_nonpublic", 0))),
            render_kpi("public review queue", str(summary.get("zero_caller_public", 0))),
            render_kpi("test-only symbols", str(summary.get("test_only_symbol", 0))),
            render_kpi("deprecated markers", str(summary.get("deprecated_markers", 0))),
            render_kpi("test pins", str(summary.get("unconditional_test_pins", 0))),
        ]
    )

    finding_rows = "".join(
        f"<tr><td data-v='{esc(f.get('confidence', ''))}'>{chip(f.get('confidence', ''), {'high': 'high', 'medium': 'medium', 'low': 'low'}.get(f.get('confidence', ''), 'low'))}</td>"
        f"<td class='mono'>{esc(f.get('name', ''))}</td>"
        f"<td>{chip(f.get('kind', '').replace('_', ' '), '')}</td>"
        f"<td class='mono'>{esc(f.get('file', ''))}:{f.get('line', 0)}</td>"
        f"<td>{esc(f.get('detail', ''))}</td></tr>"
        for f in findings
    )
    findings_table = f"""
<div class="filter-row">
  <input data-filter="deadcode-table" placeholder="filter findings…"/>
  <select data-filter="deadcode-table" data-col="0"><option value="">all confidences</option><option value="high">high</option><option value="medium">medium</option><option value="low">low</option></select>
  <span class="count-note" data-for="deadcode-table">{len(findings)} rows</span>
</div>
<div class="table-wrap"><table id="deadcode-table"><thead><tr><th>confidence</th><th>symbol</th><th>kind</th><th>location</th><th>evidence</th></tr></thead>
<tbody>{finding_rows}</tbody></table></div>"""

    dep_rows = "".join(
        f"<tr><td class='mono'>{esc(d.get('file', ''))}:{d.get('line', 0)}</td><td>{esc(d.get('marker', ''))}</td></tr>"
        for d in deprecations[:60]
    )
    dep_table = (
        "<div class='table-wrap'><table><thead><tr><th>location</th><th>marker</th></tr></thead><tbody>"
        + dep_rows
        + "</tbody></table></div>"
        if dep_rows
        else '<div class="empty-note">no deprecation markers found</div>'
    )

    pin_rows = "".join(
        f"<tr><td class='mono'>{esc(p.get('file', ''))}:{p.get('line', 0)}</td><td>{chip(p.get('kind', ''), 'skip')}</td><td>{esc(p.get('reason', ''))}</td></tr>"
        for p in pins
    )
    pin_table = (
        "<div class='table-wrap'><table><thead><tr><th>location</th><th>kind</th><th>reason</th></tr></thead><tbody>"
        + pin_rows
        + "</tbody></table></div>"
        if pin_rows
        else '<div class="empty-note">no unconditional xfail/skip pins — disabled tests never return, so zero here is the goal</div>'
    )

    return f"""
<div class="kpi-grid">{kpis}</div>
{stale_note}
<div class="panel"><h3>removal candidates — review queue, never auto-delete ({len(findings)})</h3>{findings_table}</div>
<div class="two-col">
<div class="panel"><h3>deprecation markers ({len(deprecations)})</h3>{dep_table}</div>
<div class="panel"><h3>permanent test pins ({len(pins)})</h3>{pin_table}</div>
</div>"""


def write_report(
    data: dict[str, Any],
    out_path: Path,
    *,
    generated_at: str | None = None,
    llm_path: Path | None = None,
    history_path: Path | None = None,
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        render_report(
            data,
            generated_at=generated_at,
            llm_path=llm_path,
            history_path=history_path,
        ),
        encoding="utf-8",
    )
    return out_path
