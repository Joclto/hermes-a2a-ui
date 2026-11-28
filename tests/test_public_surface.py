"""Catalog-rule-9 source scan: the dashboard Python sources must not import or touch
Hermes private surfaces, and all attribute access on the built-in platform modules must
use public (non-underscore) names.

The test directory is exempt from the rule itself — these scans guard the shipped
``dashboard/`` tree the reviewer reads.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"

FORBIDDEN_SUBSTRINGS = [
    "gateway.run",
    "_gateway_runner_ref",
    "hermes_cli.profiles",
    "agent.proxy_bypass",
    "_security_context",
    "_authorization_adapter",
]

_PRIVATE_ATTR_RE = re.compile(r"""a2a_attr\(\s*\w+\s*,\s*['"](_[^'"]*)['"]""")


def dashboard_python_sources():
    return sorted(DASHBOARD.rglob("*.py"))


def test_no_private_core_imports():
    """The exact names the validator warned about (and their object-attribute cousins)."""
    for path in dashboard_python_sources():
        text = path.read_text(encoding="utf-8")
        for needle in FORBIDDEN_SUBSTRINGS:
            assert needle not in text, f"{path.name}: forbidden private surface {needle!r}"


def test_a2a_attr_never_requests_private_names():
    for path in dashboard_python_sources():
        text = path.read_text(encoding="utf-8")
        assert not _PRIVATE_ATTR_RE.search(text), \
            f"{path.name}: a2a_attr must only fetch public (non-underscore) names"


def test_no_underscore_attribute_access_on_builtin_module_objects():
    """Attribute reads like ``tools._x`` on the built-in module objects (any local name
    bound from ``a2a_module``) stay public; this is the check the validator cannot do."""
    offenders = []
    for path in dashboard_python_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
                offenders.append(f"{path.name}:{node.lineno} .{node.attr}")
    # Leading-underscore attributes on this plugin's OWN objects are fine (state.py's
    # registry internals, ExchangeRecord internals) — allowlisted by name.
    allowed = {"_lock", "_items", "_trim_locked", "_headers", "_rpc_url", "_remote_task_id",
               "_card", "_no_redirect", "_started", "_served_artifacts", "_plugin_id",
               "_subs", "_offer"}
    bad = [item for item in offenders if item.split(" .")[-1] not in allowed]
    assert not bad, f"private attribute access on foreign objects: {bad}"


def test_peerwire_covers_every_removed_private_helper():
    """The helpers the task ordered re-implemented exist in peerwire with public names."""
    sys.path.insert(0, str(DASHBOARD))
    try:
        from hermes_a2a_ui import peerwire
    finally:
        sys.path.remove(str(DASHBOARD))
    for name in ("load_config", "configured_peers", "peer_from_entry", "resolve_peer",
                 "auth_header", "http_json", "http_get_json", "http_post_json",
                 "fetch_card", "select_jsonrpc_interface", "rpc_url"):
        assert callable(getattr(peerwire, name, None)), f"peerwire.{name} missing"
