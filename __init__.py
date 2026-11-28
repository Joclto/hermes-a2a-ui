"""hermes-a2a-ui — a Hermes plugin that adds a human-facing console for the built-in
A2A (Agent-to-Agent) platform.

The plugin loader imports this package when the plugin is enabled. It declares no
tools, hooks, or commands. The backend lives in ``dashboard/plugin_api.py`` (its
router is mounted at ``/api/plugins/hermes-a2a-ui/`` by the dashboard); the desktop
frontend is delivered by the ``desktop/`` half in a later phase.
"""

from __future__ import annotations

__all__ = ["register"]


def register(ctx) -> None:
    """No-op: this plugin contributes no agent-side tools, hooks, or commands."""
    return None
