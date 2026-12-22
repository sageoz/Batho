"""ARCH-SDK-012 regression: highest-volume hook decisions are timed into the
active host's PluginTelemetry (and remain a no-op without a host).
"""

from __future__ import annotations

from pathlib import Path

from batho_plugin import PluginContext, Stage, load_host
from batho_plugin.hooks import detect_language, should_prune
from batho_plugin.runtime import get_active_plugin_host, set_active_plugin_host


def test_prune_decision_timed_on_active_host() -> None:
    host = load_host(config={"plugins": {}})
    builtins = host.get_set("builtins", language="python")
    noise = host.get_set("noise_symbols", language="python")
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(host)
        for ref in ("len", "print", "custom_symbol", "x.y"):
            should_prune(
                ref,
                "USES",
                "python",
                "src/app.py",
                True,
                None,
                builtins=builtins,
                noise_symbols=noise,
            )
    finally:
        set_active_plugin_host(prev)
    snapshot = host.telemetry.snapshot()
    entry = snapshot["plugins"]["batho_plugin.hooks.prune_stub"]
    assert entry["calls"] == 4
    assert entry["total_ns"] > 0
    assert entry["errors"] == 0
    prune_stage = snapshot["stages"]["batho_plugin.hooks.prune_stub"]["should_prune"]
    assert prune_stage["calls"] == 4
    assert prune_stage["avg_ns"] == prune_stage["total_ns"] // 4


def test_language_detect_timed_on_active_host() -> None:
    host = load_host(config={"plugins": {}})
    ext_map = host.get_map("ext_to_language")
    special = host.get_map("special_filenames")
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(host)
        assert detect_language("src/app.py", ext_map, special) == "python"
        assert detect_language("src/unknown.zzz", ext_map, special) is None
    finally:
        set_active_plugin_host(prev)
    snapshot = host.telemetry.snapshot()
    entry = snapshot["plugins"]["batho_plugin.hooks.language_detect"]
    assert entry["calls"] == 2
    assert entry["total_ns"] > 0
    stages = snapshot["stages"]["batho_plugin.hooks.language_detect"]
    assert stages["detect_language"]["calls"] == 2


def test_explicit_host_parameter_times_without_active_host() -> None:
    host = load_host(config={"plugins": {}})
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(None)
        decision = should_prune(
            "len",
            "USES",
            "python",
            "src/app.py",
            True,
            None,
            builtins=host.get_set("builtins", language="python"),
            noise_symbols=host.get_set("noise_symbols", language="python"),
            host=host,
        )
        assert decision.prune is True
        language = detect_language(
            "src/app.py",
            host.get_map("ext_to_language"),
            host.get_map("special_filenames"),
            host=host,
        )
        assert language == "python"
    finally:
        set_active_plugin_host(prev)
    snapshot = host.telemetry.snapshot()["plugins"]
    assert snapshot["batho_plugin.hooks.prune_stub"]["calls"] == 1
    assert snapshot["batho_plugin.hooks.language_detect"]["calls"] == 1


def test_noop_without_host() -> None:
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(None)
        decision = should_prune("len", "USES", "python", "src/app.py", True, None)
        assert decision.prune is True
        assert detect_language("src/app.py", {".py": "python"}) == "python"
    finally:
        set_active_plugin_host(prev)


def test_worker_sink_deltas_merge(tmp_path) -> None:
    from batho_plugin.telemetry import PluginTelemetry

    worker = PluginTelemetry()
    worker._owner_pid = -1  # simulate a spawn-worker replica
    worker._sink_dir = str(tmp_path)
    worker.record_decision("batho_plugin.hooks.prune_stub", "should_prune", 15)
    worker.record_decision(
        "batho_plugin.hooks.language_detect", "detect_language", 25, changed=True
    )
    worker._flush_to_sink()

    owner = PluginTelemetry()
    owner._sink_dir = str(tmp_path)
    owner.record_decision("batho_plugin.hooks.prune_stub", "should_prune", 5)
    first = owner.snapshot()
    prune = first["plugins"]["batho_plugin.hooks.prune_stub"]
    assert prune["calls"] == 2
    assert prune["total_ns"] == 20
    detect = first["plugins"]["batho_plugin.hooks.language_detect"]
    assert detect["calls"] == 1
    assert detect["changed"] == 1
    assert (
        first["stages"]["batho_plugin.hooks.prune_stub"]["should_prune"]["calls"] == 2
    )
    assert (
        first["stages"]["batho_plugin.hooks.language_detect"]["detect_language"][
            "changed"
        ]
        == 1
    )
    # Repeated snapshots stay stable (merged deltas live in owner counters).
    assert owner.snapshot() == first


def test_dispatch_times_once_without_double_count() -> None:
    host = load_host(config={"plugins": {}})
    hook = next(
        r.plugin
        for r in host.hook_registrations()
        if r.plugin.plugin_id == "batho_plugin.hooks.language_detect"
    )
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(host)
        host.dispatch(
            Stage.ON_FILE_DETECTED,
            PluginContext(file_path="src/app.py", root_path=Path(".")),
        )
    finally:
        set_active_plugin_host(prev)
    snapshot = host.telemetry.snapshot()
    entry = snapshot["plugins"]["batho_plugin.hooks.language_detect"]
    assert entry["calls"] == 1
    assert set(snapshot["stages"]["batho_plugin.hooks.language_detect"]) == {
        "on_file_detected"
    }
    assert hook is not None
