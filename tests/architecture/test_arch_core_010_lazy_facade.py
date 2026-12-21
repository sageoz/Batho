"""tests/architecture/test_arch_core_010_lazy_facade.py — ARCH-CORE-010 / ARCH-XCUT-006.

The root package facade and utils/config package exports load lazily via PEP 562
so importing ``batho`` does not pull the heavy engine stack.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

HEAVY_MODULE_SUFFIXES = (
    "batho.modules.extraction.pipeline",
    "batho.modules.storage.arrow_bundle",
    "batho.modules.graph.builder.codegraph",
    "batho.modules.graph.builder.arrow_graph",
    "batho.modules.graph.builder.factory",
    "batho.modules.compression.bsg_map",
)


def _run_probe(code: str) -> dict:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_arch_core_010_plain_import_batho_is_lazy() -> None:
    data = _run_probe(
        "import json, sys, batho\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('batho.'))\n"
        "print(json.dumps({'loaded': loaded, 'version': batho.__version__, 'all': batho.__all__}))\n"
    )
    assert data["loaded"] == []
    assert data["version"] == "2.0.1"
    assert data["all"] == [
        "CodeGraphIndexer",
        "InMemoryGraph",
        "ArrowGraph",
        "create_graph",
        "BSGMap",
        "get_config_cached",
        "reload_config",
        "get_logger",
    ]


def test_arch_xcut_006_plain_import_does_not_load_engine_stack() -> None:
    code = (
        "import json, sys, batho\n"
        f"suffixes = {HEAVY_MODULE_SUFFIXES!r}\n"
        "data = {s: s in sys.modules for s in suffixes}\n"
        "data['structlog'] = 'structlog' in sys.modules\n"
        "print(json.dumps(data))\n"
    )
    loaded = _run_probe(code)
    assert not any(loaded.values()), loaded


def test_arch_core_010_utils_and_config_package_imports_are_lazy() -> None:
    data = _run_probe(
        "import json, sys\n"
        "import batho.utils\n"
        "import batho.core.config\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('batho'))\n"
        "print(json.dumps({\n"
        "  'loaded': loaded,\n"
        "  'structlog': 'structlog' in sys.modules,\n"
        "  'pydantic': 'pydantic' in sys.modules,\n"
        "  'yaml': 'yaml' in sys.modules,\n"
        "}))\n"
    )
    assert data["loaded"] == ["batho", "batho.core", "batho.core.config", "batho.utils"]
    assert data["structlog"] is False
    assert data["pydantic"] is False
    assert data["yaml"] is False


def test_arch_core_010_public_exports_preserved() -> None:
    import batho

    for name in batho.__all__:
        assert hasattr(batho, name), name
        assert name in dir(batho)
    assert batho.__version__ == "2.0.1"
    from batho import BSGMap, CodeGraphIndexer, get_config_cached, get_logger

    assert CodeGraphIndexer is batho.CodeGraphIndexer
    assert BSGMap is batho.BSGMap
    assert callable(get_config_cached)
    assert callable(get_logger)
    with pytest.raises(AttributeError):
        getattr(batho, "not_a_public_symbol")


def test_arch_core_010_utils_and_config_lazy_symbols_resolve() -> None:
    import batho.core.config as config
    import batho.utils as utils

    for name in utils.__all__:
        assert hasattr(utils, name), name
        assert name in dir(utils)
    for name in config.__all__:
        assert hasattr(config, name), name
        assert name in dir(config)
    assert callable(utils.get_logger)
    assert callable(config.get_config_for_root)
