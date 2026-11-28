"""Local (inbound) state for the console: platform status, our own Agent Card, the live
adapter's task store, persisted conversations, and the audit log tail.

The task store is taken from the RUNNING adapter instance (``gateway.run``'s weak runner
ref, resolved fail-closed through ``_authorization_adapter``); when no instance can be
reached the endpoints honestly report ``available: false`` — they never fabricate tasks.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

_INBOUND_PORT_DEFAULT = 9900
_AUDIT_FILE = "a2a_audit.jsonl"
_AUDIT_DEFAULT_LIMIT = 200
_AUDIT_MAX_LIMIT = 1000
_AUDIT_CHUNK = 65536
CONVERSATIONS_DIR = "a2a_conversations"
CARD_FETCH_TIMEOUT = 10.0
TASK_LIST_PAGE_CAP = 20  # pages of 100 while summing task-store stats


class AdapterUnavailable(Exception):
    """No running A2A inbound adapter instance could be resolved in this process."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def plugin_available() -> tuple[bool, str]:
    """(available, reason) for the built-in A2A platform plugin in this process."""
    from . import A2A_PLUGIN_PACKAGE
    from . import a2a_module, PluginUnavailable

    try:
        a2a_module("tools")
        return True, ""
    except PluginUnavailable as exc:
        return False, exc.detail


def running_adapter():
    """The live ``A2AAdapter`` instance, or None (no gateway runner in this process, the
    platform not connected, or anything importable moved)."""
    try:
        from gateway.run import _gateway_runner_ref

        runner = _gateway_runner_ref()
    except Exception:
        return None
    if runner is None:
        return None
    try:
        from gateway.config import Platform

        platform_enum = Platform("a2a")
    except Exception:
        return None
    resolve = getattr(runner, "_authorization_adapter", None)
    if callable(resolve):
        try:
            from hermes_cli.profiles import get_active_profile_name

            profile = get_active_profile_name()
        except Exception:
            return None  # fail closed: an unresolvable profile must not borrow another's adapter
        try:
            adapter = resolve(platform_enum, profile)
        except Exception:
            return None
        if adapter is not None:
            return adapter
    try:
        return getattr(runner, "adapters", {}).get(platform_enum)
    except Exception:
        return None


def _require_adapter():
    adapter = running_adapter()
    if adapter is None:
        raise AdapterUnavailable(
            "no running A2A inbound adapter instance in this process "
            "(the a2a platform is not enabled or the gateway is not running in-process)"
        )
    try:
        if not bool(adapter.is_connected):
            raise AdapterUnavailable("the A2A inbound adapter is registered but not connected")
    except AttributeError:
        pass
    return adapter


def _security_context(adapter=None):
    from . import a2a_attr, a2a_module

    security = a2a_module("security")
    context_cls = a2a_attr(security, "A2ASecurityContext")
    if adapter is not None and getattr(adapter, "_security_context", None) is not None:
        return adapter._security_context
    return context_cls.capture()


def _scoped_secret(name: str, default: str = "") -> str:
    try:
        from gateway.platforms._shared import get_scoped_secret

        return str(get_scoped_secret(name, default) or "")
    except Exception:
        return os.getenv(name, default) or ""


def _config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        return load_config_readonly() or {}
    except Exception:
        return {}


def inbound_port_with_source(adapter=None) -> tuple[Optional[int], Optional[str]]:
    """``(port, source)`` resolved in the same order the built-in adapter binds its
    listener (``plugins/platforms/a2a/adapter.py``: ``A2A_PORT`` env, then
    ``platforms.a2a.extra.port`` from config, then the adapter default). ``source`` is
    ``adapter`` / ``env`` / ``config`` / ``default`` so the UI can label where the port
    came from; ``(None, None)`` when the platform is not enabled."""
    if adapter is not None and getattr(adapter, "port", None):
        return int(adapter.port), "adapter"
    if not platform_enabled(adapter):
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


def inbound_port(adapter=None) -> Optional[int]:
    return inbound_port_with_source(adapter)[0]


def platform_enabled(adapter=None) -> bool:
    if adapter is not None:
        return True
    extra = ((_config().get("platforms") or {}).get("a2a") or {})
    if isinstance(extra, dict) and extra.get("enabled"):
        return True
    return bool(_scoped_secret("A2A_PORT").strip())


def status_payload(plugin_version: str) -> dict:
    """GET /status — booleans and counts only; token values are never read onto the payload."""
    from . import a2a_module, PluginUnavailable
    from . import state

    available, unavailable_reason = plugin_available()
    adapter = running_adapter() if available else None
    payload: dict[str, Any] = {
        "available": bool(available),
        "reason": unavailable_reason,
        "platform_plugin_available": bool(available),
        "plugin_version": plugin_version,
        "adapter_connected": adapter is not None,
        "port": None,
        "port_source": None,
    }
    if not available:
        return payload
    try:
        sec = _security_context(adapter)
    except PluginUnavailable as exc:
        payload["available"] = False
        payload["reason"] = exc.detail
        return payload
    host = str(getattr(adapter, "host", "") or "") if adapter else ""
    bind_scope = "loopback"
    try:
        bind_scope = "widened" if not sec.is_loopback_bind() else "loopback"
    except Exception:
        bind_scope = "loopback" if sec.localhost_only() else "unknown"
    port, port_source = inbound_port_with_source(adapter)
    agent_name = getattr(adapter, "agent_name", "") if adapter else _scoped_secret("A2A_AGENT_NAME").strip()
    payload.update({
        "platform_enabled": platform_enabled(adapter),
        "port": port,
        "port_source": port_source,
        "bind_scope": bind_scope,
        "card_name": agent_name or None,
        "token_configured": bool(sec.bearer_token or sec.peer_tokens or sec.unusable_peer_tokens),
        "peer_token_count": len(sec.peer_tokens),
        "shared_token_configured": bool(sec.bearer_token),
        "unusable_peer_tokens": bool(sec.unusable_peer_tokens),
        "trusted_peer_count": len(sec.trusted_peers),
        "allow_all": bool(sec.allow_all_users),
        "task_store": _task_store_stats(adapter),
        "metrics": _metrics_snapshot(),
        "console": {
            "exchanges_in_memory": state.exchanges.terminal_count(),
            "traffic_records": len(state.traffic),
        },
        "bind_host": host or None,
    })
    return payload


def _metrics_snapshot() -> dict:
    try:
        from . import a2a_attr, a2a_module

        protocol = a2a_module("protocol")
        return dict(a2a_attr(protocol, "metrics").snapshot())
    except Exception:
        return {}


def _task_store_stats(adapter) -> dict:
    if adapter is None or getattr(adapter, "tasks", None) is None:
        return {"available": False, "reason": "adapter not connected"}
    tasks = adapter.tasks
    active = terminal = total = 0
    try:
        from . import a2a_attr, a2a_module

        protocol = a2a_module("protocol")
        terminal_states = a2a_attr(protocol, "TERMINAL_STATES")
    except Exception:
        terminal_states = frozenset()
    try:
        offset = 0
        for _page in range(TASK_LIST_PAGE_CAP):
            page, next_offset = tasks.list(page_size=100, offset=offset)
            for rec in page:
                total += 1
                if terminal_states and rec.get("state") in terminal_states:
                    terminal += 1
                else:
                    active += 1
            if not next_offset or not page:
                break
            offset = next_offset
        max_terminal = int(getattr(tasks, "_MAX_TERMINAL", 0) or 0)
        return {"available": True, "total_seen": total, "active": active, "terminal": terminal,
                "max_terminal_kept": max_terminal or None}
    except Exception as exc:
        return {"available": False, "reason": exc.__class__.__name__}


def local_card() -> dict:
    """GET /card — our own inbound Agent Card, fetched over the loopback listener."""
    from . import a2a_module, PluginUnavailable

    available, unavailable_reason = plugin_available()
    if not available:
        return {"available": False, "reason": unavailable_reason, "platform_enabled": False}
    adapter = running_adapter()
    if not platform_enabled(adapter):
        return {"available": False, "platform_enabled": False,
                "reason": "the a2a inbound platform is not enabled"}
    port = inbound_port(adapter)
    if not port:
        return {"available": False, "platform_enabled": True, "reachable": False,
                "reason": "no inbound port configured"}
    url = f"http://127.0.0.1:{port}/.well-known/agent-card.json"
    try:
        with urllib.request.urlopen(url, timeout=CARD_FETCH_TIMEOUT) as resp:
            card = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        kind = "http" if isinstance(exc, urllib.error.HTTPError) else "network"
        return {"available": True, "platform_enabled": True, "reachable": False, "error": {
            "kind": kind, "message": f"loopback card fetch failed ({exc.__class__.__name__})"}}
    from .peers import card_findings, card_summary

    return {"available": True, "platform_enabled": True, "reachable": True, "url": url,
            "card": card, "summary": card_summary(url, card), "findings": card_findings(card)}


# --- Live inbound task store ---------------------------------------------------------------

def _task_view(adapter, rec: dict) -> dict:
    try:
        from . import a2a_attr, a2a_module

        protocol = a2a_module("protocol")
        to_task = a2a_attr(protocol.TaskStore, "to_task")
        return to_task(rec)
    except Exception:
        return rec


def inbound_tasks() -> dict:
    try:
        adapter = _require_adapter()
    except AdapterUnavailable as exc:
        return {"available": False, "reason": exc.reason}
    page, _next, total = adapter.tasks.list(page_size=100, offset=0, with_total=True)
    return {"available": True, "total": total, "tasks": [_task_view(adapter, rec) for rec in page]}


def inbound_task(task_id: str) -> dict:
    try:
        adapter = _require_adapter()
    except AdapterUnavailable as exc:
        return {"available": False, "reason": exc.reason}
    rec = adapter.tasks.get(task_id)
    if rec is None:
        return {}
    return {"available": True, "task": _task_view(adapter, rec)}


def cancel_inbound_task(task_id: str) -> dict:
    try:
        adapter = _require_adapter()
    except AdapterUnavailable as exc:
        return {"available": False, "reason": exc.reason}
    rec = adapter.tasks.get(task_id)
    if rec is None:
        return {}
    from . import a2a_attr, a2a_module

    protocol = a2a_module("protocol")
    terminal_states = a2a_attr(protocol, "TERMINAL_STATES")
    state_canceled = a2a_attr(protocol, "STATE_CANCELED")
    if rec.get("state") in terminal_states:
        return {"canceled": False, "reason": f"task already {rec.get('state')}",
                "task": _task_view(adapter, rec)}
    adapter.tasks.complete(task_id, state_canceled, "")
    for helper in ("_turns", "_resolve_task"):
        try:
            if helper == "_turns":
                adapter._turns.reset(rec.get("context_id", ""))
            else:
                adapter._resolve_task(task_id, state_canceled, "")
        except Exception:
            log.debug("hermes-a2a-ui: inbound cancel helper %s unavailable", helper, exc_info=True)
    fresh = adapter.tasks.get(task_id) or rec
    return {"canceled": True, "task": _task_view(adapter, fresh)}


def peer_tasks(peer_name: str) -> dict:
    """``GET /tasks?peer=`` — the peer's ``ListTasks`` via its card's JSONRPC interface."""
    from . import peerhttp, safety
    from .peerhttp import PeerRedirected
    from .peers import error_kind, fetch_card, is_temporary, resolve_peer_ref

    peer = resolve_peer_ref(peer_name)
    temporary = is_temporary(peer)
    base_url = str(peer.get("url") or "")
    from . import a2a_attr, a2a_module

    tools = a2a_module("tools")
    headers = a2a_attr(tools, "_auth_header")(peer.get("auth") or {})
    try:
        card = fetch_card(base_url, headers, 15, allow_redirects=not temporary)
    except PeerRedirected as exc:
        return {"available": True, "reachable": False, "redirect": exc.payload(),
                "error": {"kind": "redirected", "message": exc.message()}}
    except Exception as exc:
        kind, message = error_kind(exc)
        return {"available": True, "reachable": False, "error": {"kind": kind, "message": message}}
    iface = a2a_attr(tools, "_select_jsonrpc_interface")(card if isinstance(card, dict) else None)
    if iface is None:
        return {"available": True, "reachable": True, "supported": False,
                "reason": "peer card does not advertise a JSONRPC interface"}
    rpc_url = a2a_attr(tools, "_rpc_url")(base_url, card)
    body = {"jsonrpc": "2.0", "id": a2a_attr(a2a_module("protocol"), "new_task_id")(),
            "method": "ListTasks", "params": {"pageSize": 50}}
    try:
        if temporary:
            resp = peerhttp.post_json(rpc_url, body, headers, int(peer.get("timeout") or 30))
        else:
            resp = a2a_attr(tools, "_http_post_json")(rpc_url, body, headers, int(peer.get("timeout") or 30))
    except PeerRedirected as exc:
        return {"available": True, "reachable": True, "supported": True,
                "redirect": exc.payload(), "error": {"kind": "redirected", "message": exc.message()}}
    except Exception as exc:
        kind, message = error_kind(exc)
        return {"available": True, "reachable": True, "supported": True,
                "error": {"kind": kind, "message": message}}
    if isinstance(resp, dict) and "error" in resp:
        return {"available": True, "reachable": True, "supported": True, "ok": False,
                "peer_error": resp["error"]}
    return {"available": True, "reachable": True, "supported": True, "ok": True,
            "result": safety.mask_json(resp.get("result") if isinstance(resp, dict) else resp,
                                       safety.known_secrets())}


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
    from . import state

    items = []
    for context_id in list_conversations():
        entries = load_conversation(context_id, limit=0)
        if not entries:
            continue
        first_task_id = str(entries[0].get("task_id") or "")
        audit_rec = audit_index.get(first_task_id) or {}
        first_input = str(entries[0].get("input_id") or "")
        items.append({
            "context_id": context_id,
            "message_count": len(entries),
            "first_ts": entries[0].get("ts"),
            "last_ts": entries[-1].get("ts"),
            "direction": audit_rec.get("direction") if audit_rec.get("direction") in ("inbound", "outbound") else None,
            "peer": audit_rec.get("peer") or None,
            "origin": "panel" if first_input.startswith("hermes-a2a-ui:") else None,
            "active_exchange_id": state.exchanges.active_for_context(context_id),
        })
    items.sort(key=lambda item: (item.get("last_ts") or 0), reverse=True)
    return {"available": True, "count": len(items), "conversations": items}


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
