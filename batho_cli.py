"""batho_cli.py — console-script shim re-exporting the CLI entry point.

Invariant: this file must stay a thin, stable re-export. Editable installs
copy it verbatim into site-packages (hatchling force-include is not
editable-redirected), so any logic living here freezes at install time while
the ``batho`` package keeps evolving — the stale copy then runs against a
newer engine. All bootstrap logic lives in ``batho.cli.main``, which always
resolves to the live package.
"""

from __future__ import annotations

from batho.cli.main import _build_parser, main

__all__ = ["_build_parser", "main"]

if __name__ == "__main__":
    main()
