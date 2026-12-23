"""Shipped-artifact parity tests — catch monorepo-only imports.

Regression guard for the `No module named 'sdk'` production failure: new
MCP tools imported the plugin SDK through the monorepo-relative path
`sdk.batho_plugin`, which resolves in the repo checkout (editable venv)
but NOT in the shipped wheel (hatchling maps `sdk/batho_plugin` to
top-level `batho_plugin`; no `sdk` parent ships). These tests verify
imports against the SHIPPED wheel, not the checkout.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import zipfile
from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest

def _repo_py_files():
    yield from (REPO_ROOT / "batho").rglob("*.py")


def _import_toplevels(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    tops: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                tops.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            tops.add(node.module.split(".")[0])
    return tops


def test_no_monorepo_only_imports():
    """No module inside batho/ may import `sdk.*` — the monorepo-relative
    path resolves only in the checkout, never in the shipped wheel."""
    offenders = []
    for path in _repo_py_files():
        if "sdk" in _import_toplevels(path):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, (
        f"monorepo-only imports (sdk.*) found in: {offenders} — import "
        "`batho_plugin` (the shipped top-level package) instead."
    )


def _build_wheel(tmp_path: Path) -> Path:
    """Build the wheel via uv (offline, cached) or pip; skip when neither
    can run (e.g. no network for build isolation)."""
    out = tmp_path / "wheel"
    out.mkdir()
    uv_res = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out), str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if uv_res.returncode != 0:
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "-w",
                str(out),
                str(REPO_ROOT),
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if res.returncode != 0:
            pytest.skip(f"wheel build unavailable (uv+pip failed): {res.stderr[-300:]}")
    wheels = list(out.glob("*.whl"))
    assert wheels, "no wheel built"
    return wheels[0]


def test_wheel_ships_first_party_packages(tmp_path: Path):
    """The wheel ships `batho` + `batho_plugin` as top-level packages and
    never a monorepo-only `sdk` parent."""
    wheel = _build_wheel(tmp_path)
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
    tops = {n.split("/")[0] for n in names if n.endswith(".py")}
    assert "batho" in tops, f"wheel does not ship batho: {sorted(tops)}"
    assert "batho_plugin" in tops, f"wheel does not ship batho_plugin: {sorted(tops)}"
    assert "sdk" not in tops, f"wheel ships a monorepo-only sdk parent: {sorted(tops)}"


def test_shipped_wheel_imports_mcp_tools(tmp_path: Path):
    """The exact production failure: `import batho.mcp.tools` (which
    transitively imports the plugin SDK) must succeed against the SHIPPED
    wheel with the repo checkout scrubbed from sys.path."""
    wheel = _build_wheel(tmp_path)
    extract_dir = tmp_path / "shipped"
    with zipfile.ZipFile(wheel) as z:
        z.extractall(extract_dir)

    probe = (
        "import sys, json\n"
        "from pathlib import Path\n"
        f"wheel_dir = {str(extract_dir)!r}\n"
        "repo_root = Path(" + repr(str(REPO_ROOT)) + ")\n"
        "# Scrub every sys.path entry that resolves to the repo root (the\n"
        "# editable install) or its sdk/ dir — simulating the installed\n"
        "# runtime, where neither exists.\n"
        "from pathlib import Path\n"
        "scrubbed = []\n"
        "for p in sys.path:\n"
        "    try:\n"
        "        rp = Path(p or '.').resolve()\n"
        "    except OSError:\n"
        "        scrubbed.append(p); continue\n"
        "    if rp == repo_root or rp == repo_root / 'sdk':\n"
        "        continue\n"
        "    scrubbed.append(p)\n"
        "sys.path = [wheel_dir] + scrubbed\n"
        "assert 'sdk' not in {m.split('.')[0] for m in sys.modules}\n"
        "import batho.mcp.tools\n"
        "import batho_plugin\n"
        "print(json.dumps({'ok': True,\n"
        "                  'batho_from': batho.__file__,\n"
        "                  'plugin_from': batho_plugin.__file__}))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=str(tmp_path),  # cwd outside the repo: no implicit repo-root entry
    )
    assert res.returncode == 0, f"shipped-artifact import failed:\n{res.stderr[-2000:]}"
    report = json.loads(res.stdout.strip().splitlines()[-1])
    # Both first-party packages must resolve INSIDE the extracted wheel —
    # proving the import used the shipped artifact, not the checkout.
    assert report["batho_from"].startswith(str(extract_dir))
    assert report["plugin_from"].startswith(str(extract_dir))
