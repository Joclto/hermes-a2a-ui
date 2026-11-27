"""a2a-console dashboard backend, mounted at ``/api/plugins/a2a-console/``.

The dashboard loads this single file (``import_user_code`` by path, no package
context), so the implementation lives in the sibling ``a2a_console`` package and this
file only puts its own directory on ``sys.path`` and assembles the router. Nothing here
touches Hermes config or credentials; see ``a2a_console/`` and ``docs/architecture.md``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_DASHBOARD_DIR = Path(__file__).resolve().parent
if str(_DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(_DASHBOARD_DIR))

from a2a_console.routes import router  # noqa: E402  (path setup must run first)

__all__ = ["router"]
