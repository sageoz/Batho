"""ARCH-ORCH-007 ordering regression tests.

The precompiled-blob scratch loop and file-tracking record order must be
canonical regardless of worker completion order.
"""

from __future__ import annotations

import multiprocessing
import shutil
from pathlib import Path
from types import SimpleNamespace

from batho.orchestrator.build import BuildOptions, _build_file_tracking, run_build


class _ControlledPool:
    def __init__(self, *, order: str, **_kwargs) -> None:
        self._order = order

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def imap_unordered(self, func, work_items, chunksize: int = 1):
        items = list(work_items)
        if self._order == "reversed":
            items.reverse()
        for item in items:
            yield func(item)


def _run_with_order(tmp_path: Path, order: str, monkeypatch) -> list[str]:
    import batho.modules.storage.arrow_bundle.helpers as helpers

    root = tmp_path / order
    root.mkdir()
    for name, text in {
        "a.py": "def fa():\n    return 1\n",
        "m.py": "def fm():\n    return 2\n",
        "z.py": "def fz():\n    return 3\n",
    }.items():
        (root / name).write_text(text, encoding="utf-8")

    calls: list[str] = []
    real_accumulate = helpers.accumulate_scratch_rows

    def _spy(**kwargs):
        calls.append(kwargs["file_path"])
        return real_accumulate(**kwargs)

    def _fake_get_context(method=None):
        return SimpleNamespace(
            Pool=lambda **kwargs: _ControlledPool(order=order, **kwargs)
        )

    with monkeypatch.context() as scoped:
        scoped.setattr(multiprocessing, "get_context", _fake_get_context)
        scoped.setattr(helpers, "accumulate_scratch_rows", _spy)
        result = run_build(
            BuildOptions(root=root.resolve(), force_full=True, no_progress=True)
        )
    assert result.success, result.warnings
    return calls


def test_arch_orch_007_precompiled_scratch_order_is_canonical(
    tmp_path: Path, monkeypatch
) -> None:
    normal = _run_with_order(tmp_path, "normal", monkeypatch)
    reversed_order = _run_with_order(tmp_path, "reversed", monkeypatch)
    assert normal == reversed_order == ["a.py", "m.py", "z.py"]


def test_arch_orch_007_file_tracking_records_sorted(tmp_path: Path) -> None:
    for name in ("z.py", "a.py", "m.py"):
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    indexer = SimpleNamespace(
        get_precompiled_hashes=lambda: {
            str(tmp_path / "z.py"): "hz",
            str(tmp_path / "a.py"): "ha",
            str(tmp_path / "m.py"): "hm",
        },
        get_indexed_files=lambda: [
            str(tmp_path / "z.py"),
            str(tmp_path / "a.py"),
            str(tmp_path / "m.py"),
        ],
        get_unindexed_files=lambda: [],
    )
    graph = SimpleNamespace(entities={})
    records = _build_file_tracking(graph, tmp_path, indexer)
    assert [record["file_path"] for record in records] == ["a.py", "m.py", "z.py"]
