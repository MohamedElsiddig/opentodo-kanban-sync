"""Hermes plugin: opentodo-kanban-sync.

Registers kanban observer hooks that mirror Hermes kanban cards into the
OpenTodo Agents workspace board. All work happens in ``sync.py``; every hook
is a no-op when disabled or when the OpenTodo token is missing, and nothing
ever raises back into Hermes kanban code.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
if __package__:
    # Loaded by Hermes as a package (hermes_plugins.opentodo_kanban_sync).
    # A relative submodule import is evicted on plugin reload; a bare
    # top-level ``import sync`` would leave stale code cached in sys.modules
    # and keep an old version running after a reload.
    from . import sync as _sync  # noqa: E402
else:
    if str(_PLUGIN_DIR) not in sys.path:
        sys.path.insert(0, str(_PLUGIN_DIR))
    import sync as _sync  # noqa: E402


def _load_settings(ctx) -> dict:
    cfg = _sync.load_defaults(_PLUGIN_DIR)
    if ctx is not None:
        for key in list(cfg):
            try:
                value = ctx.get_config(key, default=None)
            except Exception:
                value = None
            if value is not None:
                cfg[key] = value
    return _sync.normalize_config(cfg)


def register(ctx) -> None:
    try:
        _sync._CTX_CONFIG = _load_settings(ctx)
    except Exception:
        _sync._CTX_CONFIG = _sync.load_defaults(_PLUGIN_DIR)
    ctx.register_hook("on_kanban_dispatch_tick", _sync.handle_dispatch_tick)
    ctx.register_hook("kanban_task_claimed", _sync.handle_claimed)
    ctx.register_hook("kanban_task_completed", _sync.handle_completed)
    ctx.register_hook("kanban_task_blocked", _sync.handle_blocked)
    ctx.register_hook("on_kanban_task_updated", _sync.handle_task_updated)
