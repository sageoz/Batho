"""batho_plugin/rule_seam.py — late-bound facade attribute resolution.

Rule modules resolve monkeypatchable entry points through the public
``batho_plugin.rule_engine`` facade at call time so existing callers/tests
that patch facade attributes (``load_effective_rules``, ``_write_cache``,
``_rules_cache_path``, ``_apply_rule_actions``, ``_sdk_core_dir``) keep
observable behavior identical after the decomposition.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

_FACADE_MODULE = "batho_plugin.rule_engine"


def facade_callable(name: str, default: Callable[..., Any]) -> Callable[..., Any]:
    """Return the facade attribute for *name* when present, else *default*."""
    facade = sys.modules.get(_FACADE_MODULE)
    if facade is not None:
        target = getattr(facade, name, None)
        if target is not None:
            return target
    return default
