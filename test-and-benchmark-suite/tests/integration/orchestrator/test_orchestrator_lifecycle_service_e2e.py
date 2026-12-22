"""ARCH-ORCH-003 (behavioral half): the shared lifecycle service is wired
into the real build/patch/plugins-apply orchestrators — verified end-to-end
with in-process runs. Integration-weight: executes full builds, so it lives
under the integration type (120 s budget), not the 5 s unit budget.
"""

from __future__ import annotations

from pathlib import Path


def test_build_patch_apply_use_shared_lifecycle(
    tmp_path: Path, monkeypatch
) -> None:
    import batho.orchestrator.build as build_mod
    import batho.orchestrator.patch as patch_mod
    import batho.orchestrator.plugins_apply as apply_mod

    calls: dict[str, int] = {
        "build.refresh_communities": 0,
        "build.finalize_run_enrich": 0,
        "patch.refresh_communities": 0,
        "patch.finalize_run_enrich": 0,
        "apply.refresh_communities": 0,
        "apply.finalize_run_enrich": 0,
    }

    def _spy(module_name: str, attr: str) -> None:
        real = getattr(monkeypatch_target(module_name), attr)

        def _wrapper(*args, **kwargs):
            calls[f"{module_name}.{attr}"] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(monkeypatch_target(module_name), attr, _wrapper)

    def monkeypatch_target(name: str):
        return {"build": build_mod, "patch": patch_mod, "apply": apply_mod}[name]

    for module_name in ("build", "patch", "apply"):
        for attr in ("refresh_communities", "finalize_run_enrich"):
            _spy(module_name, attr)

    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text(
        "import a\n\ndef beta():\n    return a.alpha()\n", encoding="utf-8"
    )
    res = build_mod.run_build(
        build_mod.BuildOptions(root=root, force_full=True, max_workers=1)
    )
    assert res.success, res.warnings

    (root / "a.py").write_text("def alpha():\n    return 2\n", encoding="utf-8")
    pres = patch_mod.run_patch(patch_mod.PatchOptions(root=root, verbose=False))
    assert pres.success, pres.warnings

    # Seed a rules-enabled apply fixture on the built artifact.
    pdir = root / ".batho" / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "noop.yaml").write_text(
        """schema_version: bsg-plugin.v2
plugin_id: noop_p
name: Noop P
version: 1.0.0
enabled: true
rules:
  - rule_id: noop-rule
    name: noop-rule
    description: matches nothing
    severity: info
    priority: 10
    enabled: true
    matchers:
      name_patterns: ["zz-no-match"]
    actions:
      metadata:
        bsg.domain: noop
""",
        encoding="utf-8",
    )
    (root / "batho.yaml").write_text(
        "rules:\n  enabled: true\n  auto_load_all_plugins: false\n"
        "  builtin_plugins: []\n  custom_rules_dir: .batho/plugins\n",
        encoding="utf-8",
    )
    from batho.core.config.loader import reload_config

    reload_config()
    try:
        ares = apply_mod.run_plugins_apply(apply_mod.PluginsApplyOptions(root=root))
        assert ares.success, ares.message
    finally:
        reload_config()

    assert calls["build.refresh_communities"] == 1
    assert calls["build.finalize_run_enrich"] == 1
    assert calls["patch.refresh_communities"] == 1
    assert calls["patch.finalize_run_enrich"] == 1
    assert calls["apply.refresh_communities"] == 1
    assert calls["apply.finalize_run_enrich"] == 1
