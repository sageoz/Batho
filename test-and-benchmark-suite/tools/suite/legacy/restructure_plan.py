"""tools/suite/restructure_plan.py — compute the W2 physical restructure plan.

For every test file: type classification, module id, target directory,
target file name (spec-curated override or mechanical derivation), and
provenance (finding ids, legacy path). The output feeds the executor and
becomes the seed of ``tests/suite_manifest.json``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .classify import classify_file
from ..inventory import FileFacts, scan_suite
from ..contracts import PlanEntry
from .naming import clean_subject

# area subdir -> (module id, name prefix)
AREA_TABLE: dict[str, tuple[str, str]] = {
    "core/config": ("core", "config"),
    "core/schemas": ("core", "schemas"),
    "core": ("core", "core"),
    "utils": ("utils", "utils"),
    "modules/extraction": ("modules.extraction", "extraction"),
    "modules/graph": ("modules.graph", "graph"),
    "modules/storage": ("modules.storage", "storage"),
    "modules/dependency": ("modules.dependency", "dependency"),
    "modules/compression": ("modules.compression", "compression"),
    "modules/enrich": ("modules.enrich", "enrich"),
    "modules/integrity": ("modules.integrity", "integrity"),
    "modules/config": ("core", "config"),
    "modules/agent_layer": ("modules.agent_layer", "agent_layer"),
    "mcp": ("mcp", "mcp"),
    "sdk": ("sdk", "sdk"),
    "orchestrator": ("orchestrator", "orchestrator"),
    "cli": ("cli", "cli"),
    "install": ("install", "install"),
    "architecture": ("architecture", "architecture"),
    "determinism": ("architecture", "determinism"),
    "golden": ("modules.graph", "golden"),
    "scripts": ("scripts", "scripts"),
    "packaging": ("packaging", "packaging"),
    "enrich": ("modules.enrich", "enrich"),
    "agent_layer": ("modules.agent_layer", "agent_layer"),
    "refine": ("orchestrator", "orchestrator"),
    "plugins": ("sdk", "sdk"),
}

FINDING_MODULE_AREA = {
    "EXTR": "modules/extraction",
    "GRAPH": "modules/graph",
    "STOR": "modules/storage",
    "DEP": "modules/dependency",
    "COMP": "modules/compression",
    "ENRICH": "modules/enrich",
    "INTEG": "modules/integrity",
    "MCP": "mcp",
    "MCP-MERGED": "mcp",
    "SDK": "sdk",
    "ORCH": "orchestrator",
    "CLI": "cli",
    "CORE": "core",
    "TOOL": "architecture",
    "XCUT": "architecture",
}



def _current_area(path: str) -> str:
    """Map a current test path to its area key for AREA_TABLE."""
    parts = path.split("/")
    if len(parts) < 3:
        return ""
    if parts[1] == "modules" and len(parts) >= 3:
        if parts[2] == "config":
            return "modules/config"
        return f"modules/{parts[2]}"
    if parts[1] == "core" and len(parts) >= 3 and parts[2] in ("config", "schemas"):
        return f"core/{parts[2]}"
    return parts[1]


def module_from_findings(facts: FileFacts) -> str | None:
    for fid in sorted(facts.finding_ids):
        mm = re.match(r"ARCH-([A-Z]+(?:-[A-Z]+)?)-\d{3}", fid)
        if mm and mm.group(1) in FINDING_MODULE_AREA:
            return FINDING_MODULE_AREA[mm.group(1)]
    return None


def build_name(prefix: str, subject: str, stem_fallback: str) -> str:
    subject = subject.strip("_")
    if not subject:
        subject = stem_fallback
    # the prefix word is implied by context: drop its occurrences inside the
    # subject so ``plugins_config`` in the config area becomes ``plugins``.
    prefix_words = [w for w in prefix.split("_") if w]
    words = [w for w in subject.split("_") if w not in prefix_words]
    subject = "_".join(words) if words else subject.split("_")[0]
    if subject == prefix or subject.startswith(prefix + "_"):
        return f"test_{subject}.py"
    return f"test_{prefix}_{subject}.py"


def plan_migration(
    repo_root: Path, overrides: dict[str, dict]
) -> tuple[list[PlanEntry], list[str]]:
    files = scan_suite(repo_root)
    entries: list[PlanEntry] = []
    problems: list[str] = []
    for facts in sorted(files, key=lambda f: f.path):
        src = facts.path
        stem = Path(src).stem
        ftype = classify_file(facts)
        override = overrides.get(src)
        if override:
            dst = override["target"]
            module = override["module"]
            entry = PlanEntry(
                src=src,
                dst=dst,
                type=override["type"] if override["type"] != "split" else ftype,
                module=module,
                override=True,
                finding_ids=sorted(facts.finding_ids),
            )
            entries.append(entry)
            continue

        area = _current_area(src)
        if area not in AREA_TABLE:
            problems.append(f"no-area-mapping: {src}")
            continue
        module, prefix = AREA_TABLE[area]

        # storage subdirs flatten into modules/storage
        # determinism/golden keep their own area dirs
        if ftype == "benchmark":
            target_dir = "tests/benchmark"
        elif area in ("determinism", "golden"):
            target_dir = f"tests/integration/{area}"
        elif area == "packaging":
            target_dir = "tests/integration/packaging"
        elif area == "scripts":
            target_dir = "tests/unit/scripts"
        elif area in ("enrich", "agent_layer"):
            target_dir = f"tests/{ftype}/modules/{area}"
        elif area == "modules/config":
            target_dir = f"tests/{ftype}/core/config"
        else:
            target_dir = f"tests/{ftype}/{area}"

        # module refinement for determinism/golden files: use finding module
        fid_module = module_from_findings(facts)
        if area in ("determinism", "golden") and fid_module:
            module = fid_module

        subject = clean_subject(stem)
        name = build_name(prefix, subject, stem_fallback=stem.replace("test_", "", 1) or "behaviour")
        dst = f"{target_dir}/{name}"
        entry = PlanEntry(
            src=src,
            dst=dst,
            type=ftype,
            module=module,
            subject=subject,
            finding_ids=sorted(facts.finding_ids),
        )
        entries.append(entry)

    # collision detection
    seen: dict[str, list[PlanEntry]] = {}
    for entry in entries:
        seen.setdefault(entry.dst, []).append(entry)
    for dst, group in sorted(seen.items()):
        if len(group) > 1:
            problems.append(
                "collision: " + dst + " <- " + ", ".join(g.src for g in group)
            )
    return entries, problems


def plan_to_json(entries: list[PlanEntry]) -> str:
    payload = [
        {
            "src": e.src,
            "dst": e.dst,
            "type": e.type,
            "module": e.module,
            "finding_ids": e.finding_ids,
            "override": e.override,
            "notes": e.notes,
        }
        for e in sorted(entries, key=lambda x: x.src)
    ]
    return json.dumps(payload, indent=1, sort_keys=True) + "\n"
