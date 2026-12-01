"""Local re-implementations of the built-in A2A platform plugin's private client helpers.

Catalog rule 9 allows reuse of the built-in plugin's public names only; the peer-wire
helpers below (``_load_config`` ... ``_reply_text_from_result`` in
``plugins/platforms/a2a/tools.py``) are private, so this module carries its own copies.
The semantics mirror the built-in source step for step; ``tests/test_peerwire_parity.py``
diffs every function against the built-in original when that import is possible.

Configured peers keep the built-in modules for everything public (redaction, audit,
persistence, reply extraction over ``protocol.*``); only the private plumbing
is re-implemented here.

Intentional deviation from the built-in helpers (0.2.2, official catalog review): the
HTTP functions here (``http_json`` and everything built on it) deliberately do NOT
follow redirects like the built-in default opener. The built-in ``urlopen`` forwards the
Authorization header to whatever host a 3xx names; since the configured token may ride
on these requests, every outbound call in this plugin — configured peers included —
runs through ``hermes_a2a_ui.peerhttp``'s no-redirect opener instead, and a 3xx
surfaces as the structured ``PeerRedirected`` result (never a second request).
``tests/test_peerwire_parity.py`` records this as the one known wire-behavior
difference; the request shape (headers, body, A2A-Version) is unchanged.
"""

from __future__ import annotations

import json
import logging
import urllib.error
from typing import Any, Optional

from . import peerhttp

log = logging.getLogger(__name__)

# Same default as the built-in tools' ``_DEFAULT_TIMEOUT``.
DEFAULT_TIMEOUT = 120
PROTOCOL_VERSION = "1.0"


def load_config() -> dict:
    """Read-only view of config.yaml (the built-in tools module keeps a private twin)."""
    from hermes_cli.config import load_config_readonly

    return load_config_readonly() or {}


def configured_peers() -> dict:
    """``a2a_agents`` from config (the built-in tools module keeps a private twin)."""
    return load_config().get("a2a_agents") or {}


def peer_from_entry(entry: dict, **extra: Any) -> dict:
    """Config entry -> peer dict (the built-in tools module keeps a private twin)."""
    return {"url": entry.get("url", ""), "auth": entry.get("auth", {}) or {},
            "timeout": int(entry.get("timeout", DEFAULT_TIMEOUT)), **extra}


def resolve_peer(agent: str) -> Optional[dict]:
    """Peer name -> {url, auth, timeout, capabilities, tenant}, or treat ``agent`` as a
    URL (the built-in tools module keeps a private twin)."""
    if agent.startswith(("http://", "https://")):
        return {"url": agent, "auth": {}, "timeout": DEFAULT_TIMEOUT, "capabilities": []}
    entry = configured_peers().get(agent)
    if not entry:
        return None
    return peer_from_entry(entry, capabilities=entry.get("capabilities", []) or [],
                           tenant=entry.get("tenant", ""))


def auth_header(auth: dict) -> dict:
    """Bearer header for a peer's ``auth`` block (the built-in tools module keeps a private twin)."""
    return {"Authorization": f"Bearer {auth['token']}"} if auth and auth.get("type") == "bearer" and auth.get("token") else {}


def http_json(url: str, headers: dict, timeout: int, method: str, data: Optional[bytes] = None) -> dict:
    """Wire twin of the built-in ``_http_json`` with one intentional deviation: redirects
    are never followed (see the module docstring) — a 3xx raises ``PeerRedirected``."""
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with peerhttp.open_no_redirect(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_get_json(url: str, headers: dict, timeout: int) -> dict:
    return http_json(url, headers, timeout, "GET")


def protocol_version() -> str:
    """``A2A-Version`` for requests: the bundled platform's public ``protocol.PROTOCOL_VERSION``, or
    the v1.0 literal only when that module cannot be imported (same source as the built-in
    helper, so the header can never drift from what the built-in tools send)."""
    try:
        from . import a2a_module

        return str(a2a_module("protocol").PROTOCOL_VERSION)
    except Exception:
        return PROTOCOL_VERSION


def http_post_json(url: str, body: dict, headers: dict, timeout: int) -> dict:
    hdrs = {"Content-Type": "application/json", "A2A-Version": protocol_version(), **headers}
    return http_json(url, hdrs, timeout, "POST", json.dumps(body).encode("utf-8"))


def fetch_card(base_url: str, headers: dict, timeout: int) -> dict:
    """GET the v1.0 agent-card.json; on 404 fall back to the v0.2 agent.json alias
    (the built-in tools module keeps a private twin; redirects refused — module deviation)."""
    base = base_url.rstrip("/")
    try:
        return http_get_json(base + "/.well-known/agent-card.json", headers, timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    return http_get_json(base + "/.well-known/agent.json", headers, timeout)


def select_jsonrpc_interface(card: Optional[dict]) -> Optional[dict]:
    """The card's JSONRPC interface, or None (the built-in tools module keeps a private twin)."""
    if isinstance(card, dict):
        for iface in card.get("supportedInterfaces", []) or []:
            if isinstance(iface, dict) and iface.get("protocolBinding") == "JSONRPC" and iface.get("url"):
                return iface
    return None


def rpc_url(base_url: str, card: Optional[dict]) -> str:
    """Card's JSONRPC interface > card's legacy top-level url > base
    (the built-in tools module keeps a private twin)."""
    if iface := select_jsonrpc_interface(card):
        return str(iface["url"])
    if isinstance(card, dict) and isinstance(card.get("url"), str) and card["url"]:
        return card["url"]
    return base_url.rstrip("/")
