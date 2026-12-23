#!/usr/bin/env python3
"""Batho session analyzer — deterministic analysis of exported agent session logs.

Ingests Devin CLI session exports (JSON produced by scripts/export_devin_session.py,
or its Markdown rendering) and computes:

  * KPIs K1-K7 — task speed, generation speed, error rates, truncation rate,
    cache efficiency, tool-use efficiency, interaction overhead
  * Batho Graph/MCP anti-pattern detectors D1-D8, grounded in the Batho MCP
    server instructions (batho/mcp/instructions.py) and the batho skill pack
    hard rules (~/.agents/skills/batho*/SKILL.md)
  * Skill effectiveness signals S1-S5

Outputs (per input):
  <out-dir>/analysis_<session-id>_<YYYYMMDD>.json   machine-readable analysis
  <out-dir>/analysis_<session-id>_<YYYYMMDD>.md     human-readable report
  <out-dir>/kpi_index.jsonl                         append-only trend index

Deterministic-first contract: every finding in this output is mechanical.
LLM interpretation happens downstream (see .devin/workflows/session-analysis.md)
and must never override a mechanical detection.

PII governance: reports never contain user/assistant message bodies. Tool
calls are summarized by name, status, argument KEYS and result size only;
argument values are hashed, not recorded.

Usage:
  # discover + export a session (full fidelity: tools, terminal, subagents, timing)
  python3 scripts/export_devin_session.py --list
  python3 scripts/export_devin_session.py --latest --format json -o session.json
  # analyze it
  python3 scripts/analyze_session.py session.json
  python3 scripts/analyze_session.py session.json --include-commands   # keep shell text
  python3 scripts/analyze_session.py scripts/*.json --out-dir scripts/analysis
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ANALYZER_VERSION = "1.0.0"
SCHEMA_VERSION = "session-analysis.v1"

BATHO_SERVER = "batho"
TIER3_TOOLS = {"batho_build", "batho_export", "batho_load", "batho_gc"}
GRAPH_READ_TOOLS = {
    "graph_overview", "graph_query", "get_entity", "trace_path",
    "get_file_graph", "file_connectivity", "search_entities",
}
READ_LIKE_INFERENCE = {"read", "grep", "find_file_by_name"}
WRITE_LIKE_INFERENCE = {"write", "edit"}
LARGE_RESULT_CHARS = 20_000
DUPLICATE_THRESHOLD = 2  # same tool + same args seen >= this many times
READ_CAP = 3  # batho skill: >3 understanding reads -> re-query the graph
SEVERITY_ORDER = ("High", "Medium", "Low", "Info")
# batho-refine protocol markers: refine sessions are refine_report-first,
# not graph_overview-first, so orientation/freshness gates do not apply.
REFINE_SKILL_NAME = "batho-refine"
REFINE_LOOP_TOOLS = frozenset({
    "refine_report", "refine_trial", "refine_apply",
    "profile_entities", "get_communities",
})
REFINE_MUTATING_TOOLS = frozenset({"refine_apply", "refine_trial"})

# ---------------------------------------------------------------------------
# Ingest helpers
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_ts(ts) -> str:
    if ts is None:
        return "N/A"
    try:
        ts = int(ts)
        if ts > 1_000_000_000_000:
            ts = ts / 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return str(ts)


def _content_text_len(c) -> int:
    """Best-effort length of one content block's text payload."""
    if not isinstance(c, dict):
        return 0
    inner = c.get("content")
    if isinstance(inner, dict):
        t = inner.get("text")
        if isinstance(t, str):
            return len(t)
        res = inner.get("resource")
        if isinstance(res, dict) and isinstance(res.get("text"), str):
            return len(res["text"])
    return 0


def _result_chars(update: dict) -> int:
    total = 0
    content = update.get("content")
    if isinstance(content, list):
        for c in content:
            total += _content_text_len(c)
    return total


def message_tool_ids(msg: dict) -> list[str]:
    """Tool call ids referenced by a message node, in natural order."""
    ids: list[str] = []
    cm = msg.get("chat_message") or {}
    if isinstance(cm, dict):
        for tc in cm.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id"):
                ids.append(tc["id"])
        content = cm.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("tool_call_id"):
                    ids.append(part["tool_call_id"])
    for holder in (cm.get("metadata") if isinstance(cm, dict) else None, msg.get("metadata")):
        if not isinstance(holder, dict):
            continue
        ext = holder.get("extensions")
        if isinstance(ext, dict):
            chisel = ext.get("chisel/tool_call_content")
            if isinstance(chisel, dict):
                ids.extend(list(chisel.keys()))
    return ids


# ---------------------------------------------------------------------------
# JSON session normalization
# ---------------------------------------------------------------------------


def normalize_tool_call(tid: str, row: dict | None) -> dict:
    cj = (row or {}).get("tool_call_json") or {}
    uj = (row or {}).get("tool_call_update_json") or {}
    jmeta = cj.get("_meta") or {}
    umeta = uj.get("_meta") or {}
    raw = cj.get("rawInput")
    if not isinstance(raw, dict):
        raw = {}

    tool_meta_name = jmeta.get("cognition.ai/toolName")
    inference = jmeta.get("cognition.ai/inferenceToolName")
    mcp_server = mcp_tool = None
    if isinstance(tool_meta_name, str) and tool_meta_name.startswith("mcp__"):
        parts = tool_meta_name.split("__", 2)
        if len(parts) == 3:
            mcp_server, mcp_tool = parts[1], parts[2]

    if mcp_tool:
        name = f"mcp:{mcp_server}:{mcp_tool}"
    elif inference:
        name = str(inference)
    else:
        name = str(cj.get("kind") or "unknown")

    te = umeta.get("terminal_exit")
    exit_code = te.get("exit_code") if isinstance(te, dict) else None

    result_chars = _result_chars(uj)
    # Task 29 F3.2: explicit per-call persistence flag from the exporter;
    # older exports (no field) fall back to the result_chars proxy.
    if isinstance(row, dict) and "content_persisted" in row:
        content_persisted = bool(row["content_persisted"])
    else:
        content_persisted = result_chars > 0

    return {
        "tool_call_id": tid,
        "name": name,
        "mcp_server": mcp_server,
        "mcp_tool": mcp_tool,
        "is_batho_mcp": mcp_server == BATHO_SERVER,
        "inference_tool": inference,
        "kind": cj.get("kind"),
        "status": uj.get("status") or "unknown",
        "canceled": bool(umeta.get("cognition.ai/canceled")),
        "arg_keys": sorted(raw.keys()),
        "args_hash": hashlib.sha1(
            json.dumps(raw, sort_keys=True, default=str).encode()
        ).hexdigest()[:12],
        "raw_input": raw,  # in-memory only; stripped from persisted outputs
        "result_chars": result_chars,
        "content_persisted": content_persisted,
        "exit_code": exit_code,
        "truncated_result": "[truncated]" in _result_text(uj),
    }


def _result_text(update: dict) -> str:
    parts = []
    content = update.get("content")
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict):
                inner = c.get("content")
                if isinstance(inner, dict):
                    t = inner.get("text")
                    if isinstance(t, str):
                        parts.append(t)
                    res = inner.get("resource")
                    if isinstance(res, dict) and isinstance(res.get("text"), str):
                        parts.append(res["text"])
    return "\n".join(parts)


def _content_persistence_kind(t: dict) -> str:
    """Grouping key for the content-persistence breakdown (task 29 F3.3),
    built on the analyzer's own tool-name logic: batho MCP calls collapse
    to mcp:batho:*, any other MCP server to mcp:<server>:*, and
    inference/kind tools keep the analyzer's tool name."""
    server = t.get("mcp_server")
    if server:
        return f"mcp:{server}:*"
    return str(t.get("name") or "unknown")


def normalize_json_session(data: dict, path: Path) -> dict:
    message_nodes_raw = data.get("message_nodes") or []
    tool_rows = data.get("tool_call_state") or []

    # --- dedupe message nodes by message identity (T23/F1) ---
    # The export can carry each chat message under multiple node rows
    # (~1.5x: N nodes, <N distinct chat_message.message_id). Dedupe BEFORE
    # building messages/phases/timelines — the tool-call ordering walk
    # below also iterates this list, so everything downstream sees each
    # message exactly once. Keep the first occurrence, preserve order.
    # tool_call_state rows are already unique per tool_call_id: untouched.
    messages_raw = []
    seen_message_keys: set = set()
    dropped_duplicates = 0
    for m in message_nodes_raw:
        cm = m.get("chat_message") or {}
        key = (cm.get("message_id") if isinstance(cm, dict) else None) \
            or m.get("node_id")
        if key:
            if key in seen_message_keys:
                dropped_duplicates += 1
                continue
            seen_message_keys.add(key)
        messages_raw.append(m)

    # --- messages ---
    messages = []
    for m in messages_raw:
        cm = m.get("chat_message") or {}
        md = (cm.get("metadata") or {}) if isinstance(cm, dict) else {}
        met = md.get("metrics")
        messages.append({
            "node_id": m.get("node_id"),
            "role": (cm.get("role") if isinstance(cm, dict) else None) or "unknown",
            "is_user_input": bool(md.get("is_user_input")),
            "num_tokens": md.get("num_tokens"),
            "metrics": met if isinstance(met, dict) else {},
            "finish_reason": md.get("finish_reason"),
            "created_at": m.get("created_at"),
        })

    # --- tool calls, in first-appearance order across messages ---
    tc_by_id = {}
    for row in tool_rows:
        cj = row.get("tool_call_json") or {}
        tid = cj.get("toolCallId") or row.get("tool_call_id")
        if tid:
            tc_by_id[tid] = row

    ordered_ids: list[str] = []
    seen: set[str] = set()
    for msg in messages_raw:
        for tid in message_tool_ids(msg):
            if tid not in seen:
                seen.add(tid)
                ordered_ids.append(tid)
    for tid in tc_by_id:
        if tid not in seen:
            ordered_ids.append(tid)

    order_source = "messages"
    matched = sum(1 for tid in ordered_ids if tid in tc_by_id)
    if tc_by_id and matched < 0.8 * len(tc_by_id):
        order_source = "tool_call_state"

    tool_calls = [normalize_tool_call(tid, tc_by_id.get(tid)) for tid in ordered_ids]

    # --- phases (segmentation at genuine user inputs) ---
    phases = []
    current = {"index": 0, "label": "preamble", "messages": 0, "assistant_turns": 0,
               "tool_calls": 0, "user_inputs": 0, "output_tokens": 0}
    phases.append(current)
    for msg in messages:
        if msg["role"] == "user" and msg["is_user_input"]:
            current = {"index": len(phases), "label": f"user-request-{len(phases)}",
                       "messages": 0, "assistant_turns": 0, "tool_calls": 0,
                       "user_inputs": 1, "output_tokens": 0}
            phases.append(current)
        current["messages"] += 1
        if msg["role"] == "assistant":
            current["assistant_turns"] += 1
            if isinstance(msg["num_tokens"], (int, float)):
                current["output_tokens"] += int(msg["num_tokens"])
    # attribute tool calls to phases via message walk
    phase_of_call: dict[str, int] = {}
    pi = 0
    seen2: set[str] = set()
    for msg in messages_raw:
        cm = msg.get("chat_message") or {}
        md = (cm.get("metadata") or {}) if isinstance(cm, dict) else {}
        if (cm.get("role") if isinstance(cm, dict) else None) == "user" and md.get("is_user_input"):
            pi += 1
        for tid in message_tool_ids(msg):
            if tid not in seen2:
                seen2.add(tid)
                phase_of_call[tid] = min(pi, len(phases) - 1)
    for tc in tool_calls:
        p = phases[phase_of_call.get(tc["tool_call_id"], 0)]
        p["tool_calls"] += 1

    # --- skills ---
    skills_activated = []
    for cog in data.get("cogs_json") or []:
        if not isinstance(cog, dict):
            continue
        lifetime = cog.get("lifetime") or {}
        unique = lifetime.get("Unique")
        if isinstance(unique, str) and unique.startswith("skill/"):
            skills_activated.append(unique.split("/", 1)[1])
    skills_activated = sorted(set(skills_activated))

    skill_invocations = []
    for i, tc in enumerate(tool_calls):
        if tc["inference_tool"] == "skill":
            skill_invocations.append({
                "seq": i,
                "skill": tc["raw_input"].get("skill") or "(unknown)",
                "status": tc["status"],
                "phase": phase_of_call.get(tc["tool_call_id"], 0),
            })

    # --- skill segments (between consecutive skill invocations) ---
    skill_segments = []
    bounds = [inv["seq"] for inv in skill_invocations]
    for i, start in enumerate(bounds):
        end = bounds[i + 1] if i + 1 < len(bounds) else len(tool_calls)
        seg_calls = tool_calls[start + 1:end]
        skill_segments.append({
            "skill": skill_invocations[i]["skill"],
            "seq": skill_invocations[i]["seq"],
            "tool_calls": len(seg_calls),
            "failed_calls": sum(1 for t in seg_calls if t["status"] == "failed"),
            "batho_mcp_calls": sum(1 for t in seg_calls if t["is_batho_mcp"]),
            "result_chars": sum(t["result_chars"] for t in seg_calls),
        })

    # --- data quality flags ---
    flags = []
    if dropped_duplicates:
        flags.append(
            f"{dropped_duplicates} duplicate message nodes dropped "
            "(message_id collision)"
        )
    created = [m["created_at"] for m in messages if m.get("created_at") is not None]
    if len(set(created)) <= 1:
        flags.append(
            "message created_at degenerate (all equal) — per-message wall-clock "
            "timing unavailable; sequence-based analysis used"
        )
    if not data.get("prompt_history"):
        flags.append("prompt_history empty in export")
    elif data.get("prompts_derived"):
        flags.append(
            "prompts derived from message nodes (prompt_history table empty)"
        )
    if order_source != "messages":
        flags.append(
            "execution order could not be derived from messages — order-dependent "
            "detectors (D1/D6/D7) skipped"
        )
    # Task 29 F3.3: per-kind content-persistence breakdown — the exporter
    # stamps content_persisted per tool row (F3.2), so the flag names
    # exactly which surfaces are forensically blind instead of a bare
    # ratio. Deterministic: groups sorted by kind name.
    missing_content = [t for t in tool_calls if not t.get("content_persisted")]
    if tool_calls and missing_content:
        groups: dict[str, list[int]] = {}
        for t in tool_calls:
            entry = groups.setdefault(_content_persistence_kind(t), [0, 0])
            entry[0] += 1
            if t.get("content_persisted"):
                entry[1] += 1
        breakdown = ", ".join(
            f"{persisted}/{total} {kind}"
            for kind, (total, persisted) in sorted(groups.items())
        )
        flags.append(
            "tool result content persisted: " + breakdown
            + " (result-size KPIs computed on persisted rows)"
        )

    header = {
        "session_id": data.get("id") or path.stem,
        "title": data.get("title"),
        "backend": data.get("backend_type"),
        "model": data.get("model"),
        "agent_mode": data.get("agent_mode"),
        "created_at": data.get("created_at"),
        "last_activity_at": data.get("last_activity_at"),
        "working_directory": data.get("working_directory"),
    }

    return {
        "source": str(path),
        "fidelity": "full",
        "header": header,
        "messages": messages,
        "tool_calls": tool_calls,
        "phases": phases,
        "skills_activated": skills_activated,
        "skill_invocations": skill_invocations,
        "skill_segments": skill_segments,
        "subagent_heads": data.get("subagent_heads") or [],
        "window_tools": data.get("session_window_tools") or [],
        "row_times": data.get("live_row_times") or [],
        "schema_inventory": data.get("schema_inventory") or [],
        "aggregated_metrics": data.get("aggregated_metrics") or {},
        "order_source": order_source,
        "deduped_messages": dropped_duplicates,
        "data_quality_flags": flags,
    }


# ---------------------------------------------------------------------------
# Markdown session normalization (reduced fidelity)
# ---------------------------------------------------------------------------

_MD_METRIC_MAP = {
    "Input tokens": "input_tokens",
    "Output tokens": "output_tokens",
    "Cache creation tokens": "cache_creation_tokens",
    "Cache read tokens": "cache_read_tokens",
    "Total num_tokens": "num_tokens",
    "Avg tokens/sec": "avg_tokens_per_sec",
    "Messages": "total_messages",
    "Tool calls": "total_tool_calls",
}


def normalize_md_session(text: str, path: Path) -> dict:
    title = None
    session_id = path.stem
    m = re.search(r"^# Session: (.+)$", text, re.MULTILINE)
    if m:
        title = m.group(1).strip()
    m = re.search(r"\*\*ID:\*\* `([^`]+)`", text)
    if m:
        session_id = m.group(1)

    metrics = {}
    section = re.search(r"## Aggregated metrics\n+(.*?)\n## ", text, re.DOTALL)
    if section:
        for row in re.finditer(r"^\| ([^|]+) \| ([^|]+) \|$", section.group(1), re.MULTILINE):
            key, value = row.group(1).strip(), row.group(2).strip()
            field = _MD_METRIC_MAP.get(key)
            if field:
                try:
                    metrics[field] = float(value) if "." in value else int(value)
                except ValueError:
                    pass

    tool_section = re.search(r"## Tool calls\n", text)
    n_tool_calls = 0
    if tool_section:
        rest = text[tool_section.end():]
        stop = re.search(r"\n## ", rest)
        if stop:
            rest = rest[:stop.start()]
        n_tool_calls = len(re.findall(r"^### ", rest, re.MULTILINE))

    def _num(field):
        v = metrics.get(field)
        return int(v) if isinstance(v, (int, float)) else 0

    messages = [{"role": "unknown"}] * _num("total_messages")
    tool_calls = [{
        "tool_call_id": f"md-{i}", "name": "unknown", "mcp_server": None,
        "mcp_tool": None, "is_batho_mcp": False, "inference_tool": None,
        "kind": None, "status": "unknown", "canceled": False,
        "arg_keys": [], "args_hash": hashlib.sha1(b"md").hexdigest()[:12],
        "raw_input": {}, "result_chars": 0, "content_persisted": False,
        "exit_code": None,
        "truncated_result": False,
    } for i in range(n_tool_calls)]
    return {
        "source": str(path),
        "fidelity": "reduced",
        "header": {
            "session_id": session_id,
            "title": title,
            "backend": None, "model": None, "agent_mode": None,
            "created_at": None, "last_activity_at": None, "working_directory": None,
        },
        "messages": messages,
        "tool_calls": tool_calls,
        "phases": [],
        "skills_activated": [],
        "skill_invocations": [],
        "skill_segments": [],
        "subagent_heads": [],
        "window_tools": [],
        "row_times": [],
        "schema_inventory": [],
        "aggregated_metrics": metrics,
        "order_source": "none",
        "deduped_messages": 0,
        "data_quality_flags": [
            "markdown input: reduced fidelity — headline KPIs only; detectors "
            "and skill analysis are NOT ASSESSABLE from this format"
        ],
    }


# ---------------------------------------------------------------------------
# KPI computation (K1-K7)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Terminal-use and subagent analysis (K8/K9)
# ---------------------------------------------------------------------------

_SHELL_WRAPPERS = frozenset({"cd", "sudo", "env", "time", "exec", "nohup"})


def _command_family(command: str) -> str:
    """First meaningful token of a shell command, skipping cd/env wrappers
    and taking the LAST &&-segment (the effective command of a chain)."""
    text = (command or "").strip()
    if not text:
        return "(empty)"
    if "&&" in text:
        text = text.rsplit("&&", 1)[1].strip()
    tokens = text.split()
    fam = tokens[0] if tokens else "(empty)"
    while fam in _SHELL_WRAPPERS and len(tokens) > 1:
        tokens = tokens[1:]
        fam = tokens[0]
    if "/" in fam:
        fam = fam.rsplit("/", 1)[-1]
    return fam


def terminal_analysis(model: dict, include_commands: bool = False) -> dict:
    exec_calls = [t for t in model["tool_calls"]
                  if t["inference_tool"] == "exec" or t["kind"] == "exec"]
    families: Counter = Counter()
    exits: Counter = Counter()
    nonzero: list[dict] = []
    chained = 0
    output_chars = 0
    for t in exec_calls:
        cmd = t["raw_input"].get("command") or ""
        fam = _command_family(cmd)
        families[fam] += 1
        ec = t.get("exit_code")
        exits["ok" if ec == 0 else ("no_exit_recorded" if ec is None else "nonzero")] += 1
        if ec not in (None, 0):
            entry = {"tool_call_id": t["tool_call_id"], "family": fam,
                     "exit_code": ec}
            if include_commands:
                entry["command"] = str(cmd)[:200]
            nonzero.append(entry)
        if "&&" in str(cmd):
            chained += 1
        output_chars += t["result_chars"]
    return {
        "exec_calls": len(exec_calls),
        "chained_commands": chained,
        "distinct_command_families": len(families),
        "top_command_families": dict(families.most_common(15)),
        "exit_distribution": dict(exits),
        "nonzero_exits": len(nonzero),
        "nonzero_commands": nonzero[:25],
        "terminal_output_chars": output_chars,
        "commands_recorded": include_commands,
    }


def subagent_analysis(model: dict) -> dict:
    heads = model.get("subagent_heads") or []
    sub_calls = [t for t in model["tool_calls"]
                 if t["inference_tool"] == "run_subagent"
                 or "subagent" in str(t.get("kind") or "")]
    return {
        "subagent_heads_recorded": len(heads),
        "distinct_agents": len({h.get("agent_id") for h in heads if h.get("agent_id")}),
        "subagent_tool_calls": len(sub_calls),
        "subagent_failed": sum(1 for t in sub_calls if t["status"] == "failed"),
        "window_tool_rows": len(model.get("window_tools") or []),
        "timing_rows": len(model.get("row_times") or []),
    }


def compute_kpis(model: dict, include_commands: bool = False) -> dict:
    am = dict(model["aggregated_metrics"])
    messages = model["messages"]
    tool_calls = model["tool_calls"]
    fidelity = model["fidelity"]

    assistant = [m for m in messages if m["role"] == "assistant"]
    user_inputs = [m for m in messages if m["role"] == "user" and m["is_user_input"]]

    # token totals: prefer exporter aggregate, else sum per-message
    def _total(field, default=0):
        v = am.get(field)
        if isinstance(v, (int, float)) and v:
            return int(v)
        return default

    input_tokens = _total("input_tokens")
    output_tokens = _total("output_tokens")
    cache_read = _total("cache_read_tokens")
    cache_creation = _total("cache_creation_tokens")
    if not input_tokens:
        input_tokens = sum(int(m["metrics"].get("input_tokens") or 0) for m in assistant)
    if not output_tokens:
        output_tokens = sum(int(m["num_tokens"] or 0) for m in assistant)
    if not cache_read:
        cache_read = sum(int(m["metrics"].get("cache_read_tokens") or 0) for m in assistant)

    total_messages = _total("total_messages", len(messages))
    total_tool_calls = _total("total_tool_calls", len(tool_calls))

    failed = [t for t in tool_calls if t["status"] == "failed"]
    canceled = [t for t in tool_calls if t["canceled"]]
    truncated_finishes = sum(1 for m in assistant if m["finish_reason"] == "max_tokens")
    truncation_rate = (truncated_finishes / len(assistant)) if assistant else None

    cache_efficiency = None
    if (cache_read + input_tokens) > 0:
        cache_efficiency = round(cache_read / (cache_read + input_tokens), 4)

    # Descriptive trend only: per-turn input_tokens is the UNCACHED new input
    # per request (not total context), so growth is reported, never claimed
    # as a context-retention or quality signal.
    input_series = [int(m["metrics"].get("input_tokens") or 0) for m in assistant]
    input_series = [v for v in input_series if v]
    uncached_input_growth = None
    if len(input_series) >= 8:
        q = max(1, len(input_series) // 4)
        q1 = sum(input_series[:q]) / q
        q4 = sum(input_series[-q:]) / q
        uncached_input_growth = {
            "q1_mean": round(q1), "q4_mean": round(q4),
            "growth_ratio": round(q4 / q1, 2) if q1 else None,
        }

    durations = [m["metrics"].get("total_time_ms") for m in assistant
                 if isinstance(m["metrics"].get("total_time_ms"), (int, float))]
    timing_available = len(durations) >= max(3, 0.5 * len(assistant)) if assistant else False

    names = Counter(t["name"] for t in tool_calls)
    batho_calls = [t for t in tool_calls if t["is_batho_mcp"]]
    read_like = sum(v for k, v in names.items() if k in READ_LIKE_INFERENCE)
    write_like = sum(v for k, v in names.items() if k in WRITE_LIKE_INFERENCE)

    call_sigs = Counter((t["name"], t["args_hash"]) for t in tool_calls)
    duplicate_calls = sum(v for v in call_sigs.values() if v >= DUPLICATE_THRESHOLD)
    batho_sigs = Counter((t["name"], t["args_hash"]) for t in batho_calls)
    duplicate_batho = sum(v for v in batho_sigs.values() if v >= DUPLICATE_THRESHOLD)

    result_chars = [t["result_chars"] for t in tool_calls if t["result_chars"]]
    wall_clock = None
    h = model["header"]
    if isinstance(h.get("created_at"), (int, float)) and isinstance(h.get("last_activity_at"), (int, float)):
        wall_clock = int(h["last_activity_at"]) - int(h["created_at"])

    kpis = {
        "k1_task_speed": {
            "session_wall_clock_s": wall_clock,
            "user_requests": len(user_inputs),
            "assistant_turns": len(assistant),
            "turns_per_user_request": round(len(assistant) / len(user_inputs), 2) if user_inputs else None,
            "tool_calls_per_user_request": round(len(tool_calls) / len(user_inputs), 2) if user_inputs else None,
            "phases": len(model["phases"]),
            "turn_duration_p50_ms": round(statistics.median(durations), 1) if timing_available else None,
            "timing_available": timing_available,
        },
        "k2_generation_speed": {
            "avg_tokens_per_sec": am.get("avg_tokens_per_sec"),
            "avg_output_tokens_per_turn": round(output_tokens / len(assistant), 1) if assistant else None,
        },
        "k3_error_rates": {
            "tool_calls": total_tool_calls,
            "failed": len(failed),
            "tool_failure_rate": round(len(failed) / total_tool_calls, 4) if total_tool_calls else None,
            "per_tool_failures": dict(Counter(t["name"] for t in failed)),
            "user_interrupts": len(canceled),
            "user_interrupt_rate": round(len(canceled) / total_tool_calls, 4) if total_tool_calls else None,
            "exec_nonzero_exit": sum(1 for t in tool_calls
                                      if t.get("exit_code") not in (None, 0)
                                      and t["inference_tool"] == "exec"),
        },
        "k4_truncation": {
            "assistant_turns": len(assistant),
            "max_tokens_finishes": truncated_finishes,
            "truncation_rate": round(truncation_rate, 4) if truncation_rate is not None else None,
        },
        "k5_cache_efficiency": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
            "cache_hit_ratio": cache_efficiency,
            "uncached_input_growth": uncached_input_growth,
            "no_cache_writes_recorded": cache_creation == 0,
        },
        "k6_tool_use_efficiency": {
            "distinct_tools": len(names),
            "tool_concentration": dict(names.most_common()),
            "mcp_batho_calls": len(batho_calls),
            "mcp_share": round(len(batho_calls) / total_tool_calls, 4) if total_tool_calls else None,
            "read_calls": read_like,
            "write_calls": write_like,
            "read_write_ratio": round(read_like / write_like, 2) if write_like else None,
            "duplicate_calls": duplicate_calls,
            "duplicate_batho_calls": duplicate_batho,
            "avg_result_chars": round(sum(result_chars) / len(result_chars)) if result_chars else 0,
            "max_result_chars": max(result_chars) if result_chars else 0,
            "pagination_used": sum(1 for t in batho_calls
                                   if {"limit", "offset"} & set(t["arg_keys"])),
        },
        "k7_interaction_overhead": {
            "ask_user_question_calls": names.get("ask_user_question", 0),
            "skill_invocations": len(model["skill_invocations"]),
        },
        "k8_terminal_use": terminal_analysis(model, include_commands),
        "k9_subagents": subagent_analysis(model),
        "_totals": {
            "total_messages": total_messages,
            "total_tool_calls": total_tool_calls,
        },
    }
    if fidelity == "reduced":
        kpis["k3_error_rates"]["tool_failure_rate"] = None
        kpis["k3_error_rates"]["failed"] = None
    return kpis


# ---------------------------------------------------------------------------
# Detectors (D1-D8) — grounded in Batho MCP instructions + skill hard rules
# ---------------------------------------------------------------------------


def is_refine_session(model: dict) -> bool:
    """True when the session follows the batho-refine protocol (T23/F2).

    Refine sessions are refine_report-first, not graph_overview-first, so
    the orientation (D1) and freshness-gate (D6) detectors are not
    assessable there. Detected via a batho-refine skill invocation or a
    refinement-loop tool mix (>= 3 distinct refinement-loop MCP tools).
    """
    if any(inv.get("skill") == REFINE_SKILL_NAME
           for inv in model.get("skill_invocations") or []):
        return True
    mcp_tools = {t.get("mcp_tool") for t in model.get("tool_calls") or []}
    return len(mcp_tools & REFINE_LOOP_TOOLS) >= 3


def run_detectors(model: dict, kpis: dict) -> list[dict]:
    findings = []
    tool_calls = model["tool_calls"]
    batho = [t for t in tool_calls if t["is_batho_mcp"]]
    order_ok = model["order_source"] == "messages"
    refine_session = is_refine_session(model)

    def add(detector, severity, title, evidence, rule, root_cause, remedy, waste):
        findings.append({
            "detector": detector, "severity": severity, "title": title,
            "evidence": evidence, "rule_violated": rule,
            "root_cause": root_cause, "remedy": remedy, "waste_estimate": waste,
        })

    # D1/D6 — refine-session protocol note (T23/F2): the orientation and
    # freshness-gate detectors are skipped entirely for refine sessions
    # (refine_report-first, not graph_overview-first); one informational
    # finding-free note is emitted instead.
    if refine_session:
        add("D1/D6", "Info",
            "D1/D6 skipped: refine-session protocol "
            "(refine_report-first, not graph_overview-first)",
            [],
            "n/a",
            "refine sessions follow the batho-refine protocol",
            "n/a",
            "none")

    # D1 — orientation: graph_overview before filtered graph reads on first touch
    if order_ok and batho and not refine_session:
        first_graph_idx = next((i for i, t in enumerate(tool_calls)
                                if t["is_batho_mcp"] and t["mcp_tool"] in GRAPH_READ_TOOLS), None)
        if first_graph_idx is not None:
            overview_before = any(
                t["is_batho_mcp"] and t["mcp_tool"] == "graph_overview"
                for t in tool_calls[:first_graph_idx]
            )
            first = tool_calls[first_graph_idx]
            if not overview_before and first["mcp_tool"] != "graph_overview":
                add("D1", "Medium", "Filtered graph query before graph_overview",
                    [f"{first['tool_call_id']}: mcp:batho:{first['mcp_tool']} "
                     f"(args: {', '.join(first['arg_keys'])}) was the first graph read"],
                    "batho/mcp/instructions.py: 'graph_overview FIRST for any unfamiliar "
                    "codebase ... do NOT call graph_query or get_file_graph before this'",
                    "orientation discipline missing — context built from narrow queries",
                    "Call graph_overview (response_format=summary) once before filtered reads",
                    "repeated re-orientation queries")

    # D2 — repeated identical MCP calls (T23/F3: legitimate re-validation
    # is not trust deficit — dry_run refine_apply re-checks and repeats that
    # follow a mutating call are capped at Low; true trust-deficit
    # duplicates keep today's High/Medium thresholds)
    if batho:
        sigs = Counter((t["name"], t["args_hash"]) for t in batho)
        index_of_call = {t["tool_call_id"]: i for i, t in enumerate(tool_calls)}
        for (name, sig), count in sigs.items():
            if count >= DUPLICATE_THRESHOLD:
                group = [t for t in batho
                         if t["name"] == name and t["args_hash"] == sig]
                call_ids = [t["tool_call_id"] for t in group]
                positions = sorted(index_of_call[cid] for cid in call_ids)
                group_id_set = set(call_ids)
                # Intervening mutation = a DIFFERENT state-changing call
                # between the first and last repeat; the repeats themselves
                # never count (a tripled mutating call is a trust deficit,
                # not a re-check rhythm).
                between = [t for t in tool_calls[positions[0] + 1:positions[-1]]
                           if t["tool_call_id"] not in group_id_set]
                mutated_between = any(
                    t.get("inference_tool") in WRITE_LIKE_INFERENCE
                    or t.get("mcp_tool") in REFINE_MUTATING_TOOLS
                    for t in between)
                first = group[0]
                dry_run_revalidation = (
                    name == "mcp:batho:refine_apply"
                    and "dry_run" in first["arg_keys"]
                    and first["raw_input"].get("dry_run") is True
                )
                if dry_run_revalidation:
                    severity = "Low"
                    title = (f"Identical MCP call repeated {count}x: {name} "
                             "(dry_run re-validation, authoring loop)")
                    root_cause = ("dry_run re-validation after plugin edits "
                                  "(authoring loop) — args identical because "
                                  "the tool takes no file content")
                elif mutated_between:
                    severity = "Low"
                    title = (f"Identical MCP call repeated {count}x: {name} "
                             "(state re-check after a mutating call)")
                    root_cause = "state re-check after a mutating call"
                else:
                    severity = "High" if count >= 3 else "Medium"
                    title = f"Identical MCP call repeated {count}x: {name}"
                    root_cause = "result not retained or trust deficit — same query re-issued"
                add("D2", severity, title,
                    [f"{i}: {name} (args_hash {sig})" for i in call_ids],
                    "Anthropic tool-eval guidance: many redundant tool calls signal a need "
                    "to right-size pagination / token-limit parameters",
                    root_cause,
                    "reuse the prior result; right-size limit/offset pagination instead of re-querying",
                    f"{count - 1} redundant call(s)")

    # D3 — over-fetching
    for t in batho:
        if t["raw_input"].get("response_format") == "detailed":
            add("D3", "Low", "detailed response_format used",
                [f"{t['tool_call_id']}: mcp:batho:{t['mcp_tool']} response_format=detailed"],
                "batho skill token budgets: 'detailed only for deep dives'",
                "verbose output requested where concise suffices",
                "default to response_format=concise; reserve detailed for deep dives",
                "token overhead per call")
        if t["mcp_tool"] in ("graph_query", "search_entities") and "limit" not in t["arg_keys"]:
            add("D3", "Low", f"{t['mcp_tool']} without explicit limit",
                [f"{t['tool_call_id']}: args keys {t['arg_keys']}"],
                "batho skill token budgets: paginate with limit/offset "
                "(search_entities limit=25, graph_query limit=50)",
                "reliance on server defaults may over-return",
                "pass explicit limit (25-50) and paginate via offset",
                "potential oversized responses")
    for t in tool_calls:
        if t["result_chars"] > LARGE_RESULT_CHARS:
            add("D3", "Medium", "Very large tool result ingested",
                [f"{t['tool_call_id']}: {t['name']} returned ~{t['result_chars']} chars"],
                "Anthropic context-engineering guidance: tool results must be "
                "token-efficient (paginated/filtered)",
                "unfiltered/unpaginated result consumed context",
                "narrow the query (filters, limit, response_format) before ingesting",
                f"~{t['result_chars'] // 4} tokens of context")

    # D4 — grep/read where graph tools apply (batho skill file-read cap)
    reads = [t for t in tool_calls if t["inference_tool"] in READ_LIKE_INFERENCE]
    graph_calls = len(batho)
    if reads:
        ratio = len(reads) / max(graph_calls, 1)
        if graph_calls == 0 and len(reads) > READ_CAP:
            sev = "High"
        elif len(reads) > READ_CAP and ratio > 3:
            sev = "Medium"
        else:
            sev = None
        if sev:
            add("D4", sev, f"Read/grep-heavy session ({len(reads)} reads vs {graph_calls} graph calls)",
                [f"{len(reads)}x read/grep calls; read:graph ratio {ratio:.1f}"],
                "batho skill file-read cap: 'if you have read >3 files just to understand, "
                "stop and re-query the graph'; routing table maps structural questions "
                "to search_entities/get_entity",
                "grep-era habits instead of graph queries",
                "route structural questions to Batho graph tools (search_entities, "
                "get_entity, trace_path)",
                "token + latency overhead per avoided graph call")

    # D5 — multi-repo discipline
    list_repos = [t for t in batho if t["mcp_tool"] == "list_repos"]
    if len(list_repos) > 1:
        add("D5", "Low", f"list_repos called {len(list_repos)}x",
            [t["tool_call_id"] for t in list_repos],
            "batho MCP tool docstring: list_repos 'DO NOT call repeatedly — call once'",
            "registry state not retained between calls",
            "call list_repos once per session; remember the registry",
            "redundant call(s)")
    explicit_repo = [t for t in batho if "repo" in t["arg_keys"]]
    implicit = [t for t in batho if "repo" not in t["arg_keys"] and t["mcp_tool"] not in
                ("list_repos", "batho_status")]
    if explicit_repo and implicit:
        if refine_session:
            # T23/F2: the sticky default repo is the sanctioned path for
            # refine sessions — informational only.
            add("D5", "Info", "Inconsistent repo parameter usage",
                [f"{len(explicit_repo)} calls with explicit repo; {len(implicit)} relying on default"],
                "batho skill hard rule 3: 'Multi-repo: resolve via list_repos; never assume default'",
                "sticky default repo is the sanctioned path for refine sessions",
                "pass repo explicitly on every Batho MCP call",
                "risk of querying the wrong repo")
        else:
            add("D5", "Low", "Inconsistent repo parameter usage",
                [f"{len(explicit_repo)} calls with explicit repo; {len(implicit)} relying on default"],
                "batho skill hard rule 3: 'Multi-repo: resolve via list_repos; never assume default'",
                "default-repo assumption on a multi-repo registry",
                "pass repo explicitly on every Batho MCP call",
                "risk of querying the wrong repo")

    # D6 — freshness gate (batho skill hard rule 1)
    if order_ok and batho and not refine_session:
        status_calls = [i for i, t in enumerate(tool_calls)
                        if t["is_batho_mcp"] and t["mcp_tool"] == "batho_status"]
        first_batho_graph = next((i for i, t in enumerate(tool_calls)
                                  if t["is_batho_mcp"] and t["mcp_tool"] in GRAPH_READ_TOOLS), None)
        if first_batho_graph is not None and not status_calls:
            add("D6", "High", "No batho_status before graph reads (freshness gate skipped)",
                ["zero mcp:batho:batho_status calls in session"],
                "batho skill hard rule 1: 'Freshness gate first: batho_status before any "
                "graph read. Stale -> patch -> re-check'",
                "artifact freshness never verified",
                "call batho_status once before the first graph read",
                "risk of analyzing a stale artifact")
        elif status_calls and first_batho_graph is not None and status_calls[0] > first_batho_graph:
            add("D6", "High", "batho_status called AFTER first graph read",
                [f"first batho_status at call #{status_calls[0]}; first graph read at #{first_batho_graph}"],
                "batho skill hard rule 1: batho_status before any graph read",
                "freshness gate ordering violated",
                "run the freshness gate before the first graph query",
                "stale-artifact risk")
        if len(status_calls) > 3:
            add("D6", "Low", f"batho_status called {len(status_calls)}x",
                [f"{len(status_calls)} calls"],
                "batho_status docstring: status is idempotent; no need to re-check repeatedly",
                "freshness state not trusted between calls",
                "cache the batho_status result for the session",
                "redundant call(s)")

    # D7 — MCP failures and recovery
    failed_batho = [i for i, t in enumerate(tool_calls)
                    if t["is_batho_mcp"] and t["status"] == "failed"]
    for i in failed_batho:
        t = tool_calls[i]
        follow_up = any(x["is_batho_mcp"] for x in tool_calls[i + 1:i + 4])
        add("D7", "Medium" if follow_up else "High",
            f"Failed Batho MCP call: mcp:batho:{t['mcp_tool']}",
            [f"{t['tool_call_id']}: status=failed (args keys: {t['arg_keys']})"],
            "batho/mcp/instructions.py error recovery: 'Tool errors carry a hint field in "
            "structuredContent — follow it' (repo not found -> list_repos, entity not "
            "found -> search_entities)",
            "recovered with a follow-up Batho call" if follow_up
            else "no Batho follow-up — tool abandoned after failure",
            "follow the structuredContent hint; retry with corrected parameters",
            "lost turn(s) on failed call")

    # D8 — truncation awareness
    truncated_results = [t for t in tool_calls if t.get("truncated_result")]
    if truncated_results:
        add("D8", "Medium", f"{len(truncated_results)} tool result(s) arrived truncated",
            [f"{t['tool_call_id']}: {t['name']} result contains '[truncated]' marker" for t in truncated_results],
            "Batho MCP token budgeting: truncation marker means max_tokens exceeded; "
            "retry with lower max_tokens or paginate",
            "oversized queries without budget adjustment",
            "on retry, lower max_tokens, add limit/offset, or use response_format=concise",
            "re-fetch cost per truncated result")
    tr = (kpis.get("k4_truncation") or {}).get("truncation_rate")
    if tr and tr > 0.1:
        add("D8", "Medium", f"Assistant truncation rate {tr:.0%} (finish_reason=max_tokens)",
            [f"{kpis['k4_truncation']['max_tokens_finishes']} of "
             f"{kpis['k4_truncation']['assistant_turns']} turns hit max_tokens"],
            "turn budgeting: repeatedly hitting max_tokens signals overlong single turns",
            "overlong generations without splitting the task",
            "split work into smaller steps; lower response_format verbosity on tools",
            "regenerated turns")

    return findings


# ---------------------------------------------------------------------------
# Skill signals (S1-S5)
# ---------------------------------------------------------------------------


def skill_signals(model: dict, findings: list[dict]) -> dict:
    invoked = Counter(inv["skill"] for inv in model["skill_invocations"])
    d_by_id = {f["detector"] for f in findings}

    compliance = {
        "freshness_gate": ("violation" if "D6" in d_by_id else
                            "pass" if model["order_source"] == "messages" and
                            any(t["is_batho_mcp"] for t in model["tool_calls"])
                            else "not_assessable"),
        "file_read_cap": "violation" if "D4" in d_by_id else (
            "pass" if model["order_source"] == "messages" else "not_assessable"),
        "tier3_tools_respected": "violation" if any(
            t["is_batho_mcp"] and t["mcp_tool"] in TIER3_TOOLS
            for t in model["tool_calls"]) else "pass",
        "token_budgets": "violation" if any(
            f["detector"] == "D3" and "response_format" in f["title"]
            for f in findings) else "not_assessable",
        "user_gates": "not_assessable (approval events are not recorded in session logs)",
    }

    per_skill = {}
    for skill, count in invoked.items():
        segs = [s for s in model["skill_segments"] if s["skill"] == skill]
        per_skill[skill] = {
            "invocations": count,
            "phases": sorted({inv["phase"] for inv in model["skill_invocations"]
                              if inv["skill"] == skill}),
            "segment_tool_calls": sum(s["tool_calls"] for s in segs),
            "segment_failed_calls": sum(s["failed_calls"] for s in segs),
            "segment_batho_mcp_calls": sum(s["batho_mcp_calls"] for s in segs),
            "re_invocation_flag": count > 1,
        }

    interrupts_after_skill = 0
    for inv in model["skill_invocations"]:
        for t in model["tool_calls"][inv["seq"] + 1:]:
            if t["canceled"]:
                interrupts_after_skill += 1
                break
            if t["inference_tool"] == "skill":
                break

    return {
        "s1_skills_activated_cogs": model["skills_activated"],
        "s1_skills_invoked": dict(invoked),
        "s2_routing_compliance": compliance,
        "s3_per_skill_cost": per_skill,
        "s4_re_invocations": {k: v["invocations"] for k, v in per_skill.items()
                              if v["re_invocation_flag"]},
        "s5_interrupts_after_skill_invocation": interrupts_after_skill,
    }


# ---------------------------------------------------------------------------
# Health score (transparent heuristic composite — not a benchmark)
# ---------------------------------------------------------------------------


def health_score(kpis: dict, findings: list[dict]) -> dict:
    k3 = kpis["k3_error_rates"]
    k4 = kpis["k4_truncation"]
    k5 = kpis["k5_cache_efficiency"]
    k6 = kpis["k6_tool_use_efficiency"]

    failure_rate = k3.get("tool_failure_rate") or 0
    truncation_rate = k4.get("truncation_rate") or 0
    cache_eff = k5.get("cache_hit_ratio")
    batho_total = max(k6.get("mcp_batho_calls") or 0, 1)
    redundancy_share = (k6.get("duplicate_batho_calls") or 0) / batho_total

    penalty = (
        failure_rate * 30
        + truncation_rate * 15
        + redundancy_share * 15
    )
    if cache_eff is not None:
        penalty += (1 - cache_eff) * 10
    penalty += 5 * sum(1 for f in findings if f["severity"] == "High")
    penalty += 2 * sum(1 for f in findings if f["severity"] == "Medium")
    score = max(0, min(100, round(100 - penalty)))
    grade = "A" if score >= 90 else "B" if score >= 80 else "C" if score >= 70 \
        else "D" if score >= 60 else "E"
    return {
        "score": score, "grade": grade,
        "formula": "100 - (30*failure_rate + 15*truncation_rate + 15*batho_redundancy_share "
                   "+ 10*(1-cache_hit_ratio) + 5*High + 2*Medium findings) — heuristic "
                   "composite, not a benchmark",
    }


# ---------------------------------------------------------------------------
# Trend index (kpi_index.jsonl)
# ---------------------------------------------------------------------------


def previous_index_entry(index_path: Path, session_id: str) -> dict | None:
    if not index_path.exists():
        return None
    prev = None
    try:
        with open(index_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("session_id") != session_id:
                    prev = entry  # latest entry from a different session
    except OSError:
        return None
    return prev


def append_kpi_index(index_path: Path, analysis: dict) -> None:
    k = analysis["kpis"]
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "session_id": analysis["header"]["session_id"],
        "source": analysis["source"],
        "source_sha256": analysis["source_sha256"],
        "analyzer_version": ANALYZER_VERSION,
        "schema_version": SCHEMA_VERSION,
        "deduped_messages": analysis.get("deduped_messages", 0),
        "health_score": analysis["health"]["score"],
        "input_tokens": k["k5_cache_efficiency"]["input_tokens"],
        "output_tokens": k["k5_cache_efficiency"]["output_tokens"],
        "cache_hit_ratio": k["k5_cache_efficiency"]["cache_hit_ratio"],
        "tool_calls": k["k3_error_rates"]["tool_calls"],
        "tool_failure_rate": k["k3_error_rates"]["tool_failure_rate"],
        "truncation_rate": k["k4_truncation"]["truncation_rate"],
        "turns_per_user_request": k["k1_task_speed"]["turns_per_user_request"],
        "tool_calls_per_user_request": k["k1_task_speed"]["tool_calls_per_user_request"],
        "batho_mcp_calls": k["k6_tool_use_efficiency"]["mcp_batho_calls"],
        "duplicate_batho_calls": k["k6_tool_use_efficiency"]["duplicate_batho_calls"],
        "exec_calls": k["k8_terminal_use"]["exec_calls"],
        "exec_nonzero_exits": k["k8_terminal_use"]["nonzero_exits"],
        "subagent_calls": k["k9_subagents"]["subagent_tool_calls"],
        "findings": len(analysis["findings"]),
    }
    with open(index_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------


def _arrow(curr, prev) -> str:
    if curr is None or prev is None:
        return "-"
    delta = curr - prev
    if abs(delta) < 1e-9:
        return "="
    return f"{'↑' if delta > 0 else '↓'} {delta:+.4g}"


def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:,.4g}"
    return f"{v:,}"


def render_report(a: dict, prev: dict | None) -> str:
    h = a["header"]
    k = a["kpis"]
    lines = []
    lines.append(f"# Session Analysis Report: {h.get('title') or h['session_id']} ({h['session_id']})")
    lines.append("")
    lines.append(f"**Generated:** {a['generated_at']} | **Analyzer:** v{ANALYZER_VERSION} "
                 f"({SCHEMA_VERSION}) | **Fidelity:** {a['fidelity']}")
    lines.append(f"**Input:** `{a['source']}` (sha256 `{a['source_sha256'][:12]}…`, "
                 f"{a['source_bytes']:,} bytes)")
    meta_bits = [x for x in (h.get("model"), h.get("backend"), h.get("agent_mode")) if x]
    lines.append(f"**Session:** {' · '.join(meta_bits) if meta_bits else '-'} | "
                 f"**Duration:** {_fmt(k['k1_task_speed']['session_wall_clock_s'])} s | "
                 f"**Health:** {a['health']['score']}/100 (grade {a['health']['grade']})")
    lines.append("")

    # 1. Executive summary
    lines.append("## 1. Executive Summary")
    lines.append("")
    sev = Counter(f["severity"] for f in a["findings"])
    # Info findings are informational notes, never inefficiencies: they are
    # rendered and counted but excluded from the top-inefficiency pick.
    ranked = [f for f in a["findings"] if f["severity"] != "Info"]
    top = max(ranked, key=lambda f: SEVERITY_ORDER.index(f["severity"])) \
        if ranked else None
    sev_summary = (f"{sev.get('High', 0)} High / {sev.get('Medium', 0)} Medium / "
                   f"{sev.get('Low', 0)} Low")
    if sev.get("Info"):
        sev_summary += f" / {sev['Info']} Info"
    lines.append(f"- **Health score {a['health']['score']}/100 (grade {a['health']['grade']})** — "
                 f"{len(a['findings'])} finding(s): {sev_summary}.")
    if top:
        lines.append(f"- **Top inefficiency:** [{top['detector']}] {top['title']} — "
                     f"{top['waste_estimate']}.")
    k5 = k["k5_cache_efficiency"]
    if k5["cache_hit_ratio"] is not None:
        lines.append(f"- **Cache efficiency:** {k5['cache_hit_ratio']:.1%} hit ratio "
                     f"({_fmt(k5['cache_read_tokens'])} cache-read vs "
                     f"{_fmt(k5['input_tokens'])} uncached input tokens).")
    lines.append(f"- **Volume:** {k['_totals']['total_messages']} messages, "
                 f"{k['_totals']['total_tool_calls']} tool calls, "
                 f"{k['k1_task_speed']['user_requests']} user requests.")
    lines.append("")

    # 2. KPI dashboard
    lines.append("## 2. KPI Dashboard")
    lines.append("")
    lines.append("| KPI | Value | vs previous analyzed session |")
    lines.append("|---|---|---|")

    def row(label, curr, prev_key=None, fmt=_fmt):
        pv = prev.get(prev_key) if prev and prev_key else None
        lines.append(f"| {label} | {fmt(curr)} | {_arrow(curr, pv)} |")

    k1, k2, k3, k4, k6 = (k["k1_task_speed"], k["k2_generation_speed"],
                          k["k3_error_rates"], k["k4_truncation"], k["k6_tool_use_efficiency"])
    row("K1 Wall clock (s)", k1["session_wall_clock_s"])
    row("K1 Turns per user request", k1["turns_per_user_request"], "turns_per_user_request")
    row("K1 Tool calls per user request", k1["tool_calls_per_user_request"],
        "tool_calls_per_user_request")
    row("K1 Turn duration p50 (ms)", k1["turn_duration_p50_ms"])
    row("K2 Avg tokens/sec", k2["avg_tokens_per_sec"])
    row("K2 Avg output tokens/turn", k2["avg_output_tokens_per_turn"])
    row("K3 Tool failure rate", k3["tool_failure_rate"], "tool_failure_rate")
    row("K3 User interrupts", k3["user_interrupts"])
    row("K4 Truncation rate", k4["truncation_rate"], "truncation_rate")
    row("K5 Cache hit ratio", k5["cache_hit_ratio"], "cache_hit_ratio")
    growth = k5.get("uncached_input_growth")
    row("K5 Uncached input/turn growth (Q4/Q1)",
        growth["growth_ratio"] if growth else None)
    row("K6 Batho MCP share of calls", k6["mcp_share"])
    row("K6 Duplicate Batho calls", k6["duplicate_batho_calls"], "duplicate_batho_calls")
    row("K6 Read:write ratio", k6["read_write_ratio"])
    row("K7 ask_user_question calls", k["k7_interaction_overhead"]["ask_user_question_calls"])
    lines.append("")
    lines.append(f"*Prior-session deltas from `{a['index_path']}` "
                 f"({'no prior entries' if not prev else 'latest other session: ' + str(prev.get('session_id'))}). "
                 "Batho G1/G2 targets (80% fewer tool calls / 75% fewer tokens vs raw reads) "
                 "are aspirational — no runnable benchmark suite exists yet.*")
    lines.append("")

    # 3. Batho Graph & MCP analysis
    lines.append("## 3. Batho Graph & MCP Analysis")
    lines.append("")
    if a["findings"]:
        for f in a["findings"]:
            lines.append(f"### [{f['detector']}] {f['title']} — {f['severity']}")
            lines.append("")
            lines.append(f"- **Evidence:** {'; '.join(f['evidence'])}")
            lines.append(f"- **Rule violated:** {f['rule_violated']}")
            lines.append(f"- **Root cause:** {f['root_cause']}")
            lines.append(f"- **Remedy:** {f['remedy']}")
            lines.append(f"- **Waste estimate:** {f['waste_estimate']}")
            lines.append("")
    else:
        lines.append(a["not_assessable_note"])
        lines.append("")

    # 4. Terminal & process use
    lines.append("## 4. Terminal & Process Use")
    lines.append("")
    k8 = k["k8_terminal_use"]
    if k8["exec_calls"]:
        lines.append(f"**{k8['exec_calls']} shell commands** "
                     f"({k8['chained_commands']} chained with `&&`, "
                     f"{k8['distinct_command_families']} distinct families, "
                     f"~{k8['terminal_output_chars']:,} chars of terminal output ingested).")
        lines.append("")
        lines.append("| Command family | Calls |")
        lines.append("|---|---|")
        for fam, n in k8["top_command_families"].items():
            lines.append(f"| `{fam}` | {n} |")
        lines.append("")
        exits = k8["exit_distribution"]
        lines.append(f"**Exit codes:** {exits.get('ok', 0)} ok · "
                     f"{exits.get('nonzero', 0)} nonzero · "
                     f"{exits.get('no_exit_recorded', 0)} no exit recorded.")
        lines.append("")
        if k8["nonzero_exits"]:
            lines.append("**Nonzero-exit commands** (failure candidates — "
                         "inspect for retry loops or swallowed errors):")
            lines.append("")
            lines.append("| Tool call | Family | Exit |" +
                         (" Command |" if k8["commands_recorded"] else ""))
            lines.append("|---|---|---|" + ("---|" if k8["commands_recorded"] else ""))
            for e in k8["nonzero_commands"]:
                row = f"| `{e['tool_call_id']}` | `{e['family']}` | {e['exit_code']} |"
                if k8["commands_recorded"]:
                    row += f" `{e.get('command', '')}` |"
                lines.append(row)
            lines.append("")
        if not k8["commands_recorded"]:
            lines.append("*Command text is omitted by default (PII governance); "
                         "re-run with `--include-commands` to retain it.*")
            lines.append("")
    else:
        lines.append("No shell (exec) calls in this session.")
        lines.append("")

    k9 = k["k9_subagents"]
    if k9["subagent_heads_recorded"] or k9["subagent_tool_calls"]:
        lines.append(f"**Subagents:** {k9['subagent_tool_calls']} run_subagent call(s) "
                     f"({k9['subagent_failed']} failed); "
                     f"{k9['subagent_heads_recorded']} agent head(s) recorded "
                     f"({k9['distinct_agents']} distinct agents). "
                     f"Window-tool rows: {k9['window_tool_rows']}; "
                     f"timing rows: {k9['timing_rows']}.")
        lines.append("")

    # 5. Skill effectiveness
    lines.append("## 5. Skill Effectiveness")
    lines.append("")
    s = a["skills"]
    if s["s1_skills_invoked"]:
        lines.append("| Skill | Invocations | Phases | Segment tool calls | Failed | Batho MCP | Re-invoked |")
        lines.append("|---|---|---|---|---|---|---|")
        for skill, v in s["s3_per_skill_cost"].items():
            lines.append(f"| {skill} | {v['invocations']} | {v['phases']} | "
                         f"{v['segment_tool_calls']} | {v['segment_failed_calls']} | "
                         f"{v['segment_batho_mcp_calls']} | {'yes' if v['re_invocation_flag'] else 'no'} |")
        lines.append("")
        lines.append("**Routing compliance (mechanical checks):**")
        lines.append("")
        lines.append("| Check | Verdict |")
        lines.append("|---|---|")
        for check, verdict in s["s2_routing_compliance"].items():
            lines.append(f"| {check} | {verdict} |")
        lines.append("")
        if s["s4_re_invocations"]:
            lines.append(f"**S4 re-invocations:** {s['s4_re_invocations']} — verify whether "
                         "each re-invocation was necessary or indicates ambiguous skill "
                         "trigger text.")
            lines.append("")
        if s["s5_interrupts_after_skill_invocation"]:
            lines.append(f"**S5:** {s['s5_interrupts_after_skill_invocation']} user "
                         "interrupt(s) occurred inside skill segments — inspect those phases "
                         "for friction.")
            lines.append("")
        lines.append("*LLM step (workflow Step 4): compare observed usage against the current "
                     "SKILL.md texts (`~/.agents/skills/<skill>/SKILL.md`) and draft "
                     "line-level skill improvements.*")
        lines.append("")
    else:
        lines.append(a["not_assessable_note"])
        lines.append("")

    # 6. Recommendations
    lines.append("## 6. Recommendations")
    lines.append("")
    if a["findings"]:
        lines.append("| Priority | Finding | Remedy | Expected impact |")
        lines.append("|---|---|---|---|")
        order = {"High": "P0", "Medium": "P1", "Low": "P2", "Info": "P3"}
        for f in sorted(a["findings"], key=lambda x: SEVERITY_ORDER.index(x["severity"])):
            lines.append(f"| {order[f['severity']]} | [{f['detector']}] {f['title']} | "
                         f"{f['remedy']} | {f['waste_estimate']} |")
        lines.append("")
    else:
        lines.append("No mechanical findings — see data-quality notes.")
        lines.append("")

    # 7. Data quality
    lines.append("## 7. Data Quality Notes")
    lines.append("")
    if a["data_quality_flags"]:
        for flag in a["data_quality_flags"]:
            lines.append(f"- {flag}")
    else:
        lines.append("- None.")
    lines.append("")

    # 8. Appendix
    lines.append("## 8. Appendix")
    lines.append("")
    lines.append("### Tool-call ledger")
    lines.append("")
    lines.append("| # | Tool | Status | Interrupted | Exit | Arg keys | Result chars |")
    lines.append("|---|---|---|---|---|---|---|")
    for i, t in enumerate(a["tool_ledger"], 1):
        lines.append(f"| {i} | `{t['name']}` | {t['status']} | {'yes' if t['canceled'] else ''} | "
                     f"{t['exit_code'] if t['exit_code'] is not None else ''} | "
                     f"{', '.join(t['arg_keys'])} | {t['result_chars']:,} |")
    if a["phases"]:
        lines.append("")
        lines.append("### Phase breakdown")
        lines.append("")
        lines.append("| Phase | Messages | Assistant turns | Tool calls | Output tokens |")
        lines.append("|---|---|---|---|---|")
        for p in a["phases"]:
            lines.append(f"| {p['label']} | {p['messages']} | {p['assistant_turns']} | "
                         f"{p['tool_calls']} | {p['output_tokens']:,} |")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(f"*Reproducibility: analyzer v{ANALYZER_VERSION}, schema {SCHEMA_VERSION}, "
                 f"input sha256 `{a['source_sha256']}`. Deterministic findings — "
                 "re-running on the same input yields identical findings and health "
                 "score; persisted bytes differ only in generated_at timestamps "
                 "(report + kpi index entry). Health-score formula: "
                 + a["health"]["formula"] + ".*")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def analyze_file(path: Path, out_dir: Path, save: bool = True,
                 include_commands: bool = False) -> dict:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw)
        model = normalize_json_session(data, path)
    else:
        model = normalize_md_session(raw, path)

    kpis = compute_kpis(model, include_commands)
    findings = run_detectors(model, kpis)
    skills = skill_signals(model, findings)
    health = health_score(kpis, findings)

    # persisted tool ledger: PII-safe by default (no titles, no argument
    # values); --include-commands retains shell command text for terminal
    # forensics.
    ledger = [{
        "name": t["name"], "status": t["status"], "canceled": t["canceled"],
        "exit_code": t.get("exit_code"), "arg_keys": t["arg_keys"],
        "result_chars": t["result_chars"],
        **({"command": str(t["raw_input"].get("command") or "")[:200]}
           if include_commands and (t["inference_tool"] == "exec" or t["kind"] == "exec")
           else {}),
    } for t in model["tool_calls"]]

    index_path = out_dir / "kpi_index.jsonl"
    prev = previous_index_entry(index_path, model["header"]["session_id"])

    date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    sid = model["header"]["session_id"]
    analysis = {
        "schema_version": SCHEMA_VERSION,
        "analyzer_version": ANALYZER_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": model["source"],
        "source_sha256": sha256_file(path),
        "source_bytes": path.stat().st_size,
        "fidelity": model["fidelity"],
        "order_source": model["order_source"],
        "deduped_messages": model.get("deduped_messages", 0),
        "header": model["header"],
        "kpis": kpis,
        "findings": findings,
        "skills": skills,
        "health": health,
        "data_quality_flags": model["data_quality_flags"],
        "tool_ledger": ledger,
        "phases": model["phases"],
        "not_assessable_note": (
            "NOT ASSESSABLE from this input: detectors require per-call metadata "
            "(_meta tool names, statuses, arguments) that the markdown export does "
            "not preserve — re-run on the JSON export."
            if model["fidelity"] == "reduced" else
            "No mechanical findings detected by D1-D8."
        ),
        "index_path": str(index_path),
    }

    if save:
        out_dir.mkdir(parents=True, exist_ok=True)
        # Reduced-fidelity (markdown) outputs get a distinct suffix so they
        # never clobber the full-fidelity report of the same session.
        suffix = "" if model["fidelity"] == "full" else "_reduced"
        json_path = out_dir / f"analysis_{sid}_{date_tag}{suffix}.json"
        md_path = out_dir / f"analysis_{sid}_{date_tag}{suffix}.md"
        json_path.write_text(
            json.dumps(analysis, indent=2, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8")
        md_path.write_text(render_report(analysis, prev) + "\n", encoding="utf-8")
        append_kpi_index(index_path, analysis)
        analysis["saved_json"] = str(json_path)
        analysis["saved_md"] = str(md_path)
    return analysis


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Deterministic Batho session analyzer for exported agent session logs")
    parser.add_argument("inputs", nargs="+", help="Session export file(s): .json (preferred) or .md")
    parser.add_argument("--out-dir", default=None,
                        help="Output directory (default: <input dir>/analysis)")
    parser.add_argument("--no-save", action="store_true",
                        help="Print digest only; do not write report files or index")
    parser.add_argument("--include-commands", action="store_true",
                        help="Retain shell command text in the analysis (default: "
                             "families + exit codes only, per PII governance)")
    args = parser.parse_args(argv)

    exit_code = 0
    for raw_path in args.inputs:
        path = Path(raw_path).expanduser()
        if not path.exists():
            print(f"error: {path} not found", file=sys.stderr)
            exit_code = 2
            continue
        out_dir = Path(args.out_dir).expanduser() if args.out_dir else path.parent / "analysis"
        try:
            a = analyze_file(path, out_dir, save=not args.no_save,
                             include_commands=args.include_commands)
        except (
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            UnicodeDecodeError,
            OSError,
        ) as exc:
            print(f"error: failed to analyze {path}: {exc}", file=sys.stderr)
            exit_code = 2
            continue

        k = a["kpis"]
        h = a["health"]
        print(f"\n=== {a['header']['session_id']} ({a['fidelity']} fidelity) ===")
        print(f"Health: {h['score']}/100 (grade {h['grade']}) | "
              f"findings: {len(a['findings'])}")
        print(f"Messages: {k['_totals']['total_messages']} | "
              f"user requests: {k['k1_task_speed']['user_requests']} | "
              f"tool calls: {k['_totals']['total_tool_calls']} | "
              f"Batho MCP: {k['k6_tool_use_efficiency']['mcp_batho_calls']}")
        print(f"Failure rate: {k['k3_error_rates']['tool_failure_rate']} | "
              f"truncation rate: {k['k4_truncation']['truncation_rate']} | "
              f"cache hit: {k['k5_cache_efficiency']['cache_hit_ratio']}")
        print(f"Skills invoked: {a['skills']['s1_skills_invoked'] or '-'} | "
              f"shell: {k['k8_terminal_use']['exec_calls']} cmds "
              f"({k['k8_terminal_use']['nonzero_exits']} nonzero) | "
              f"subagents: {k['k9_subagents']['subagent_tool_calls']}")
        for flag in a["data_quality_flags"]:
            print(f"  [data-quality] {flag}")
        if a.get("saved_md"):
            print(f"Saved: {a['saved_md']}")
            print(f"Saved: {a['saved_json']}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
