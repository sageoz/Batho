"""Level-1 v2 golden + isolation tests (T1.6).

Build-level guarantees for community detection:
1. Golden byte-identical rebuild — two consecutive full builds of the same
   fixture repo produce byte-identical `communities.ipc` (AGENTS.md
   determinism invariant, seeded leiden + deterministic post-processing).
2. One poisoned file never aborts the build's community pass — a malformed
   source file is isolated upstream; the healthy files still cluster.
"""

from __future__ import annotations

from pathlib import Path

from batho.modules.storage.arrow_bundle.bundle import BathoBundle
from batho.orchestrator.build import BuildOptions, run_build

FIXTURE_FILES: dict[str, str] = {
    "auth.py": (
        "def hash_token(t):\n"
        "    return t[::-1]\n"
        "\n"
        "def verify(t):\n"
        "    return hash_token(t) == t\n"
        "\n"
        "def login(t):\n"
        "    return verify(t)\n"
    ),
    "billing.py": (
        "def charge(a):\n"
        "    return a * 2\n"
        "\n"
        "def invoice(a):\n"
        "    return charge(a) + 1\n"
        "\n"
        "def refund(a):\n"
        "    return charge(a) - 1\n"
    ),
    "shared.py": (
        "def log(msg):\n"
        "    return msg\n"
    ),
}

_MINIMAL_YAML = "paths:\n  artifact_dir: .batho/artifact\n"


def _write_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "batho.yaml").write_text(_MINIMAL_YAML, encoding="utf-8")
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _communities_bytes(root: Path) -> bytes:
    db = BathoBundle(root)
    comm_path = db._manager.active_path("communities")
    assert comm_path is not None, "active communities table missing"
    return comm_path.read_bytes()


def test_golden_two_builds_byte_identical_communities_ipc(tmp_path: Path):
    """Two consecutive full builds of the same input ⇒ byte-identical
    communities.ipc — the seeded pipeline's AGENTS.md invariant, verified
    end-to-end through the build orchestrator (not just detect_communities)."""
    root = _write_repo(tmp_path / "repo", FIXTURE_FILES)
    # Pin the clustering contract: this golden tests byte-identical
    # determinism of the clustering pipeline, not the domain tier.
    (root / "batho.yaml").write_text(
        "community_detection:\n  enabled: true\n  domain_grouping: false\n",
        encoding="utf-8",
    )

    res1 = run_build(BuildOptions(root=root))
    assert res1.success, f"first build failed: {res1.warnings}"
    bytes1 = _communities_bytes(root)

    # Wipe the artifact so the second run is a full cold build, not incremental.
    import shutil

    shutil.rmtree(root / ".batho")
    res2 = run_build(BuildOptions(root=root))
    assert res2.success, f"second build failed: {res2.warnings}"
    bytes2 = _communities_bytes(root)

    assert bytes1 == bytes2, (
        "communities.ipc is not byte-identical across two identical builds"
    )

    # Sanity: the golden output is a real partition, not an empty table.
    import pyarrow as pa
    import pyarrow.ipc as ipc

    with ipc.open_file(pa.BufferReader(bytes1)) as reader:
        rows = reader.read_all().to_pylist()
    assert rows, "golden communities.ipc is empty"
    assert all(not r["is_singleton"] for r in rows)


def test_poisoned_file_does_not_abort_community_build(tmp_path: Path):
    """One malformed source file never aborts the scan — the healthy files
    still cluster and communities.ipc is written (per-unit isolation)."""
    files = dict(FIXTURE_FILES)
    files["broken.py"] = "def broken(:\n    pass\n"  # malformed syntax
    root = _write_repo(tmp_path / "repo", files)

    res = run_build(BuildOptions(root=root))
    assert res.success, f"build failed on poisoned file: {res.warnings}"

    db = BathoBundle(root)
    comm_path = db._manager.active_path("communities")
    assert comm_path is not None, "communities table missing after poisoned-file build"

    import pyarrow as pa
    import pyarrow.ipc as ipc

    with pa.memory_map(str(comm_path), "r") as mmap:
        rows = ipc.open_file(mmap).read_all().to_pylist()
    assert rows, "no communities emitted"
    covered = {e for r in rows for e in (r["member_entity_ids"] or [])}
    # the healthy files' functions must still be clustered
    for fn in ("hash_token", "verify", "login", "charge", "invoice", "refund"):
        assert any(fn in e for e in covered), f"{fn} not clustered"
