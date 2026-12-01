"""Backend implementation package for the hermes-a2a-ui dashboard plugin.

The plugin's router is assembled in ``routes.py``; ``plugin_api.py`` (the file the
dashboard actually imports) only exposes that router. All access to the built-in
``plugins.platforms.a2a`` code is lazy and centralized here, so every endpoint can
degrade to ``{"available": false, "reason": ...}`` instead of a 500 when the
platform plugin (or one of its functions) is missing. Only the platform plugin's
public (non-underscore) names are touched; the private peer-wire helpers it does not
expose are re-implemented in ``peerwire.py`` (catalog rule 9).
"""

from __future__ import annotations

import importlib

PLUGIN_ID = "hermes-a2a-ui"
PLUGIN_VERSION = "0.2.2"

# Where the built-in A2A platform plugin lives inside a Hermes checkout/install.
A2A_PLUGIN_PACKAGE = "plugins.platforms.a2a"


class PluginUnavailable(Exception):
    """The built-in A2A platform plugin (or one of its functions) is unavailable.

    Carries a token-free, human-readable reason; endpoints render it as
    ``{"available": false, "reason": ...}``.
    """

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def a2a_module(short_name: str):
    """Lazily import one built-in A2A platform submodule (``tools``/``protocol``/``security``).

    Imports stay inside functions across this package: importing this plugin must
    never import the platform plugin, and a missing one degrades instead of
    breaking the mount.
    """
    try:
        return importlib.import_module(f"{A2A_PLUGIN_PACKAGE}.{short_name}")
    except (ImportError, AttributeError) as exc:
        raise PluginUnavailable(
            f"built-in A2A platform plugin is not importable ({A2A_PLUGIN_PACKAGE}.{short_name}: "
            f"{exc.__class__.__name__})"
        ) from exc


def a2a_attr(module, attr_name: str):
    """Fetch a function/object from a built-in A2A module, degrading if it moved or vanished."""
    try:
        value = getattr(module, attr_name)
    except AttributeError as exc:
        raise PluginUnavailable(
            f"built-in A2A platform plugin is missing {module.__name__}.{attr_name}"
        ) from exc
    if value is None:
        raise PluginUnavailable(
            f"built-in A2A platform plugin is missing {module.__name__}.{attr_name}"
        )
    return value
