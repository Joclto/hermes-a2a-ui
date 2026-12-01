"""Peer-facing endpoints: configured peers, Agent Card fetching/summarizing, and the
lightweight v1.0 card conformance check.

All peer-supplied content (cards, error bodies) is treated as untrusted data and placed
verbatim into JSON fields — never rendered, reinterpreted, or spliced into HTML.
Card fetches never follow redirects (see ``hermes_a2a_ui.peerhttp``): a 3xx surfaces as
the structured "redirected" error kind.
"""

from __future__ import annotations

import json
import logging
import socket
import time
import urllib.error
import urllib.parse
from typing import Any, Optional

from .peerhttp import PeerRedirected
from .safety import known_secrets, mask_json

log = logging.getLogger(__name__)

# Serial probing budget for ``GET /peers?probe=1`` (seconds).
PROBE_BUDGET_DEFAULT = 15.0
# One-off card fetch timeout cap for panel actions (peers may configure their own, larger).
_CARD_TIMEOUT_CAP = 30


def probe_budget() -> float:
    import os

    try:
        return max(1.0, float(os.getenv("HERMES_A2A_UI_PROBE_BUDGET", "") or PROBE_BUDGET_DEFAULT))
    except (TypeError, ValueError):
        return PROBE_BUDGET_DEFAULT


def configured_peer_entries() -> dict[str, dict]:
    """``a2a_agents`` from config, via this plugin's own reader over
    ``hermes_cli.config`` (never parsed twice, never mutated)."""
    from . import peerwire

    entries = peerwire.configured_peers() or {}
    return entries if isinstance(entries, dict) else {}


def peer_label_for_url(url: str) -> str:
    """A stable, token-free label for a URL-called peer (used in audit/persist records)."""
    try:
        parsed = urllib.parse.urlsplit(url or "")
        host = parsed.hostname or "unknown-host"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{host}{port}"
    except ValueError:
        return "unknown-target"


def is_temporary(peer: dict) -> bool:
    """True for operator-entered URL targets (``resolve_peer_ref``'s url form).

    Since 0.2.2 this no longer selects a different HTTP path — every outbound request in
    the plugin is no-redirect and URL targets simply never carry credentials. The flag
    only marks where the peer came from."""
    return str(peer.get("source") or "") == "url"


def resolve_peer_ref(peer_ref: str) -> dict:
    """Name -> configured peer dict (this plugin's own resolver over ``hermes_cli.config``,
    same semantics as the built-in one); URL -> a token-less peer.

    Raises :class:`PluginUnavailable` if Hermes config is unreadable and ``KeyError``
    for an unknown peer name; both are the caller's business.
    """
    from . import peerwire
    from .safety import UrlPolicyError, guard_temporary_url

    ref = (peer_ref or "").strip()
    if not ref:
        raise KeyError("peer")
    if ref.startswith(("http://", "https://")):
        guard_temporary_url(ref)
        return {"url": ref, "auth": {}, "timeout": 120, "capabilities": [], "source": "url"}
    if "://" in ref:
        # Any other absolute scheme is a URL the policy forbids, not a peer name.
        guard_temporary_url(ref)
    peer = peerwire.resolve_peer(ref)
    if not peer or not peer.get("url"):
        raise KeyError(ref)
    peer = dict(peer)
    peer["source"] = "config"
    return peer


def error_kind(exc: Exception) -> tuple[str, str]:
    """(kind, token-free message) for a failed peer contact."""
    if isinstance(exc, PeerRedirected):
        return "redirected", exc.message()
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        if code in (401, 403):
            return "auth", f"HTTP {code} — the peer rejected our credentials"
        if code == 429:
            return "rate_limited", "HTTP 429 — rate limited by the peer"
        return "http", f"HTTP {code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason or "").lower():
            return "timeout", "request timed out"
        return "network", f"connection failed ({exc.__class__.__name__})"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout", "request timed out"
    from .safety import UrlPolicyError

    if isinstance(exc, UrlPolicyError):
        return "policy_refused", exc.detail
    if isinstance(exc, ValueError):  # covers json.JSONDecodeError and the built-in peer-error ValueError
        return "bad_response", f"peer returned an error or unreadable response ({exc.__class__.__name__})"
    return "error", exc.__class__.__name__


def fetch_card(url: str, headers: dict, timeout: float) -> dict:
    """Agent Card via this plugin's fetcher (v1.0 path with the v0.2 alias fallback, the
    same paths as the built-in fetcher). Redirects are never followed — the same
    no-redirect discipline as every other outbound request in this plugin."""
    capped = max(1, min(int(timeout), _CARD_TIMEOUT_CAP))
    from . import peerwire

    return peerwire.fetch_card(url, headers or {}, capped)


def card_summary(url: str, card: Any) -> dict:
    """Human-readable summary of a (possibly malformed) card. Peer data passes through
    verbatim into JSON fields."""
    if not isinstance(card, dict):
        return {"available": False}
    interfaces = [
        {
            "protocol_binding": iface.get("protocolBinding"),
            "url": iface.get("url"),
            "protocol_version": iface.get("protocolVersion"),
        }
        for iface in card.get("supportedInterfaces", []) or []
        if isinstance(iface, dict)
    ]
    capabilities = card.get("capabilities", {}) or {}
    skills = card.get("skills", []) or []
    return {
        "available": True,
        "name": card.get("name"),
        "description": card.get("description"),
        "protocol_version": protocol_version_of(card),
        "interfaces": interfaces,
        "rpc_url": rpc_url_for(url, card),
        "streaming": bool(capabilities.get("streaming")),
        "push_notifications": bool(capabilities.get("pushNotifications")),
        "auth_declared": bool(card.get("security")),
        "skill_count": len(skills) if isinstance(skills, list) else 0,
        "skills": [s.get("name", s.get("id", "?")) for s in skills[:20]] if isinstance(skills, list) else [],
    }


def _interface_protocol_versions(card: Any, *, jsonrpc_only: bool) -> list[str]:
    """Ordered distinct protocolVersion values declared on supportedInterfaces entries."""
    versions: list[str] = []
    if not isinstance(card, dict):
        return versions
    for iface in card.get("supportedInterfaces") or []:
        if not isinstance(iface, dict):
            continue
        if jsonrpc_only and iface.get("protocolBinding") != "JSONRPC":
            continue
        value = str(iface.get("protocolVersion") or "").strip()
        if value and value not in versions:
            versions.append(value)
    return versions


def protocol_version_of(card: Any) -> "str | list[str] | None":
    """The card's protocol version, per the v1.0 layout real peers use: the top-level
    ``protocolVersion`` wins; otherwise the JSONRPC interfaces' ``protocolVersion``
    (all distinct values as a list when they disagree); ``None`` when declared nowhere."""
    if not isinstance(card, dict):
        return None
    top = str(card.get("protocolVersion") or "").strip()
    if top:
        return top
    versions = _interface_protocol_versions(card, jsonrpc_only=True)
    if not versions:
        return None
    return versions[0] if len(versions) == 1 else list(versions)


def rpc_url_for(base_url: str, card: Any) -> str:
    """JSONRPC interface address (card interface > card url > base), the built-in
    selector's rule implemented in :mod:`hermes_a2a_ui.peerwire`."""
    try:
        from . import peerwire

        return peerwire.rpc_url(base_url, card)
    except Exception:
        return (base_url or "").rstrip("/")


def card_findings(card: Any) -> list[dict]:
    """Lightweight v1.0 conformance conclusions (not a full validator). Severity is
    ``error`` / ``warning`` / ``info``; ``info`` marks honest observations that are not
    defects (e.g. a version declared only on the interfaces)."""
    findings: list[dict] = []

    def add(code: str, severity: str, message: str) -> None:
        findings.append({"code": code, "severity": severity, "message": message})

    if not isinstance(card, dict):
        add("card-not-an-object", "error", "card is not a JSON object")
        return findings
    if not str(card.get("name") or "").strip():
        add("name-missing", "error", "v1.0 requires a non-empty name")
    if not str(card.get("description") or "").strip():
        add("description-missing", "warning", "v1.0 expects a description")
    version = str(card.get("protocolVersion") or "").strip()
    if version:
        if version not in ("1.0", "1.0.0"):
            add("protocol-version", "warning", f"protocolVersion {version!r} is not 1.0")
    elif interface_versions := _interface_protocol_versions(card, jsonrpc_only=False):
        # v1.0 peers may declare the version only on supportedInterfaces — legal, so this
        # stays informational; it is a warning only when nowhere on the card names one.
        add("protocol-version-interface-only", "info",
            "protocolVersion declared only on supportedInterfaces ("
            + ", ".join(interface_versions) + ") — valid v1.0 layout")
    else:
        add("protocol-version-missing", "warning", "no protocolVersion on the card (pre-1.0 style)")
    interfaces = card.get("supportedInterfaces")
    if not isinstance(interfaces, list) or not interfaces:
        add("interfaces-missing", "warning",
            "no supportedInterfaces array — JSONRPC clients will fall back to the card url")
    else:
        jsonrpc = [i for i in interfaces if isinstance(i, dict) and i.get("protocolBinding") == "JSONRPC"]
        if not jsonrpc:
            add("no-jsonrpc-interface", "warning", "no interface declares protocolBinding JSONRPC")
        for iface in interfaces:
            if isinstance(iface, dict) and iface.get("protocolBinding") == "JSONRPC":
                url_value = str(iface.get("url") or "")
                scheme = urllib.parse.urlsplit(url_value).scheme.lower()
                if scheme not in ("http", "https"):
                    add("interface-url", "warning",
                        "JSONRPC interface url is not an http(s) URL")
                break
    top_url = str(card.get("url") or "")
    if top_url:
        scheme = urllib.parse.urlsplit(top_url).scheme.lower()
        if scheme not in ("http", "https"):
            add("url-scheme", "warning", "card url is not an http(s) URL")
    skills = card.get("skills")
    if skills is not None and not isinstance(skills, list):
        add("skills-type", "warning", "skills is not an array")
    capabilities = card.get("capabilities")
    if capabilities is not None and not isinstance(capabilities, dict):
        add("capabilities-type", "warning", "capabilities is not an object")
    return findings


def peer_probe(name: str, entry: dict, remaining_seconds: float) -> dict:
    """One peer probe: card fetch with the peer's own credentials, bounded by the budget."""
    try:
        from . import peerwire

        headers_dict = peerwire.auth_header(entry.get("auth") or {})
    except Exception:
        headers_dict = {}  # probe without credentials rather than fail the listing
    url = str(entry.get("url") or "")
    timeout = max(1, min(int(entry.get("timeout") or 30), _CARD_TIMEOUT_CAP, max(1.0, remaining_seconds)))
    started = time.time()
    out: dict[str, Any] = {"name": name, "url": url, "reachable": False, "latency_ms": None}
    try:
        card = fetch_card(url, headers_dict, timeout)
        out["reachable"] = True
        out["latency_ms"] = round((time.time() - started) * 1000, 1)
        out["protocol"] = protocol_version_of(card)
        out["agent_name"] = card.get("name") if isinstance(card, dict) else None
        out["findings"] = card_findings(card)
    except Exception as exc:  # noqa: BLE001 - any failure is a probe result, not a crash
        kind, message = error_kind(exc)
        out["error"] = {"kind": kind, "message": message}
    # Peer-supplied values are masked before serving — a card may echo the Authorization
    # header the probe sent into any of its fields (same rule as the card endpoints).
    # Our own fields (name/url/latency/booleans) pass through the mask unchanged.
    return mask_json(out, known_secrets())


def list_peers(probe: bool) -> dict:
    entries = configured_peer_entries()
    peers: list[dict] = []
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        auth = entry.get("auth") or {}
        peers.append({
            "name": name,
            "url": entry.get("url", ""),
            "auth_type": auth.get("type") if isinstance(auth, dict) else None,
            "auth_configured": bool(isinstance(auth, dict) and auth.get("token")),
            "timeout": entry.get("timeout"),
            "capabilities": entry.get("capabilities", []) or [],
        })
    payload: dict[str, Any] = {"available": True, "count": len(peers), "peers": peers}
    if not probe:
        return payload
    deadline = time.time() + probe_budget()
    probed = []
    for peer in peers:  # serial by design; the budget bounds the whole sweep
        if time.time() >= deadline:
            probed.append({"name": peer["name"], "reachable": False,
                           "error": {"kind": "budget_exhausted", "message": "probe budget exhausted"}})
            continue
        entry = entries.get(peer["name"]) or {}
        probed.append(peer_probe(peer["name"], entry, deadline - time.time()))
    payload["probes"] = probed
    return payload
