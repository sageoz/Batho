"""Unit coverage for plugins CLI dispatch, doctor, fingerprint, and rendering."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from batho.cli import plugins as plugins_mod


class _Namespace(argparse.Namespace):
    pass


def _ns(**kwargs) -> argparse.Namespace:
    return _Namespace(**kwargs)


def test_cmd_plugins_dispatches_all_subcommands(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    for name in ("validate", "list", "apply", "fingerprint"):
        monkeypatch.setattr(
            plugins_mod,
            f"_cmd_{name}",
            lambda _args, _name=name: (seen.append(_name), 7)[1],
        )
    assert plugins_mod.cmd_plugins(_ns(plugins_command="validate")) == 7
    assert plugins_mod.cmd_plugins(_ns(plugins_command="list")) == 7
    assert plugins_mod.cmd_plugins(_ns(plugins_command="apply")) == 7
    assert plugins_mod.cmd_plugins(_ns(plugins_command="fingerprint")) == 7
    assert plugins_mod.cmd_plugins(_ns(plugins_command="nope")) == 1
    assert seen == ["validate", "list", "apply", "fingerprint"]


def test_cmd_fingerprint_success_empty_and_load_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import batho_plugin
    import batho_plugin.fingerprint as fp_mod
    from batho.core.config import loader as loader_mod

    monkeypatch.setattr(loader_mod, "get_config_for_root", lambda _root: {"plugins": {}})

    host = SimpleNamespace(plugin_ids=["a", "b"])
    monkeypatch.setattr(batho_plugin, "load_host", lambda config=None: host)
    monkeypatch.setattr(fp_mod, "fingerprint_from_host", lambda _host: "fp123")
    assert plugins_mod._cmd_fingerprint(_ns(root=tmp_path)) == 0
    out = capsys.readouterr().out
    assert "fp123" in out and "plugins: 2 loaded" in out

    monkeypatch.setattr(fp_mod, "fingerprint_from_host", lambda _host: "")
    assert plugins_mod._cmd_fingerprint(_ns(root=tmp_path)) == 0
    assert "(empty plugin set)" in capsys.readouterr().out

    monkeypatch.setattr(
        batho_plugin, "load_host", lambda config=None: (_ for _ in ()).throw(RuntimeError("host boom"))
    )
    assert plugins_mod._cmd_fingerprint(_ns(root=tmp_path)) == 1
    assert "host boom" in capsys.readouterr().out


def test_cmd_doctor_error_and_drift_scenarios(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import batho_plugin
    import batho_plugin.fingerprint as fp_mod
    import batho.modules.storage.arrow_bundle.bundle as bundle_mod
    from batho.core.config import loader as loader_mod

    cfg = {
        "plugins": {
            "external": {"enabled": True},
            "fingerprint_in_cache": False,
        }
    }
    monkeypatch.setattr(loader_mod, "get_config_for_root", lambda _root: cfg)
    host = SimpleNamespace(plugin_ids=["b", "a"])
    monkeypatch.setattr(batho_plugin, "load_host", lambda config=None: host)
    monkeypatch.setattr(fp_mod, "fingerprint_from_host", lambda _host: "current")

    monkeypatch.setattr(
        batho_plugin, "load_host", lambda config=None: (_ for _ in ()).throw(RuntimeError("no host"))
    )
    assert plugins_mod._cmd_doctor(_ns(root=tmp_path)) == 1
    raw = capsys.readouterr().out
    failed = json.loads(raw[raw.index("{") :])
    assert failed["host"].startswith("failed:")
    monkeypatch.setattr(batho_plugin, "load_host", lambda config=None: host)

    class _Bundle:
        def __init__(self, mode: str):
            self.mode = mode
            self.calls = 0

        def list_runs(self):
            if self.mode == "list_fail":
                raise RuntimeError("list fail")
            return [
                {"run_uuid": "new", "started_at": "2026-02-01"},
                {"run_uuid": "old", "started_at": "2026-01-01"},
            ]

        def get_run_artifacts(self, run_uuid: str):
            self.calls += 1
            if self.mode == "skip_fail" and self.calls == 1:
                raise RuntimeError("artifact fail")
            if self.mode == "none" or (self.mode == "skip_fail" and self.calls == 2):
                return {}
            return {"telemetry_metrics": {"plugin_fingerprint": "current" if self.mode == "match" else "stale"}}

    for mode, expected_drift in (
        ("match", "none"),
        ("mismatch", "drift:"),
        ("none", "unknown"),
        ("skip_fail", "unknown"),
        ("list_fail", "unknown"),
    ):
        if mode == "list_fail":
            class _ListFail:
                def __init__(self, _root):
                    raise RuntimeError("bundle fail")
        elif mode == "skip_fail":
            created: list[_Bundle] = []

            class _ListFail:
                def __init__(self, _root):
                    self.db = _Bundle(mode)
                    created.append(self.db)

                def list_runs(self):
                    return self.db.list_runs()

                def get_run_artifacts(self, run_uuid):
                    return self.db.get_run_artifacts(run_uuid)

            monkeypatch.setattr(bundle_mod, "BathoBundle", _ListFail)
            assert plugins_mod._cmd_doctor(_ns(root=tmp_path)) == 0
            raw = capsys.readouterr().out
            report = json.loads(raw[raw.index("{") :])
            assert report["drift"] == "unknown (no artifact fingerprint recorded)"
            continue
        monkeypatch.setattr(bundle_mod, "BathoBundle", lambda _root, m=mode: _Bundle(m))
        assert plugins_mod._cmd_doctor(_ns(root=tmp_path)) == 0
        raw = capsys.readouterr().out
        report = json.loads(raw[raw.index("{") :])
        assert report["external_enabled"] is True
        assert report["fingerprint_in_cache"] is False
        assert report["drift"].startswith(expected_drift)
        if mode == "match":
            assert report["artifact_run"] == "new"


def test_cmd_list_failure_and_custom_path_branches(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import batho_plugin
    import batho.orchestrator.plugin_service as plugin_service_mod
    from batho.core.config import loader as loader_mod

    cfg = {
        "rules": {
            "custom_rules_path": "../outside.yaml",
            "custom_rules_dir": ".missing-plugins",
            "auto_load_all_plugins": False,
            "builtin_plugins": ["demo"],
        },
        "plugins": {},
    }
    monkeypatch.setattr(loader_mod, "get_config_for_root", lambda _root: cfg)
    monkeypatch.setattr(plugin_service_mod, "discover_packaged_plugins", lambda _cfg: {})
    monkeypatch.setattr(
        plugin_service_mod,
        "plugin_alias",
        lambda name: name.removeprefix("bsg_"),
    )
    monkeypatch.setattr(
        batho_plugin,
        "load_host",
        lambda config=None: (_ for _ in ()).throw(RuntimeError("host down")),
    )
    assert plugins_mod._cmd_list(_ns(root=tmp_path)) == 0
    out = capsys.readouterr().out
    assert "[host load failed: host down]" in out
    assert "custom_file" in out and "unresolvable" in out
    assert ".missing-plugins" in out and "[missing]" in out

    # custom file resolves and host registrations render all three kinds
    plugin_file = tmp_path / "custom.yaml"
    plugin_file.write_text(
        "plugin_id: custom\nversion: 2.0.0\nclass: custom\n", encoding="utf-8"
    )
    cfg["rules"]["custom_rules_path"] = "custom.yaml"
    cfg["rules"]["custom_rules_dir"] = "plugin-dir"
    pdir = tmp_path / "plugin-dir"
    pdir.mkdir()
    (pdir / "a.yaml").write_text("plugin_id: a\n", encoding="utf-8")
    (pdir / "b.yml").write_text("plugin_id: b\n", encoding="utf-8")

    data_reg = SimpleNamespace(plugin_id="d", plugin_class="core", version="1")
    hook_plugin = SimpleNamespace(plugin_id="h", plugin_class="core", stages=[SimpleNamespace(value="pre")], version="2")
    hook_reg = SimpleNamespace(plugin=hook_plugin, plugin_class="core")
    rule_reg = SimpleNamespace(plugin_id="r", plugin_class="core", version="3")
    host = SimpleNamespace(
        data_registrations=lambda: [data_reg],
        hook_registrations=lambda: [hook_reg],
        rule_registrations=lambda: [rule_reg],
    )
    monkeypatch.setattr(batho_plugin, "load_host", lambda config=None: host)
    monkeypatch.setattr(
        plugin_service_mod,
        "discover_packaged_plugins",
        lambda _cfg: {"demo": plugin_file},
    )
    assert plugins_mod._cmd_list(_ns(root=tmp_path)) == 0
    out = capsys.readouterr().out
    assert "type=data" in out and "type=hook" in out and "type=rule" in out
    assert "custom_file" in out and "custom_dir:a.yaml" in out and "custom_dir:b.yml" in out
    assert "[loaded]" in out


def test_yaml_head_meta_and_print_gate_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert plugins_mod._yaml_head_meta(tmp_path / "missing.yaml") == {}
    p = tmp_path / "p.yaml"
    p.write_text("plugin_id: 'p'\nversion: 1.2.3\nclass: custom\n", encoding="utf-8")
    assert plugins_mod._yaml_head_meta(p) == {
        "plugin_id": "p",
        "version": "1.2.3",
        "class": "custom",
    }
    plugins_mod._print_gate(
        {
            "passed": False,
            "sample_size": 20,
            "selectivity_pct": 10.0,
            "rules": [
                {"rule": "r1", "verdict": "pass", "hits": 1, "hit_pct": 5.0, "delta_nonempty": 1},
                {"rule": "r2", "verdict": "warn", "hits": 2, "hit_pct": 10.0, "delta_nonempty": 1, "reasons": ["why"], "evidence": ["e1"]},
                {"rule": "r3", "verdict": "fail", "hits": 0, "hit_pct": 0.0, "delta_nonempty": 0, "reasons": ["bad"]},
            ],
            "errors": ["gate err"],
        }
    )
    out = capsys.readouterr().out
    assert "fixture gate: FAIL" in out
    assert "[ok] r1" in out and "[warn] r2" in out and "[FAIL] r3" in out
    assert "e.g. e1" in out and "gate err" in out

    plugins_mod._print_validate_result(
        {
            "valid": False,
            "plugin_file": "p.yaml",
            "schema_version": "bsg-plugin.v2",
            "rule_count": 2,
            "warnings": ["warn"],
            "errors": ["err"],
            "conflict_warnings": ["conflict"],
        }
    )
    result_out = capsys.readouterr().out
    assert "invalid: p.yaml" in result_out
    assert "warning: warn" in result_out
    assert "error: err" in result_out
    assert "conflict: conflict" in result_out


def test_cmd_apply_json_and_text_outputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import batho.orchestrator.plugins_apply as apply_mod

    def _result(**overrides):
        base = {
            "success": True,
            "message": "applied",
            "dry_run": True,
            "run_uuid": "run-1",
            "entities_updated": 3,
            "rules_applied": 2,
            "files_rewritten": 1,
            "rule_hits": {"r1": 2, "r2": 1},
            "interception_totals": {"p": 2},
            "semantic_edges_added": 4,
            "errors": [],
            "warnings": ["careful"],
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    monkeypatch.setattr(apply_mod, "run_plugins_apply", lambda _opts: _result())
    base_args = {
        "root": tmp_path,
        "plugin": None,
        "plugins_only": False,
        "dry_run": True,
        "json": True,
    }
    assert plugins_mod._cmd_apply(_ns(**base_args)) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["success"] is True and data["run_uuid"] == "run-1"
    assert data["semantic_edges_added"] == 4

    monkeypatch.setattr(
        apply_mod,
        "run_plugins_apply",
        lambda _opts: _result(success=False, message="nope", errors=["e"]),
    )
    assert plugins_mod._cmd_apply(_ns(**base_args)) == 1
    assert json.loads(capsys.readouterr().out)["success"] is False

    base_args["json"] = False
    monkeypatch.setattr(apply_mod, "run_plugins_apply", lambda _opts: _result())
    assert plugins_mod._cmd_apply(_ns(**base_args)) == 0
    out = capsys.readouterr().out
    assert "[dry-run] entities updated:" in out
    assert "edges derived:" in out
    assert "rule hits:" in out
    assert "run: run-1" in out
    assert "warning: careful" in out
    assert "applied" in out

    monkeypatch.setattr(
        apply_mod,
        "run_plugins_apply",
        lambda _opts: _result(success=False, message="failed hard"),
    )
    assert plugins_mod._cmd_apply(_ns(**base_args)) == 1
    assert "error: failed hard" in capsys.readouterr().err
