"""ARCH-SDK-021 regression: runtime active host is ContextVar-isolated."""

from __future__ import annotations

import contextvars
import threading
from pathlib import Path

from batho_plugin import load_host
from batho_plugin import runtime
from batho_plugin.runtime import get_active_plugin_host, set_active_plugin_host


def test_arch_sdk_021_uses_contextvar_storage() -> None:
    assert isinstance(runtime._active_host, contextvars.ContextVar)


def test_arch_sdk_021_thread_isolation() -> None:
    host = load_host()
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(host)
        seen: list[object] = []

        def _worker() -> None:
            seen.append(get_active_plugin_host())
            set_active_plugin_host("child-host")
            seen.append(get_active_plugin_host())

        thread = threading.Thread(target=_worker)
        thread.start()
        thread.join()
        assert seen == [None, "child-host"]
        assert get_active_plugin_host() is host
    finally:
        set_active_plugin_host(prev)


def test_arch_sdk_021_empty_host_reads_as_absent() -> None:
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(load_host(no_plugins=True))
        assert get_active_plugin_host() is None
    finally:
        set_active_plugin_host(prev)


def test_arch_sdk_021_context_copy_isolation() -> None:
    host = load_host()
    prev = get_active_plugin_host()
    try:
        set_active_plugin_host(host)
        copied = contextvars.copy_context()
        set_active_plugin_host(None)
        assert copied.run(get_active_plugin_host) is host
        assert get_active_plugin_host() is None
    finally:
        set_active_plugin_host(prev)
