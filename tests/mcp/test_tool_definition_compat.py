"""Spec 01 compatibility baseline harness (PR-10 part A, task-37).

This module records and guards the *pre-refinement* contract of the 27
existing MCP tools before any Spec 01 task touches them (PR-1…PR-9):

* ``golden/tool_definitions_baseline_27.json`` — exact descriptor snapshot
  (name, title, description, input schema, output schema, annotations) of
  the 27 tools registered by ``batho.mcp.server.create_app`` with all tools
  enabled.
* ``golden/legacy_outputs/<tool>.json`` — default-argument structured
  outputs of 13 existing tools on a deterministic fixture repository.
* ``golden/allowlist_spec01.json`` — explicit, human-reviewed allowlist of
  permitted descriptor/output diffs. Starts empty (``done=false``) so the
  baseline is exact before refinement tasks begin; later Spec 01 tasks add
  entries for their documented additive changes (new optional parameters,
  additive output fields, schema/title/pagination additions, status keys,
  docstring updates) and task-47 finalizes ``done=true``.

**Volatile-field normalization (explicit list — never normalize semantic
content):**

* ``<ROOT>`` — absolute fixture repo path (raw and resolved forms)
* ``<RUN_ID>`` — build/patch run identifiers (``build_<epoch>_<hex>``,
  ``patch_<epoch>_<hex>``)
* ``<TIMESTAMP>`` — ISO-8601 timestamps with timezone
* ``<DURATION>`` — ``run_info.duration_ms`` only (build duration varies)
* ``<TOKENS_USED>`` — ``meta.tokens_used`` token-budget accounting (varies
  with content length after path normalization)
* graph node/edge lists are sorted by stable keys for comparison because the
  graph builder's edge emission order is not guaranteed stable across
  processes (set iteration); this is ordering only, not semantic content
* ``read_artifact_table.rows`` is sorted by canonical JSON because Arrow table
  row order is not guaranteed stable across builds; this is ordering only,
  not semantic content
* ``read_artifact_table.rows[].file_id`` is mapped to the repo-relative file
  path via the fixture's file_tracking table because numeric file-id
  assignment order is not stable across builds

The fixture repo is built at ``<tmp>/fixture/sample_repo`` so community
labels (which derive from the parent directory name) are deterministic
across machines/runs. Only ``structuredContent`` is compared, never
markdown text.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from batho.mcp.registry import RepoRegistry
from batho.mcp.server import create_app
from batho.orchestrator.build import BuildOptions, run_build

GOLDEN_DIR = Path(__file__).parent / "golden"
BASELINE_PATH = GOLDEN_DIR / "tool_definitions_baseline_27.json"
ALLOWLIST_PATH = GOLDEN_DIR / "allowlist_spec01.json"
LEGACY_OUTPUT_DIR = GOLDEN_DIR / "legacy_outputs"

GOLDEN_TOOL_NAMES: tuple[str, ...] = (
    "graph_overview",
    "graph_query",
    "get_entity",
    "trace_path",
    "get_file_graph",
    "file_connectivity",
    "search_entities",
    "get_delta",
    "get_communities",
    "profile_entities",
    "refine_report",
    "read_artifact_table",
    "batho_status",
)

_RUN_ID_RE = re.compile(r"\b(?:build|patch)_\d+_[0-9a-f]+\b")
_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b"
)

_ALLOWED_ENTRY_KEYS = frozenset(
    {
        "added_input_params",
        "description_changed",
        "title_changed",
        "annotations_changed",
        "output_schema_changed",
    }
)


# ---------------------------------------------------------------------------
# Deterministic fixture
# ---------------------------------------------------------------------------


def write_sample_repo(root: Path) -> None:
    """Write the deterministic sample repository used for golden outputs."""
    (root / "main.py").write_text(
        "from utils import helper\n"
        "from models import User\n"
        "\n"
        "def main():\n"
        "    user = User('Alice')\n"
        "    helper(user)\n"
        "    return user\n"
        "\n"
        "class App:\n"
        "    def __init__(self):\n"
        "        self.name = 'MyApp'\n"
        "\n"
        "    def run(self):\n"
        "        return main()\n",
        encoding="utf-8",
    )
    (root / "utils.py").write_text(
        "def helper(obj):\n"
        "    print(obj)\n"
        "    return obj\n"
        "\n"
        "def format_output(data):\n"
        "    return str(data)\n",
        encoding="utf-8",
    )
    (root / "models.py").write_text(
        "class User:\n"
        "    def __init__(self, name):\n"
        "        self.name = name\n"
        "\n"
        "    def get_name(self):\n"
        "        return self.name\n"
        "\n"
        "class Admin(User):\n"
        "    def __init__(self, name, level):\n"
        "        super().__init__(name)\n"
        "        self.level = level\n",
        encoding="utf-8",
    )


def build_compat_fixture(tmp_path: Path) -> Path:
    """Create + build ``<tmp>/fixture/sample_repo`` (fixed parent name)."""
    fixture_parent = tmp_path / "fixture"
    fixture_parent.mkdir(exist_ok=True)
    root = fixture_parent / "sample_repo"
    root.mkdir(exist_ok=True)
    write_sample_repo(root)
    # Single worker keeps extraction/file-id/relationship emission deterministic
    # across parallel test runs (multi-worker scheduling is nondeterministic).
    result = run_build(BuildOptions(root=root, force_full=True, max_workers=1))
    assert result.success, f"Fixture build failed: {result.warnings}"
    return root


def make_compat_app(tmp_path: Path, repo: Path) -> Any:
    """Create a fully-enabled MCP app registered with one repo named 'sample'."""
    cfg = tmp_path / "mcp-repos.json"
    RepoRegistry(config_path=cfg).add("sample", str(repo))
    return create_app(registry_path=cfg, disabled_tools=set())


@pytest.fixture
def compat_repo(tmp_path: Path) -> Path:
    return build_compat_fixture(tmp_path)


@pytest.fixture
def compat_app(tmp_path: Path, compat_repo: Path) -> Any:
    return make_compat_app(tmp_path, compat_repo)


def pick_entity_id(repo: Path) -> str:
    """Pick a deterministic entity id from the fixture artifact."""
    from batho.mcp._support import reader_for_root as _get_reader

    reader = _get_reader(str(repo))
    table = reader._get_table("agent_views")
    rows = table.to_pylist()
    matches = sorted(
        r["entity_id"]
        for r in rows
        if r.get("name") == "User" and r.get("entity_type") == "CLASS"
    )
    if matches:
        return matches[0]
    return sorted(r["entity_id"] for r in rows)[0]


def golden_args(tool: str, repo: Path) -> dict[str, Any]:
    if tool == "get_entity":
        return {"repo": "sample", "entity_id": pick_entity_id(repo)}
    if tool == "trace_path":
        eid = pick_entity_id(repo)
        return {"repo": "sample", "source_entity_id": eid, "target_entity_id": eid}
    if tool in ("get_file_graph", "file_connectivity"):
        return {"repo": "sample", "file_path": "main.py"}
    if tool == "search_entities":
        return {"repo": "sample", "query": "main"}
    return {"repo": "sample"}


# ---------------------------------------------------------------------------
# Normalization (explicit volatile list — see module docstring)
# ---------------------------------------------------------------------------


def normalize_output(value: Any, repo: Path) -> Any:
    """Replace only the documented volatile values; never semantic content."""
    raw_roots = {
        str(repo),
        os.path.abspath(str(repo)),
        os.path.realpath(str(repo)),
        str(repo.resolve()),
    }
    roots = sorted((r for r in raw_roots if r), key=len, reverse=True)

    file_id_map: dict[int, str] = {}
    try:
        from batho.mcp._support import reader_for_root as _get_reader
        reader = _get_reader(str(repo))
        repo_resolved = str(repo.resolve())
        for fpath, tr in reader.get_all_file_tracking().items():
            fid = int(tr.get("file_id", -1))
            rel = fpath
            if rel.startswith(repo_resolved):
                rel = rel[len(repo_resolved) + 1:]
            file_id_map[fid] = rel
    except Exception:
        file_id_map = {}

    def canonical_json_key(item: Any) -> str:
        return json.dumps(item, sort_keys=True, ensure_ascii=False)

    def walk(node: Any, parent_key: str | None = None) -> Any:
        if isinstance(node, str):
            text = node
            for root in roots:
                text = text.replace(root, "<ROOT>")
            text = _RUN_ID_RE.sub("<RUN_ID>", text)
            text = _TIMESTAMP_RE.sub("<TIMESTAMP>", text)
            return text
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, val in node.items():
                if key == "duration_ms" and parent_key == "run_info":
                    out[key] = "<DURATION>"
                elif key == "tokens_used":
                    out[key] = "<TOKENS_USED>"
                elif key == "file_id" and isinstance(val, int) and val in file_id_map:
                    out[key] = file_id_map[val]
                else:
                    out[key] = walk(val, key)
            # Graph edge/node emission order is not stable across processes.
            if isinstance(out.get("graph"), dict):
                graph = out["graph"]
                if isinstance(graph.get("edges"), list):
                    graph["edges"] = sorted(graph["edges"], key=canonical_json_key)
                if isinstance(graph.get("nodes"), list):
                    graph["nodes"] = sorted(
                        graph["nodes"],
                        key=lambda n: str(n.get("id", "")) if isinstance(n, dict) else canonical_json_key(n),
                    )
            if isinstance(out.get("rows"), list):
                out["rows"] = sorted(out["rows"], key=canonical_json_key)
            return out
        return node

    return walk(value)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------------------
# Descriptor snapshot + allowlist diffing
# ---------------------------------------------------------------------------


def snapshot_descriptors(app: Any) -> dict[str, Any]:
    tools = asyncio.run(app.list_tools())
    entries = []
    for tool in tools:
        annotations = tool.annotations.model_dump() if tool.annotations is not None else None
        entries.append(
            {
                "name": tool.name,
                "title": tool.title,
                "description": tool.description,
                "inputSchema": tool.parameters,
                "outputSchema": tool.output_schema,
                "annotations": annotations,
            }
        )
    entries.sort(key=lambda item: item["name"])
    return {"schema": "batho.mcp-tools-baseline.v1", "tools": entries}


def _tool_map(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {tool["name"]: tool for tool in snapshot.get("tools", [])}


def _validate_allowlist_entry(name: str, entry: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(entry, dict):
        return [f"{name}: allowlist entry must be an object"]
    unknown = set(entry) - _ALLOWED_ENTRY_KEYS
    if unknown:
        errors.append(f"{name}: unknown allowlist keys {sorted(unknown)}")
    if "added_input_params" in entry and not isinstance(entry["added_input_params"], list):
        errors.append(f"{name}: added_input_params must be a list")
    for flag in ("description_changed", "title_changed", "annotations_changed", "output_schema_changed"):
        if flag in entry and not isinstance(entry[flag], bool):
            errors.append(f"{name}: {flag} must be a bool")
    return errors


def diff_descriptors(
    baseline: dict[str, Any],
    current: dict[str, Any],
    allowlist: dict[str, Any],
) -> list[str]:
    """Return human-readable unexpected descriptor changes (empty == OK)."""
    errors: list[str] = []
    base = _tool_map(baseline)
    cur = _tool_map(current)
    new_tools = set(allowlist.get("new_tools", []) or [])
    changes = allowlist.get("descriptor_changes", {}) or {}

    for name in sorted(base):
        if name not in cur:
            errors.append(f"removed/renamed tool: {name}")
    for name in sorted(cur):
        if name not in base and name not in new_tools:
            errors.append(f"unexpected new tool: {name}")
    for name in sorted(new_tools):
        if name in base:
            errors.append(f"new_tools lists existing baseline tool: {name}")
        if name not in cur:
            errors.append(f"new_tools tool not registered: {name}")

    for name, expected in sorted(base.items()):
        actual = cur.get(name)
        if actual is None:
            continue
        entry = changes.get(name)
        if entry is None:
            if expected != actual:
                changed = sorted(k for k in expected if expected.get(k) != actual.get(k))
                errors.append(f"unexpected descriptor change for {name}: {changed}")
            continue

        errors.extend(_validate_allowlist_entry(name, entry))
        if expected == actual:
            continue

        bi = expected.get("inputSchema") or {}
        ci = actual.get("inputSchema") or {}
        b_props = bi.get("properties") or {}
        c_props = ci.get("properties") or {}
        b_req = set(bi.get("required") or [])
        c_req = set(ci.get("required") or [])
        if b_req != c_req:
            errors.append(f"{name}: required input params changed")
        for prop, schema in b_props.items():
            if prop not in c_props:
                errors.append(f"{name}: input param removed: {prop}")
            elif c_props[prop] != schema:
                if entry.get("description_changed") and isinstance(schema, dict) and isinstance(c_props[prop], dict):
                    b_wo = {k: v for k, v in schema.items() if k != "description"}
                    c_wo = {k: v for k, v in c_props[prop].items() if k != "description"}
                    if b_wo == c_wo:
                        continue
                errors.append(f"{name}: existing input param changed: {prop}")
        added = sorted(set(c_props) - set(b_props))
        expected_added = sorted(entry.get("added_input_params", []))
        if added != expected_added:
            errors.append(f"{name}: added input params {added} != allowlist {expected_added}")
        for prop in added:
            if prop in c_req:
                errors.append(f"{name}: added input param must be optional: {prop}")
        b_rest = {k: v for k, v in bi.items() if k not in ("properties", "required")}
        c_rest = {k: v for k, v in ci.items() if k not in ("properties", "required")}
        if b_rest != c_rest:
            errors.append(f"{name}: input schema metadata changed beyond parameters")

        if "description" in expected and expected.get("description") != actual.get("description"):
            if not entry.get("description_changed"):
                errors.append(f"{name}: description changed without allowlist")
        if "title" in expected and expected.get("title") != actual.get("title"):
            if not entry.get("title_changed"):
                errors.append(f"{name}: title changed without allowlist")
        if expected.get("annotations") != actual.get("annotations"):
            if not entry.get("annotations_changed"):
                errors.append(f"{name}: annotations changed without allowlist")
        if expected.get("outputSchema") != actual.get("outputSchema"):
            if not entry.get("output_schema_changed"):
                errors.append(f"{name}: output schema changed without allowlist")
    return errors


# ---------------------------------------------------------------------------
# Default-argument golden diffing (additive-only allowlist)
# ---------------------------------------------------------------------------


def _is_allowed_path(path: str, allowed_paths: list[str]) -> bool:
    for allowed in allowed_paths:
        if path == allowed or path.startswith(allowed + ".") or path.startswith(allowed + "["):
            return True
    return False


def diff_unexpected(
    expected: Any,
    actual: Any,
    allowed_paths: list[str] | None = None,
    prefix: str = "",
) -> list[str]:
    """Report additions/changes/removals not covered by additive allowlist."""
    allowed = allowed_paths or []
    errors: list[str] = []
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in expected:
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in actual:
                errors.append(f"missing key: {path}")
            else:
                errors.extend(diff_unexpected(expected[key], actual[key], allowed, path))
        for key in actual:
            if key not in expected:
                path = f"{prefix}.{key}" if prefix else str(key)
                if not _is_allowed_path(path, allowed):
                    errors.append(f"unexpected added key: {path}")
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            errors.append(f"{prefix or '<root>'}: list length {len(expected)} != {len(actual)}")
        else:
            for index, (exp, act) in enumerate(zip(expected, actual)):
                errors.extend(diff_unexpected(exp, act, allowed, f"{prefix}[{index}]"))
    else:
        if expected != actual and not _is_allowed_path(prefix, allowed):
            errors.append(f"{prefix or '<root>'}: {expected!r} != {actual!r}")
    return errors


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Tests — baseline snapshot
# ---------------------------------------------------------------------------


def test_baseline_descriptor_snapshot_matches_current():
    """The 27-tool descriptor snapshot matches the live server (allowlisted diffs only)."""
    assert BASELINE_PATH.is_file(), f"Missing baseline snapshot: {BASELINE_PATH}"
    assert ALLOWLIST_PATH.is_file(), f"Missing allowlist: {ALLOWLIST_PATH}"

    baseline = load_json(BASELINE_PATH)
    allowlist = load_json(ALLOWLIST_PATH)

    assert baseline["schema"] == "batho.mcp-tools-baseline.v1"
    assert allowlist["schema"] == "batho.mcp-spec01-allowlist.v1"
    assert len(baseline["tools"]) == 27

    app = create_app(disabled_tools=set())
    current = snapshot_descriptors(app)
    errors = diff_descriptors(baseline, current, allowlist)
    assert errors == [], "Unexpected tool descriptor changes:\n" + "\n".join(errors)


def test_baseline_snapshot_is_deterministic():
    app = create_app(disabled_tools=set())
    first = snapshot_descriptors(app)
    second = snapshot_descriptors(app)
    assert canonical_json(first) == canonical_json(second)


def test_allowlist_is_finalized_and_exact():
    """Finalized allowlist carries no stale entries or over-broad flags."""
    allowlist = load_json(ALLOWLIST_PATH)
    assert allowlist.get("done") is True

    baseline = load_json(BASELINE_PATH)
    current = snapshot_descriptors(create_app(disabled_tools=set()))
    base = _tool_map(baseline)
    cur = _tool_map(current)
    changes = allowlist.get("descriptor_changes", {}) or {}

    stale = sorted(set(changes) - set(base))
    assert stale == [], f"allowlist lists non-baseline tools: {stale}"

    for name, entry in sorted(changes.items()):
        assert name in cur, f"allowlisted tool missing from live app: {name}"
        before = base[name]
        after = cur[name]
        assert before != after, f"stale allowlist entry (descriptor unchanged): {name}"
        assert _validate_allowlist_entry(name, entry) == []

        b_props = (before.get("inputSchema") or {}).get("properties") or {}
        c_props = (after.get("inputSchema") or {}).get("properties") or {}
        assert sorted(entry.get("added_input_params", [])) == sorted(set(c_props) - set(b_props)), name
        assert entry.get("title_changed", False) is (before.get("title") != after.get("title")), name
        assert entry.get("annotations_changed", False) is (
            before.get("annotations") != after.get("annotations")
        ), name
        assert entry.get("output_schema_changed", False) is (
            before.get("outputSchema") != after.get("outputSchema")
        ), name
        description_changed = before.get("description") != after.get("description") or any(
            prop in c_props and b_props[prop] != c_props[prop] for prop in b_props
        )
        assert entry.get("description_changed", False) is description_changed, name

    unlisted = sorted(
        name for name in base if base[name] != cur.get(name) and name not in changes
    )
    assert unlisted == [], f"changed tools missing from allowlist: {unlisted}"


# ---------------------------------------------------------------------------
# Tests — default-arg output goldens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_arg_goldens(compat_app: Any, compat_repo: Path):
    """Default-argument structured outputs match goldens (additive allowlist only)."""
    allowlist = load_json(ALLOWLIST_PATH)
    additive = allowlist.get("additive_output_keys", {}) or {}
    assert LEGACY_OUTPUT_DIR.is_dir(), f"Missing legacy goldens dir: {LEGACY_OUTPUT_DIR}"

    failures: list[str] = []
    for tool in GOLDEN_TOOL_NAMES:
        path = LEGACY_OUTPUT_DIR / f"{tool}.json"
        assert path.is_file(), f"Missing golden for {tool}: {path}"
        golden = load_json(path)
        assert golden["tool"] == tool
        args = golden_args(tool, compat_repo)
        result = await compat_app.call_tool(tool, args)
        assert not getattr(result, "is_error", False), f"{tool} returned is_error"
        actual = normalize_output(result.structured_content, compat_repo)
        expected = golden["structured_content"]
        diff = diff_unexpected(expected, actual, additive.get(tool, []))
        if diff:
            failures.append(f"[{tool}] " + "; ".join(diff[:10]))
    assert failures == [], "Golden output diffs:\n" + "\n".join(failures)


@pytest.mark.asyncio
async def test_get_entity_include_source_true_returns_source(
    compat_app: Any, compat_repo: Path
):
    """PR-2 intentional fix: default-arg goldens stay unchanged, but
    ``include_source=true`` returns the entity's stored source."""
    entity_id = pick_entity_id(compat_repo)
    result = await compat_app.call_tool(
        "get_entity",
        {"repo": "sample", "entity_id": entity_id, "include_source": True},
    )
    assert not getattr(result, "is_error", False)
    node = next(
        n for n in result.structured_content["graph"]["nodes"] if n.get("id") == entity_id
    )
    source = node.get("source")
    assert source is not None
    assert isinstance(source["raw_content"], str) and source["raw_content"]
    assert "class User:" in source["raw_content"]
    assert source["truncated"] is False
    assert source["original_chars"] == len(source["raw_content"])


# ---------------------------------------------------------------------------
# Tests — allowlist mechanism (synthetic descriptors; no production mutations)
# ---------------------------------------------------------------------------


def _synthetic_snapshot(tools: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema": "batho.mcp-tools-baseline.v1", "tools": tools}


def _synthetic_tool(name: str = "graph_query", **overrides: Any) -> dict[str, Any]:
    tool = {
        "name": name,
        "title": None,
        "description": "query",
        "inputSchema": {
            "type": "object",
            "properties": {"repo": {"type": "string"}},
            "required": [],
        },
        "outputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
    }
    tool.update(overrides)
    return tool


def _empty_allowlist() -> dict[str, Any]:
    return {
        "schema": "batho.mcp-spec01-allowlist.v1",
        "descriptor_changes": {},
        "additive_output_keys": {},
        "new_tools": [],
        "done": False,
    }


def test_allowlist_accepts_exact_and_rejects_unexpected_changes():
    base = _synthetic_snapshot([_synthetic_tool()])
    allow = _empty_allowlist()
    assert diff_descriptors(base, base, allow) == []

    renamed = _synthetic_snapshot([_synthetic_tool(name="graph_query_v2")])
    errors = diff_descriptors(base, renamed, allow)
    assert any("removed/renamed" in e for e in errors)
    assert any("unexpected new tool" in e for e in errors)

    removed = _synthetic_snapshot([])
    assert any("removed/renamed" in e for e in diff_descriptors(base, removed, allow))

    required_change = _synthetic_snapshot(
        [
            _synthetic_tool(
                inputSchema={
                    "type": "object",
                    "properties": {"repo": {"type": "string"}, "extra": {"type": "string"}},
                    "required": ["extra"],
                }
            )
        ]
    )
    assert any("unexpected descriptor change" in e for e in diff_descriptors(base, required_change, allow))
    allow_req = _empty_allowlist()
    allow_req["descriptor_changes"]["graph_query"] = {"added_input_params": ["extra"]}
    assert any("required input params changed" in e for e in diff_descriptors(base, required_change, allow_req))


def test_allowlist_accepts_optional_param_and_output_schema_only_when_listed():
    base = _synthetic_snapshot([_synthetic_tool()])
    current = _synthetic_snapshot(
        [
            _synthetic_tool(
                description="query with metadata",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string"},
                        "include_metadata": {"type": "boolean", "default": False},
                    },
                    "required": [],
                },
                outputSchema={"type": "object", "properties": {"metadata": {"type": "object"}}},
            )
        ]
    )
    allow = _empty_allowlist()
    errors = diff_descriptors(base, current, allow)
    assert any("unexpected descriptor change" in e for e in errors)

    # Incomplete allowlist: only the optional param is allowed; description and
    # output schema changes must still be rejected.
    allow["descriptor_changes"]["graph_query"] = {
        "added_input_params": ["include_metadata"],
    }
    errors = diff_descriptors(base, current, allow)
    assert not any("added input params" in e for e in errors)
    assert any("description changed" in e for e in errors)
    assert any("output schema changed" in e for e in errors)

    allow["descriptor_changes"]["graph_query"] = {
        "added_input_params": ["include_metadata"],
        "description_changed": True,
        "output_schema_changed": True,
    }
    assert diff_descriptors(base, current, allow) == []


def test_additive_output_key_allowlist():
    expected = {"meta": {"returned": 1}, "nodes": [{"id": "a"}]}
    actual = {"meta": {"returned": 1, "pagination": {"limit": 50}}, "nodes": [{"id": "a"}]}
    assert diff_unexpected(expected, actual, []) != []
    assert diff_unexpected(expected, actual, ["meta.pagination"]) == []
    # Removals are never allowed.
    assert diff_unexpected(expected, {"meta": {}, "nodes": [{"id": "a"}]}, ["meta.pagination"])


# ---------------------------------------------------------------------------
# Tests — legacy artifact degradation smoke
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_artifact_degrades_without_crashing(
    tmp_path: Path, compat_repo: Path
):
    """An artifact missing newer tables still serves reads with degraded markers."""
    legacy = tmp_path / "legacy_repo"
    shutil.copytree(compat_repo, legacy)
    meta_path = legacy / ".batho" / "artifact" / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    removed_files = []
    for key in ("workspace_manifests", "run_artifacts", "file_changelog"):
        filename = meta.get("active_files", {}).pop(key, None)
        if filename:
            removed_files.append(filename)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    for filename in removed_files:
        artifact_file = legacy / ".batho" / "artifact" / filename
        if artifact_file.exists():
            artifact_file.unlink()

    cfg = tmp_path / "legacy-repos.json"
    RepoRegistry(config_path=cfg).add("legacy", str(legacy))
    app = create_app(registry_path=cfg, disabled_tools=set())

    # Legacy tools must still respond (degraded markers / empty lists), never raise.
    status = await app.call_tool("batho_status", {"repo": "legacy"})
    assert not getattr(status, "is_error", False)
    assert status.structured_content["total"] == 1

    overview = await app.call_tool("graph_overview", {"repo": "legacy"})
    assert not getattr(overview, "is_error", False)
    assert "overview" in overview.structured_content

    runs = await app.call_tool("batho_list_runs", {"repo": "legacy"})
    assert not getattr(runs, "is_error", False)
    assert "runs" in runs.structured_content

    # A missing run should surface a clean client error envelope, not a crash.
    history = await app.call_tool(
        "batho_history", {"repo": "legacy", "run_id": "does-not-exist"}
    )
    payload = history.structured_content
    if getattr(history, "is_error", False):
        assert payload.get("error") is True
        assert payload.get("error_type") == "client_error"
