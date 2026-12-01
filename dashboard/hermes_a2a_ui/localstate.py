"""Local (inbound) state for the console: platform status, our own Agent Card,
persisted conversations, and the audit log tail.

Connection truth comes only from public sources: the ``gateway.status`` runtime record
(``gateway_state.json``, read through :func:`gateway.status.read_runtime_status`) for
adapter connectivity, and ``A2ASecurityContext.capture()`` from the built-in platform
plugin for token booleans. The panel never reaches into Hermes internals — no running
adapter object is resolved, so the live inbound task store has no public access path
and its endpoints honestly report ``available: false`` (they never fabricate tasks).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
from pathlib import Path
from typing import Any, Optional

from . import exchange
from . import peerhttp
from .peerhttp import PeerRedirected

log = logging.getLogger(__name__)

_INBOUND_PORT_DEFAULT = 9900
_AUDIT_FILE = "a2a_audit.jsonl"
_AUDIT_DEFAULT_LIMIT = 200
_AUDIT_MAX_LIMIT = 1000
_AUDIT_CHUNK = 65536
CONVERSATIONS_DIR = "a2a_conversations"
CARD_FETCH_TIMEOUT = 10.0
PLATFORM_KEY = "a2a"

# The reason strings for the removed live inbound task endpoints (shared by the
# routes and the desktop tab).
LOCAL_TASKS_UNAVAILABLE_REASON = (
    "the live inbound task store has no public plugin access path: the panel reads "
    "connection state from the gateway runtime status record instead of the running "
    "adapter object, and tasks are isolated per caller identity over the A2A protocol, "
    "so a shared token sees only its own tasks"
)


def plugin_available() -> tuple[bool, str]:
    """(available, reason) for the built-in A2A platform plugin in this process."""
    from . import A2A_PLUGIN_PACKAGE
    from . import a2a_module, PluginUnavailable

    try:
        a2a_module("tools")
        return True, ""
    except PluginUnavailable as exc:
        return False, exc.detail


# --- Runtime status (public ``gateway.status``) ---------------------------------------------

def _platform_entry_from_runtime(runtime: Optional[dict]) -> Optional[dict]:
    """The ``a2a`` entry of the runtime status record, this profile's view.

    A standalone gateway writes bare keys (``a2a``) into its own
    ``gateway_state.json``; under multiplexing the record carries
    ``<profile>:a2a`` keys, which :func:`gateway.status.profile_platforms_from_multiplexer`
    re-keys to bare platform names for the profile this process serves.
    """
    if not isinstance(runtime, dict):
        return None
    try:
        from gateway.status import profile_name_for_home, profile_platforms_from_multiplexer
    except Exception:
        return None
    profile = profile_name_for_home(_hermes_home())
    if not profile:
        return None
    platforms = profile_platforms_from_multiplexer(runtime, profile)
    entry = platforms.get(PLATFORM_KEY)
    return entry if isinstance(entry, dict) else None


def adapter_connection() -> dict:
    """Connection truth for the A2A inbound platform from the runtime status record.

    Never guesses: ``adapter_connected`` is True only when a live (non-stale) record
    says ``state == "connected"``; ``adapter_state_source`` explains what answered —
    ``runtime_status`` / ``stale`` (record present but expired) / ``missing`` (no
    record, no ``a2a`` entry, or ``gateway.status`` unavailable).
    """
    payload: dict[str, Any] = {"adapter_connected": None, "adapter_state_source": "missing"}
    try:
        from gateway.status import read_runtime_status, runtime_status_is_stale
    except Exception:
        return payload
    try:
        runtime = read_runtime_status()
    except Exception:
        return payload
    if not isinstance(runtime, dict):
        return payload
    entry = _platform_entry_from_runtime(runtime)
    if entry is None:
        return payload
    if runtime_status_is_stale(runtime):
        return {"adapter_connected": None, "adapter_state_source": "stale"}
    return {"adapter_connected": entry.get("state") == "connected",
            "adapter_state_source": "runtime_status"}


# --- Security context / config (public surfaces only) ----------------------------------------

def security_context():
    """The built-in platform's ``A2ASecurityContext.capture()`` (token booleans only ever
    leave this module; values are read for masking and never placed on a payload)."""
    from . import a2a_attr, a2a_module

    security = a2a_module("security")
    context_cls = a2a_attr(security, "A2ASecurityContext")
    return context_cls.capture()


def _scoped_secret(name: str, default: str = "") -> str:
    try:
        from gateway.platforms._shared import get_scoped_secret

        return str(get_scoped_secret(name, default) or "")
    except Exception:
        return os.getenv(name, default) or ""


def _config() -> dict:
    try:
        from .peerwire import load_config

        return load_config() or {}
    except Exception:
        return {}


def inbound_port_with_source() -> tuple[Optional[int], Optional[str]]:
    """``(port, source)`` resolved in the same order the built-in adapter binds its
    listener (``plugins/platforms/a2a/adapter.py``): ``A2A_PORT`` (scoped env), then
    ``platforms.a2a.extra.port`` from config, then the adapter default. ``source`` is
    ``env`` / ``config`` / ``default`` so the UI can label where the port came from;
    ``(None, None)`` when the platform is not enabled."""
    if not platform_enabled():
        return None, None
    raw = _scoped_secret("A2A_PORT").strip()
    if raw.isdigit():
        return int(raw), "env"
    extra = ((_config().get("platforms") or {}).get("a2a") or {}).get("extra") or {}
    port = extra.get("port") if isinstance(extra, dict) else None
    if port:
        try:
            return int(port), "config"
        except (TypeError, ValueError):
            pass  # a garbage port must not shadow the adapter default
    return _INBOUND_PORT_DEFAULT, "default"


def inbound_port() -> Optional[int]:
    return inbound_port_with_source()[0]


def platform_enabled() -> bool:
    extra = ((_config().get("platforms") or {}).get("a2a") or {})
    if isinstance(extra, dict) and extra.get("enabled"):
        return True
    return bool(_scoped_secret("A2A_PORT").strip())


def _agent_name() -> Optional[str]:
    """The card name the built-in adapter serves (same semantics, re-implemented
    locally): the scoped ``A2A_AGENT_NAME``, else ``hermes-<hostname>``.
    ``None`` when neither is resolvable."""
    name = _scoped_secret("A2A_AGENT_NAME").strip()
    if name:
        return name
    try:
        import socket

        hostname = socket.gethostname()
        if hostname:
            return f"hermes-{hostname}"
    except Exception:
        pass
    return None


def _bind_host() -> Optional[str]:
    """The bind host the built-in adapter resolves: ``A2A_HOST`` scoped, passed through
    ``A2ASecurityContext.resolve_bind_host`` (which refuses to widen without a usable
    token). ``None`` when the security context is unavailable."""
    try:
        return str(security_context().resolve_bind_host() or "").strip() or None
    except Exception:
        return None


def status_payload(plugin_version: str) -> dict:
    """GET /status — booleans and counts only; token values are never read onto the payload."""
    from . import a2a_module, PluginUnavailable
    from . import state

    available, unavailable_reason = plugin_available()
    payload: dict[str, Any] = {
        "available": bool(available),
        "reason": unavailable_reason,
        "platform_plugin_available": bool(available),
        "plugin_version": plugin_version,
        "adapter_connected": None,
        "adapter_state_source": "missing",
        "port": None,
        "port_source": None,
    }
    if not available:
        return payload
    try:
        sec = security_context()
    except PluginUnavailable as exc:
        payload["available"] = False
        payload["reason"] = exc.detail
        return payload
    except Exception:
        # Fail closed like any other missing public surface: degrade, never guess.
        payload["bind_host"] = None
        payload["bind_scope"] = "unknown"
        payload.update(adapter_connection())
        return payload
    bind_scope = "loopback"
    try:
        bind_scope = "widened" if not sec.is_loopback_bind() else "loopback"
    except Exception:
        bind_scope = "loopback" if sec.localhost_only() else "unknown"
    port, port_source = inbound_port_with_source()
    payload.update({
        "platform_enabled": platform_enabled(),
        "port": port,
        "port_source": port_source,
        "bind_scope": bind_scope,
        "card_name": _agent_name(),
        "token_configured": bool(sec.bearer_token or sec.peer_tokens or sec.unusable_peer_tokens),
        "peer_token_count": len(sec.peer_tokens),
        "shared_token_configured": bool(sec.bearer_token),
        "unusable_peer_tokens": bool(sec.unusable_peer_tokens),
        "trusted_peer_count": len(sec.trusted_peers),
        "allow_all": bool(sec.allow_all_users),
        "task_store": {"available": False, "reason": LOCAL_TASKS_UNAVAILABLE_REASON},
        "metrics": _metrics_snapshot(),
        "console": {
            "exchanges_in_memory": state.exchanges.terminal_count(),
            "traffic_records": len(state.traffic),
        },
        "bind_host": _bind_host(),
    })
    payload.update(adapter_connection())
    return payload


def _metrics_snapshot() -> dict:
    try:
        from . import a2a_attr, a2a_module

        protocol = a2a_module("protocol")
        return dict(a2a_attr(protocol, "metrics").snapshot())
    except Exception:
        return {}


def local_card() -> dict:
    """GET /card — our own inbound Agent Card, fetched over the loopback listener."""
    from . import a2a_module, PluginUnavailable

    available, unavailable_reason = plugin_available()
    if not available:
        return {"available": False, "reason": unavailable_reason, "platform_enabled": False}
    if not platform_enabled():
        return {"available": False, "platform_enabled": False,
                "reason": "the a2a inbound platform is not enabled"}
    port = inbound_port()
    if not port:
        return {"available": False, "platform_enabled": True, "reachable": False,
                "reason": "no inbound port configured"}
    url = f"http://127.0.0.1:{port}/.well-known/agent-card.json"
    try:
        card = peerhttp.get_json(url, timeout=int(CARD_FETCH_TIMEOUT))
    except PeerRedirected as exc:
        return {"available": True, "platform_enabled": True, "reachable": False, "error": {
            "kind": "redirected", "message": exc.message()}}
    except Exception as exc:
        kind = "http" if isinstance(exc, urllib.error.HTTPError) else "network"
        return {"available": True, "platform_enabled": True, "reachable": False, "error": {
            "kind": kind, "message": f"loopback card fetch failed ({exc.__class__.__name__})"}}
    from .peers import card_findings, card_summary

    return {"available": True, "platform_enabled": True, "reachable": True, "url": url,
            "card": card, "summary": card_summary(url, card), "findings": card_findings(card)}


# --- Live inbound task store (removed: no public access path) ---------------------------------

def local_tasks() -> dict:
    """``GET /tasks`` without ``peer`` — the live inbound task store was removed: its
    listing/detail/cancel all require the running adapter object, and the public plugin
    surface has no way to reach it. Degrades honestly instead."""
    return {"available": False, "reason": LOCAL_TASKS_UNAVAILABLE_REASON}


def peer_tasks(peer_name: str) -> dict:
    """``GET /tasks?peer=`` — the peer's ``ListTasks`` via its card's JSONRPC interface.

    Token scope follows the exchange rule: the configured token rides only to the
    configured origin; a card that names its interface on another origin gets the
    request without credentials (after the temporary-URL guard) and the result carries
    the same ``warning`` as the exchange view."""
    from . import peerwire, safety
    from .peers import error_kind, resolve_peer_ref

    peer = resolve_peer_ref(peer_name)
    base_url = str(peer.get("url") or "")
    headers = peerwire.auth_header(peer.get("auth") or {})
    try:
        card = fetch_card_for(peer, headers)
    except PeerRedirected as exc:
        return {"available": True, "reachable": False, "redirect": exc.payload(),
                "error": {"kind": "redirected", "message": exc.message()}}
    except Exception as exc:
        kind, message = error_kind(exc)
        return {"available": True, "reachable": False, "error": {"kind": kind, "message": message}}
    iface = peerwire.select_jsonrpc_interface(card if isinstance(card, dict) else None)
    if iface is None:
        return {"available": True, "reachable": True, "supported": False,
                "reason": "peer card does not advertise a JSONRPC interface"}
    rpc_url = peerwire.rpc_url(base_url, card)
    headers, warning = exchange.token_guard(rpc_url, base_url, headers)
    payload_base: dict[str, Any] = {}
    if warning is not None:
        payload_base["warning"] = warning
    if warning is not None or not exchange.same_origin(base_url, rpc_url):
        # Card-chosen address off the configured origin: the temporary-URL policy
        # applies before dialing, with or without credentials on the request.
        try:
            exchange.enforce_temporary_url(rpc_url)
        except exchange.ExchangeFailed as exc:
            return {**payload_base, "available": True, "reachable": True, "supported": True,
                    "error": {"kind": exc.kind, "message": exc.message}}
    body = {"jsonrpc": "2.0", "id": _new_task_id(), "method": "ListTasks", "params": {"pageSize": 50}}
    try:
        resp = peerwire.http_post_json(rpc_url, body, headers, int(peer.get("timeout") or 30))
    except PeerRedirected as exc:
        return {**payload_base, "available": True, "reachable": True, "supported": True,
                "redirect": exc.payload(), "error": {"kind": "redirected", "message": exc.message()}}
    except Exception as exc:
        kind, message = error_kind(exc)
        return {**payload_base, "available": True, "reachable": True, "supported": True,
                "error": {"kind": kind, "message": message}}
    result = {**payload_base, "available": True, "reachable": True, "supported": True}
    if isinstance(resp, dict) and "error" in resp:
        # Peer-supplied error payload: masked like every other peer-derived text (/rpc
        # and the exchange view do the same) — a peer may echo our Authorization here.
        return {**result, "ok": False,
                "peer_error": safety.mask_json(resp["error"], safety.known_secrets())}
    return {**result, "ok": True,
            "result": safety.mask_json(resp.get("result") if isinstance(resp, dict) else resp,
                                       safety.known_secrets())}


def fetch_card_for(peer: dict, headers: dict) -> dict:
    """Card fetch for one peer — the same no-redirect fetcher for every peer since 0.2.2."""
    from . import peerwire

    return peerwire.fetch_card(str(peer.get("url") or ""), headers, 15)


def _new_task_id() -> str:
    from . import a2a_attr, a2a_module

    return str(a2a_attr(a2a_module("protocol"), "new_task_id")())


# --- Conversations --------------------------------------------------------------------------

def _audit_index() -> dict[str, dict]:
    """task_id -> first audit record, for peer/direction inference."""
    index: dict[str, dict] = {}
    path = _hermes_home() / _AUDIT_FILE
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("task_id") and rec["task_id"] not in index:
                    index[rec["task_id"]] = rec
    except OSError:
        pass
    return index


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def conversations_list() -> dict:
    try:
        from . import a2a_attr, a2a_module

        protocol = a2a_module("protocol")
        list_conversations = a2a_attr(protocol, "list_conversations")
        load_conversation = a2a_attr(protocol, "load_conversation")
    except Exception as exc:
        from . import PluginUnavailable

        return {"available": False, "reason": exc.detail if isinstance(exc, PluginUnavailable) else str(exc)}
    audit_index = _audit_index()
    from . import safety, state
    from . import names as conversation_names

    custom_map, names_error = conversation_names.lookup_map()
    secrets = safety.known_secrets()
    items = []
    for context_id in list_conversations():
        entries = load_conversation(context_id, limit=0)
        if not entries:
            continue
        first_task_id = str(entries[0].get("task_id") or "")
        audit_rec = audit_index.get(first_task_id) or {}
        first_input = str(entries[0].get("input_id") or "")
        title, title_source = conversation_names.resolve_title(
            entries, custom_map.get(context_id), secrets)
        items.append({
            "context_id": context_id,
            "message_count": len(entries),
            "first_ts": entries[0].get("ts"),
            "last_ts": entries[-1].get("ts"),
            "direction": audit_rec.get("direction") if audit_rec.get("direction") in ("inbound", "outbound") else None,
            "peer": audit_rec.get("peer") or None,
            "origin": "panel" if first_input.startswith("hermes-a2a-ui:") else None,
            "active_exchange_id": state.exchanges.active_for_context(context_id),
            "title": title,
            "title_source": title_source,
        })
    items.sort(key=lambda item: (item.get("last_ts") or 0), reverse=True)
    payload: dict[str, Any] = {"available": True, "count": len(items), "conversations": items,
                               "names": ({"available": False, "reason": names_error}
                                         if names_error else {"available": True})}
    return payload


def conversation_messages(context_id: str, limit: int) -> dict:
    from . import a2a_attr, a2a_module

    protocol = a2a_module("protocol")
    entries = a2a_attr(protocol, "load_conversation")(context_id, limit=max(1, min(int(limit), 200)))
    if not entries:
        return {}
    ordered = sorted(entries, key=lambda e: (e.get("ts") or 0))
    return {"available": True, "context_id": context_id, "count": len(ordered), "messages": ordered}


# --- Audit log -------------------------------------------------------------------------------

def audit_tail(limit: int, direction: str = "", peer: str = "") -> dict:
    """Tail of ``a2a_audit.jsonl`` (newest last), skipping unparseable lines."""
    limit = max(1, min(int(limit), _AUDIT_MAX_LIMIT))
    path = _hermes_home() / _AUDIT_FILE
    lines: list[str] = []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            position = fh.tell()
            buffer = ""
            while position > 0 and len(lines) <= limit * 3:
                step = min(_AUDIT_CHUNK, position)
                position -= step
                fh.seek(position)
                buffer = fh.read(step).decode("utf-8", "replace") + buffer
                parts = buffer.split("\n")
                buffer = parts[0]  # possibly a partial line; completed on the next chunk
                lines = parts[1:] + lines
            if buffer.strip():  # at file start the leftover is the file's first line
                lines = [buffer] + lines
    except OSError:
        return {"available": True, "count": 0, "records": []}
    records: list[dict] = []
    for line in lines[-(limit * 3):]:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # skip corrupt lines, never fail the endpoint
        if not isinstance(rec, dict):
            continue
        if direction and str(rec.get("direction") or "") != direction:
            continue
        if peer and str(rec.get("peer") or "") != peer:
            continue
        records.append(rec)
        if len(records) >= limit:
            break
    return {"available": True, "count": len(records), "records": records}
