"""Task 23 — session analyzer fidelity: dedupe, detector gating, D2 severity.

Unit tests for scripts/analyze_session.py. The script lives outside any
package, so it is loaded via importlib from the scripts/ path. No batho
engine imports: every fixture is a tiny inline export dict or a model dict
shaped exactly like normalize_json_session's output.

Task 29 — export fidelity: the exporter module (scripts/export_devin_session.py)
is loaded the same way so the prompts fallback (F1), the per-row
content_persisted stamp (F3.2) and the analyzer's per-kind breakdown (F3.3)
are tested against the same inline fixtures.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "analyze_session.py"
_spec = importlib.util.spec_from_file_location("batho_analyze_session", _SCRIPT_PATH)
_an = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_an)

_EXPORT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "export_devin_session.py"
_ex_spec = importlib.util.spec_from_file_location("batho_export_devin_session", _EXPORT_PATH)
_ex = importlib.util.module_from_spec(_ex_spec)
_ex_spec.loader.exec_module(_ex)


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _msg_node(node_id, message_id, role, *, is_user_input=False,
              num_tokens=None, created_at=1_700_000_000_000, content=None):
    """One Devin export message_node (chat_message shape, minimal)."""
    cm = {"role": role}
    if message_id is not None:
        cm["message_id"] = message_id
    if content is not None:
        cm["content"] = content
    metadata = {}
    if is_user_input:
        metadata["is_user_input"] = True
    if num_tokens is not None:
        metadata["num_tokens"] = num_tokens
    if metadata:
        cm["metadata"] = metadata
    return {"node_id": node_id, "created_at": created_at, "chat_message": cm}


def _tool(cid, name, *, mcp_server=None, mcp_tool=None, inference_tool=None,
          arg_keys=(), raw_input=None, args_hash=None, status="succeeded"):
    """One normalized tool call, keyed exactly like normalize_tool_call."""
    if args_hash is None:
        args_hash = hashlib.sha1(
            json.dumps(sorted(arg_keys), default=str).encode()
        ).hexdigest()[:12]
    return {
        "tool_call_id": cid,
        "name": name,
        "mcp_server": mcp_server,
        "mcp_tool": mcp_tool,
        "is_batho_mcp": mcp_server == "batho",
        "inference_tool": inference_tool,
        "kind": None,
        "status": status,
        "canceled": False,
        "arg_keys": sorted(arg_keys),
        "args_hash": args_hash,
        "raw_input": dict(raw_input or {}),
        "result_chars": 0,
        "exit_code": None,
        "truncated_result": False,
    }


def _model(tool_calls=(), skill_invocations=(), order_source="messages"):
    """A model dict with every key normalize_json_session produces."""
    return {
        "source": "inline-test",
        "fidelity": "full",
        "header": {"session_id": "inline-test"},
        "messages": [],
        "tool_calls": list(tool_calls),
        "phases": [],
        "skills_activated": [],
        "skill_invocations": list(skill_invocations),
        "skill_segments": [],
        "subagent_heads": [],
        "window_tools": [],
        "row_times": [],
        "schema_inventory": [],
        "aggregated_metrics": {},
        "order_source": order_source,
        "data_quality_flags": [],
    }


def _detector_kpis():
    """Minimal kpis for run_detectors (only k4_truncation is read)."""
    return {"k4_truncation": {}}


def _finding(detector, severity):
    return {"detector": detector, "severity": severity, "title": "t",
            "evidence": [], "rule_violated": "r", "root_cause": "c",
            "remedy": "m", "waste_estimate": "w"}


# ---------------------------------------------------------------------------
# F1 — message dedupe
# ---------------------------------------------------------------------------


def test_dedupe_message_nodes():
    data = {
        "id": "sess-dedupe",
        "message_nodes": [
            _msg_node("n1", "m1", "user", is_user_input=True,
                      created_at=1_700_000_000_000),
            _msg_node("n2", "m2", "assistant", num_tokens=10,
                      created_at=1_700_000_001_000),
            _msg_node("n3", "m2", "assistant", num_tokens=10,
                      created_at=1_700_000_002_000),  # duplicate of m2
            _msg_node("n4", "m3", "user", is_user_input=True,
                      created_at=1_700_000_003_000),
            _msg_node("n5", "m4", "assistant", num_tokens=5,
                      created_at=1_700_000_004_000),
            _msg_node("n6", "m4", "assistant", num_tokens=5,
                      created_at=1_700_000_005_000),  # duplicate of m4
        ],
        "tool_call_state": [],
    }
    model = _an.normalize_json_session(data, Path("sess-dedupe.json"))

    # first occurrence kept, order preserved
    assert [m["node_id"] for m in model["messages"]] == ["n1", "n2", "n4", "n5"]
    assert len(model["messages"]) == 4
    # phases reflect the deduped truth: preamble + 2 user requests
    assert len(model["phases"]) == 3
    assert sum(p["messages"] for p in model["phases"]) == 4
    assert model["deduped_messages"] == 2
    assert any(
        "2 duplicate message nodes dropped (message_id collision)" in flag
        for flag in model["data_quality_flags"]
    )


def test_dedupe_falls_back_to_node_id():
    data = {
        "id": "sess-dedupe-nodeid",
        "message_nodes": [
            _msg_node("n1", None, "user", is_user_input=True),
            _msg_node("n1", None, "user", is_user_input=True),
        ],
        "tool_call_state": [],
    }
    model = _an.normalize_json_session(data, Path("x.json"))
    assert len(model["messages"]) == 1
    assert model["deduped_messages"] == 1
    assert any(
        "1 duplicate message nodes dropped (message_id collision)" in flag
        for flag in model["data_quality_flags"]
    )


# ---------------------------------------------------------------------------
# F2 — skill-aware detector gating
# ---------------------------------------------------------------------------


def test_refine_session_skips_d1_d6():
    tool_calls = [
        _tool("t1", "mcp:batho:refine_report", mcp_server="batho",
              mcp_tool="refine_report", arg_keys=("section",),
              raw_input={"section": "gaps"}),
        _tool("t2", "mcp:batho:refine_trial", mcp_server="batho",
              mcp_tool="refine_trial", arg_keys=("scope",),
              raw_input={"scope": "all"}),
        _tool("t3", "mcp:batho:refine_apply", mcp_server="batho",
              mcp_tool="refine_apply", arg_keys=("plugin",),
              raw_input={"plugin": "p"}),
    ]
    model = _model(
        tool_calls,
        skill_invocations=[{"seq": 0, "skill": "batho-refine",
                            "status": "succeeded", "phase": 0}],
    )
    findings = _an.run_detectors(model, _detector_kpis())

    detectors = [f["detector"] for f in findings]
    assert "D1" not in detectors
    assert "D6" not in detectors
    skips = [f for f in findings if f["detector"] == "D1/D6"]
    assert len(skips) == 1
    assert skips[0]["severity"] == "Info"
    assert skips[0]["title"] == ("D1/D6 skipped: refine-session protocol "
                                 "(refine_report-first, not graph_overview-first)")
    assert skips[0]["root_cause"] == "refine sessions follow the batho-refine protocol"
    assert skips[0]["evidence"] == []


def test_graph_session_keeps_d1():
    tool_calls = [
        _tool("t1", "mcp:batho:search_entities", mcp_server="batho",
              mcp_tool="search_entities", arg_keys=("query",),
              raw_input={"query": "auth"}),
    ]
    model = _model(tool_calls)
    findings = _an.run_detectors(model, _detector_kpis())

    d1 = [f for f in findings if f["detector"] == "D1"]
    assert len(d1) == 1
    assert d1[0]["severity"] == "Medium"
    assert "graph_overview" in d1[0]["title"]
    assert all(f["detector"] != "D1/D6" for f in findings)


def test_d5_repo_downgrade_for_refine_session():
    tool_calls = [
        _tool("t1", "mcp:batho:refine_report", mcp_server="batho",
              mcp_tool="refine_report", arg_keys=("repo", "section"),
              raw_input={"repo": "r", "section": "gaps"}),
        _tool("t2", "mcp:batho:refine_trial", mcp_server="batho",
              mcp_tool="refine_trial", arg_keys=("scope",),
              raw_input={"scope": "all"}),
    ]
    refine = _model(
        tool_calls,
        skill_invocations=[{"seq": 0, "skill": "batho-refine",
                            "status": "succeeded", "phase": 0}],
    )
    d5 = [f for f in _an.run_detectors(refine, _detector_kpis())
          if f["detector"] == "D5"
          and f["title"] == "Inconsistent repo parameter usage"]
    assert len(d5) == 1
    assert d5[0]["severity"] == "Info"
    assert d5[0]["root_cause"] == \
        "sticky default repo is the sanctioned path for refine sessions"

    # same calls without the batho-refine invocation keep today's severity
    plain = _model(tool_calls)
    d5_plain = [f for f in _an.run_detectors(plain, _detector_kpis())
                if f["detector"] == "D5"
                and f["title"] == "Inconsistent repo parameter usage"]
    assert len(d5_plain) == 1
    assert d5_plain[0]["severity"] == "Low"


# ---------------------------------------------------------------------------
# F3 — D2 severity: legitimate re-validation vs trust deficit
# ---------------------------------------------------------------------------


def test_d2_dry_run_downgrade():
    raw = {"dry_run": True, "plugin": "rules.custom"}
    tool_calls = [
        _tool("t1", "mcp:batho:refine_apply", mcp_server="batho",
              mcp_tool="refine_apply", arg_keys=("dry_run", "plugin"),
              raw_input=raw, args_hash="dryrunhash"),
        _tool("t2", "mcp:batho:refine_apply", mcp_server="batho",
              mcp_tool="refine_apply", arg_keys=("dry_run", "plugin"),
              raw_input=raw, args_hash="dryrunhash"),
    ]
    model = _model(tool_calls)
    d2 = [f for f in _an.run_detectors(model, _detector_kpis())
          if f["detector"] == "D2"]
    assert len(d2) == 1
    assert d2[0]["severity"] == "Low"
    assert d2[0]["root_cause"] == ("dry_run re-validation after plugin edits "
                                   "(authoring loop) — args identical because "
                                   "the tool takes no file content")
    assert "dry_run re-validation" in d2[0]["title"]


def test_d2_mutation_intervening_downgrade():
    tool_calls = [
        _tool("t1", "mcp:batho:search_entities", mcp_server="batho",
              mcp_tool="search_entities", arg_keys=("query",),
              raw_input={"query": "q"}, args_hash="samehash"),
        _tool("t2", "write", inference_tool="write",
              arg_keys=("file_path",), raw_input={"file_path": "x"}),
        _tool("t3", "mcp:batho:search_entities", mcp_server="batho",
              mcp_tool="search_entities", arg_keys=("query",),
              raw_input={"query": "q"}, args_hash="samehash"),
    ]
    model = _model(tool_calls)
    d2 = [f for f in _an.run_detectors(model, _detector_kpis())
          if f["detector"] == "D2"]
    assert len(d2) == 1
    assert d2[0]["severity"] == "Low"
    assert d2[0]["root_cause"] == "state re-check after a mutating call"
    assert "state re-check" in d2[0]["title"]


@pytest.mark.parametrize("count,expected", [(2, "Medium"), (3, "High")])
def test_d2_trust_deficit_unchanged(count, expected):
    tool_calls = [
        _tool(f"t{i}", "mcp:batho:graph_query", mcp_server="batho",
              mcp_tool="graph_query", arg_keys=("query",),
              raw_input={"query": "q"}, args_hash="samehash")
        for i in range(count)
    ]
    model = _model(tool_calls)
    d2 = [f for f in _an.run_detectors(model, _detector_kpis())
          if f["detector"] == "D2"]
    assert len(d2) == 1
    assert d2[0]["severity"] == expected
    assert d2[0]["severity"] != "Low"
    assert d2[0]["root_cause"] == \
        "result not retained or trust deficit — same query re-issued"
    assert "re-check" not in d2[0]["title"]
    assert "re-validation" not in d2[0]["title"]


# ---------------------------------------------------------------------------
# F4 — health score ignores Info severity
# ---------------------------------------------------------------------------


def test_health_ignores_info():
    kpis = {
        "k3_error_rates": {},
        "k4_truncation": {},
        "k5_cache_efficiency": {},
        "k6_tool_use_efficiency": {},
    }
    base = [_finding("D2", "Medium"), _finding("D3", "Low")]
    with_info = base + [_finding("D1/D6", "Info")]
    assert _an.health_score(kpis, base)["score"] == \
        _an.health_score(kpis, with_info)["score"]
    # sanity: the harness is not constant — a High finding moves the score
    assert _an.health_score(kpis, base)["score"] != \
        _an.health_score(kpis, base + [_finding("D1", "High")])["score"]


# ---------------------------------------------------------------------------
# Report rendering tolerates Info findings
# ---------------------------------------------------------------------------


def test_render_report_handles_info(tmp_path):
    data = {
        "id": "sess-render",
        "message_nodes": [
            _msg_node("n1", "m1", "user", is_user_input=True),
            _msg_node("n2", "m2", "assistant", num_tokens=10),
        ],
        "tool_call_state": [],
    }
    path = tmp_path / "sess-render.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    analysis = _an.analyze_file(path, tmp_path, save=False)
    assert analysis["deduped_messages"] == 0

    info = {
        "detector": "D1/D6", "severity": "Info",
        "title": "D1/D6 skipped: refine-session protocol "
                 "(refine_report-first, not graph_overview-first)",
        "evidence": [], "rule_violated": "n/a",
        "root_cause": "refine sessions follow the batho-refine protocol",
        "remedy": "n/a", "waste_estimate": "none",
    }
    analysis["findings"] = analysis["findings"] + [info]
    report = _an.render_report(analysis, None)
    assert "D1/D6 skipped: refine-session protocol" in report
    assert "1 Info" in report

    # an Info-only findings list must not crash the top-finding pick either
    analysis["findings"] = [info]
    report_info_only = _an.render_report(analysis, None)
    assert "D1/D6 skipped: refine-session protocol" in report_info_only


# ---------------------------------------------------------------------------
# KPI index trend field
# ---------------------------------------------------------------------------


def test_kpi_index_records_deduped_messages(tmp_path):
    analysis = {
        "header": {"session_id": "sess-dedupe"},
        "source": "sess-dedupe.json",
        "source_sha256": "0" * 64,
        "health": {"score": 50},
        "findings": [],
        "deduped_messages": 2,
        "kpis": {
            "k1_task_speed": {"turns_per_user_request": 2.0,
                              "tool_calls_per_user_request": 1.0},
            "k3_error_rates": {"tool_calls": 0, "tool_failure_rate": None},
            "k4_truncation": {"truncation_rate": None},
            "k5_cache_efficiency": {"input_tokens": 0, "output_tokens": 0,
                                    "cache_hit_ratio": None},
            "k6_tool_use_efficiency": {"mcp_batho_calls": 0,
                                       "duplicate_batho_calls": 0},
            "k8_terminal_use": {"exec_calls": 0, "nonzero_exits": 0},
            "k9_subagents": {"subagent_tool_calls": 0},
        },
    }
    index_path = tmp_path / "kpi_index.jsonl"
    _an.append_kpi_index(index_path, analysis)
    entry = json.loads(index_path.read_text(encoding="utf-8").splitlines()[0])
    assert entry["deduped_messages"] == 2


# ---------------------------------------------------------------------------
# Task 29 F1 — exporter prompts fallback (prompt_history empty)
# ---------------------------------------------------------------------------


def test_exporter_derives_prompts_from_message_nodes():
    nodes = [
        _msg_node("n1", "m1", "user", is_user_input=True,
                  created_at=1_700_000_000_000,
                  content=[{"type": "text", "text": "part one"},
                           {"type": "text", "text": "part two"}]),
        _msg_node("n2", "m2", "assistant", num_tokens=10,
                  created_at=1_700_000_001_000),
        _msg_node("n3", "m1", "user", is_user_input=True,
                  created_at=1_700_000_002_000),  # duplicate message_id
        _msg_node("n4", "m3", "user", created_at=1_700_000_003_000,
                  content="not marked as user input"),
    ]
    prompts = _ex.derive_prompts_from_nodes(nodes)
    # deduped by message_id (first kept), non-input user rows excluded,
    # list content joined from its text parts
    assert len(prompts) == 1
    p = prompts[0]
    assert p == {"timestamp": 1_700_000_000_000, "content": "part one\npart two",
                 "is_shell": False, "derived": True}


def test_exporter_derives_prompts_fallback_node_id():
    nodes = [
        _msg_node("n1", None, "user", is_user_input=True, content="a"),
        _msg_node("n1", None, "user", is_user_input=True, content="a"),  # same node_id
        _msg_node("n2", None, "user", is_user_input=True, content="b"),
    ]
    prompts = _ex.derive_prompts_from_nodes(nodes)
    assert [p["content"] for p in prompts] == ["a", "b"]


def _memory_db(*, prompt_rows=(), node_rows=(), tool_rows=()):
    """Minimal sessions.db stand-in for fetch_session. The schema-driven
    table discovery needs every session-linked table to exist, and
    to_markdown indexes rendered_commits."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT,"
        " created_at INTEGER, last_activity_at INTEGER, working_directory TEXT,"
        " backend_type TEXT, model TEXT, agent_mode TEXT, metadata TEXT,"
        " cogs_json TEXT)")
    conn.execute("CREATE TABLE app_state (key TEXT, value TEXT)")
    conn.execute(
        "CREATE TABLE prompt_history (session_id TEXT, timestamp INTEGER,"
        " content TEXT, is_shell INTEGER)")
    conn.execute(
        "CREATE TABLE message_nodes (session_id TEXT, node_id TEXT,"
        " created_at INTEGER, chat_message TEXT, metadata TEXT)")
    conn.execute(
        "CREATE TABLE tool_call_state (session_id TEXT, tool_call_id TEXT,"
        " tool_call_json TEXT, tool_call_update_json TEXT)")
    conn.execute(
        "CREATE TABLE rendered_commits (session_id TEXT, sequence_number"
        " INTEGER, created_at INTEGER, rendered_html TEXT)")
    conn.execute("INSERT INTO sessions (id, title) VALUES ('sess-x', 'Sess X')")
    for ts, content in prompt_rows:
        conn.execute("INSERT INTO prompt_history VALUES ('sess-x', ?, ?, 0)",
                     (ts, content))
    for node in node_rows:
        conn.execute(
            "INSERT INTO message_nodes VALUES ('sess-x', ?, ?, ?, ?)",
            (node["node_id"], node["created_at"],
             json.dumps(node["chat_message"]),
             json.dumps(node.get("metadata") or {})))
    for row in tool_rows:
        conn.execute(
            "INSERT INTO tool_call_state VALUES ('sess-x', ?, ?, ?)",
            (row["tool_call_id"], json.dumps(row["tool_call_json"]),
             json.dumps(row["tool_call_update_json"])))
    return conn


def test_fetch_session_derives_prompts_when_table_empty():
    nodes = [
        _msg_node("n1", "m1", "user", is_user_input=True,
                  created_at=1_700_000_000_000, content="first request"),
        _msg_node("n2", "m2", "assistant", num_tokens=10,
                  created_at=1_700_000_001_000),
        _msg_node("n3", "m1", "user", is_user_input=True,
                  created_at=1_700_000_002_000),  # duplicate message_id
    ]
    conn = _memory_db(node_rows=nodes)
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    assert data["prompts_derived"] is True
    assert len(data["prompt_history"]) == 1
    assert data["prompt_history"][0]["content"] == "first request"
    assert data["prompt_history"][0]["derived"] is True
    # markdown renderer notes the derivation
    md = _ex.to_markdown(data)
    assert "(derived from message nodes)" in md


def test_fetch_session_real_prompt_history_no_derivation():
    conn = _memory_db(
        prompt_rows=[(1_700_000_000_000, "real user prompt")],
        node_rows=[_msg_node("n1", "m1", "user", is_user_input=True,
                             content="would-be derived row")],
    )
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    assert data["prompts_derived"] is False
    assert [p["content"] for p in data["prompt_history"]] == ["real user prompt"]
    assert all("derived" not in p for p in data["prompt_history"])
    assert "(derived from message nodes)" not in _ex.to_markdown(data)


# ---------------------------------------------------------------------------
# Task 29 F3.2 — exporter content_persisted stamp
# ---------------------------------------------------------------------------


def test_update_content_persisted_shapes():
    f = _ex.update_content_persisted
    assert f({"content": [{"content": {"type": "text", "text": "hi"}}]}) is True
    assert f({"content": [{"content": {"resource": {"text": "hi"}}}]}) is True
    assert f({"content": [{"content": {"text": ""}}]}) is False
    assert f({"content": [{"type": "diff", "oldText": "a", "newText": "b"}]}) is False
    assert f({"content": []}) is False
    assert f({"status": "succeeded"}) is False
    assert f(None) is False
    assert f("unparsed json string") is False


def test_fetch_session_stamps_content_persisted():
    tool_rows = [
        {"tool_call_id": "t1",
         "tool_call_json": {"toolCallId": "t1",
                            "_meta": {"cognition.ai/inferenceToolName": "exec"}},
         "tool_call_update_json": {"status": "succeeded",
                                   "content": [{"content": {"text": "out"}}]}},
        {"tool_call_id": "t2",
         "tool_call_json": {"toolCallId": "t2",
                            "_meta": {"cognition.ai/inferenceToolName": "edit"}},
         "tool_call_update_json": {"status": "succeeded",
                                   "content": [{"type": "diff", "oldText": "a"}]}},
        {"tool_call_id": "t3",
         "tool_call_json": {"toolCallId": "t3"},
         "tool_call_update_json": {"status": "succeeded"}},
    ]
    conn = _memory_db(tool_rows=tool_rows)
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    assert [r["content_persisted"] for r in data["tool_call_state"]] == \
        [True, False, False]


# ---------------------------------------------------------------------------
# Task 29 F2/F3.3 — analyzer flags: derived prompts + per-kind breakdown
# ---------------------------------------------------------------------------


def _export_tool_row(cid, *, inference=None, mcp=None, text=None):
    """One tool_call_state row as the exporter emits it after task 29:
    JSON columns parsed, content_persisted stamped (F3.2)."""
    cj = {"toolCallId": cid}
    meta = {}
    if inference:
        meta["cognition.ai/inferenceToolName"] = inference
    if mcp:
        meta["cognition.ai/toolName"] = f"mcp__{mcp[0]}__{mcp[1]}"
    if meta:
        cj["_meta"] = meta
    uj = {"status": "succeeded", "toolCallId": cid}
    if text is not None:
        uj["content"] = [{"type": "tool_result",
                          "content": {"type": "text", "text": text}}]
    return {"tool_call_id": cid, "tool_call_json": cj,
            "tool_call_update_json": uj,
            "content_persisted": text is not None}


def test_analyzer_prompts_derived_flag():
    data = {
        "id": "sess-derived",
        "prompts_derived": True,
        "prompt_history": [{"timestamp": 1_700_000_000_000,
                            "content": "fix the login bug",
                            "is_shell": False, "derived": True}],
        "message_nodes": [
            _msg_node("n1", "m1", "user", is_user_input=True),
            _msg_node("n2", "m2", "assistant", num_tokens=10),
        ],
        "tool_call_state": [],
    }
    model = _an.normalize_json_session(data, Path("sess-derived.json"))
    flags = model["data_quality_flags"]
    assert any(
        "prompts derived from message nodes (prompt_history table empty)" in f
        for f in flags
    )
    assert not any(f == "prompt_history empty in export" for f in flags)


def test_analyzer_real_prompt_history_no_flag():
    data = {
        "id": "sess-real",
        "prompt_history": [{"timestamp": 1_700_000_000_000,
                            "content": "do the thing", "is_shell": False}],
        "message_nodes": [
            _msg_node("n1", "m1", "user", is_user_input=True),
            _msg_node("n2", "m2", "assistant", num_tokens=10),
        ],
        "tool_call_state": [],
    }
    model = _an.normalize_json_session(data, Path("sess-real.json"))
    assert not any("prompt" in f for f in model["data_quality_flags"])


def test_analyzer_content_persisted_per_kind_breakdown():
    rows = [
        _export_tool_row("e1", inference="exec", text="out1"),
        _export_tool_row("e2", inference="exec", text="out2"),
        _export_tool_row("e3", inference="exec"),               # no content
        _export_tool_row("b1", mcp=("batho", "graph_query")),   # no content
        _export_tool_row("b2", mcp=("batho", "search_entities"), text="ents"),
        _export_tool_row("r1", inference="read"),               # no content
        _export_tool_row("w1", mcp=("other", "tool_x"), text="x"),
    ]
    data = {"id": "sess-content", "message_nodes": [],
            "tool_call_state": rows}
    model = _an.normalize_json_session(data, Path("sess-content.json"))
    flag = next(f for f in model["data_quality_flags"]
                if f.startswith("tool result content persisted:"))
    assert flag == (
        "tool result content persisted: "
        "2/3 exec, 1/2 mcp:batho:*, 1/1 mcp:other:*, 0/1 read "
        "(result-size KPIs computed on persisted rows)"
    )
    # determinism: same input → byte-identical flag
    again = _an.normalize_json_session(data, Path("sess-content.json"))
    assert next(f for f in again["data_quality_flags"]
                if f.startswith("tool result content persisted:")) == flag


def test_analyzer_content_persisted_fallback_without_exporter_flag():
    # older exports carry no content_persisted field — the analyzer falls
    # back to the result_chars proxy
    with_text = _export_tool_row("x1", inference="exec", text="out")
    without = _export_tool_row("x2", inference="exec")
    for row in (with_text, without):
        row.pop("content_persisted")
    data = {"id": "sess-fallback", "message_nodes": [],
            "tool_call_state": [with_text, without]}
    model = _an.normalize_json_session(data, Path("x.json"))
    by_id = {t["tool_call_id"]: t for t in model["tool_calls"]}
    assert by_id["x1"]["content_persisted"] is True
    assert by_id["x2"]["content_persisted"] is False


def test_analyzer_no_content_flag_when_all_persisted():
    rows = [
        _export_tool_row("p1", inference="exec", text="a"),
        _export_tool_row("p2", mcp=("batho", "graph_query"), text="b"),
    ]
    data = {"id": "sess-all", "message_nodes": [], "tool_call_state": rows}
    model = _an.normalize_json_session(data, Path("x.json"))
    assert not any(
        f.startswith("tool result content persisted:")
        for f in model["data_quality_flags"]
    )


def test_full_pipeline_derived_prompts_and_content_breakdown(tmp_path):
    nodes = [
        _msg_node("n1", "m1", "user", is_user_input=True,
                  created_at=1_700_000_000_000, content="run the build"),
        _msg_node("n2", "m2", "assistant", num_tokens=10,
                  created_at=1_700_000_001_000),
        _msg_node("n3", "m1", "user", is_user_input=True,
                  created_at=1_700_000_002_000),
    ]
    tool_rows = [
        {"tool_call_id": "t1",
         "tool_call_json": {"toolCallId": "t1",
                            "_meta": {"cognition.ai/inferenceToolName": "exec"}},
         "tool_call_update_json": {"status": "succeeded"}},
        {"tool_call_id": "t2",
         "tool_call_json": {"toolCallId": "t2",
                            "_meta": {"cognition.ai/toolName": "mcp__batho__graph_query"}},
         "tool_call_update_json": {"status": "succeeded",
                                   "content": [{"content": {"text": "g"}}]}},
    ]
    conn = _memory_db(node_rows=nodes, tool_rows=tool_rows)
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    path = tmp_path / "sess-x.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    analysis = _an.analyze_file(path, tmp_path, save=False)
    flags = analysis["data_quality_flags"]
    assert any(
        "prompts derived from message nodes (prompt_history table empty)" in f
        for f in flags
    )
    assert any(
        f == "tool result content persisted: 0/1 exec, 1/1 mcp:batho:* "
             "(result-size KPIs computed on persisted rows)"
        for f in flags
    )
    assert analysis["kpis"]["k1_task_speed"]["user_requests"] == 1
