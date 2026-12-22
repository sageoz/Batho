"""tests/determinism/_build_ordered.py — real build with controlled extraction completion order.

Not collected by pytest. Installs a test-controlled multiprocessing pool whose
``imap_unordered`` yields completed work items either in discovery order
(``--order normal``) or reversed completion order (``--order reversed``), then
executes the real ``run_build`` orchestrator. Used by the ARCH-GRAPH-015 /
ARCH-XCUT-001 determinism probe to prove whether extraction completion order
leaks into persisted artifact bytes.
"""

from __future__ import annotations

import argparse
import multiprocessing
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _ControlledPool:
    def __init__(
        self,
        *,
        order: str,
        processes: int | None = None,
        initializer: object | None = None,
        initargs: tuple = (),
        **_: object,
    ) -> None:
        self._order = order
        self._initializer = initializer
        self._initargs = initargs

    def __enter__(self) -> "_ControlledPool":
        if callable(self._initializer):
            self._initializer(*self._initargs)
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def imap_unordered(self, func, work_items, chunksize: int = 1):
        items = list(work_items)
        if self._order == "reversed":
            items.reverse()
        elif self._order == "rotated":
            items = items[1:] + items[:1]
        for item in items:
            yield func(item)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument(
        "--order",
        choices=("normal", "reversed", "rotated"),
        default="normal",
    )
    args = parser.parse_args(argv)

    def _fake_get_context(method: str | None = None):
        return SimpleNamespace(
            Pool=lambda **kwargs: _ControlledPool(order=args.order, **kwargs)
        )

    multiprocessing.get_context = _fake_get_context  # type: ignore[assignment]

    from batho.orchestrator.build import BuildOptions, run_build

    result = run_build(
        BuildOptions(root=args.root.resolve(), force_full=True, no_progress=True)
    )
    if not result.success:
        print("build failed:", result.warnings, file=sys.stderr)
        return 1
    print(
        f"ordered build ok: order={args.order} files={result.file_count} "
        f"entities={result.entity_count}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
