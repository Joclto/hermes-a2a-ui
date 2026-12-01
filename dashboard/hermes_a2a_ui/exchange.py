"""Panel-initiated exchanges with A2A peers (``POST /call`` and friends).

Semantics deliberately mirror the built-in client tool's send path:
outbound text goes through ``security.redact_outbound``, the send and the reply go
through ``security.audit`` and ``protocol.persist_message``. The private peer-wire
plumbing (auth header, card fetch, RPC URL selection, blocking POST) comes from this
plugin's own :mod:`hermes_a2a_ui.peerwire` copies of the built-in helpers (catalog rule
9: public names only). Two compat-safe markers distinguish panel-initiated records
without changing any built-in signature (documented in ``docs/architecture.md``):

- audit records written here carry a ``"[hermes-a2a-ui] "`` summary prefix;
- persisted user entries carry ``input_id="hermes-a2a-ui:<exchange_id>"`` (the existing
  free-form field), so the conversation log can tell panel turns from inbound turns.

Token scope (0.2.2, official catalog review): every request that may carry the
configured token runs through the no-redirect opener (``peerhttp``), and the token is
only ever sent when the card-chosen ``rpc_url`` is same-origin with the configured peer
url (:func:`same_origin`). A cross-origin ``rpc_url`` still gets the request — without
credentials, after passing the temporary-URL guard — and the exchange record carries a
structured ``warning`` (code ``token_withheld``) explaining what happened and how to
proceed. The shared platform metrics counters are NOT written here (read-only
``protocol.metrics.snapshot()`` remains); panel calls no longer inflate the platform's
own traffic numbers.

Streaming peers (card ``capabilities.streaming``) get ``SendStreamingMessage`` (SSE,
v1.0 PascalCase like the built-in ``SendMessage``); every status update becomes a
progress event on the hub. Everyone else gets a blocking ``SendMessage``.

All network I/O here runs on a worker thread (never the event loop) with a timeout.
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from . import peerhttp
from .peerhttp import PeerRedirected

log = logging.getLogger(__name__)

AUDIT_MARKER = "[hermes-a2a-ui] "
INPUT_ID_PREFIX = "hermes-a2a-ui:"
PROGRESS_TEXT_LIMIT = 2000
STREAM_RPC_METHOD = "SendStreamingMessage"  # v1.0 PascalCase, same convention as built-in SendMessage
CANCEL_TIMEOUT = 10

# Default ports normalized in the same-origin comparison (https://h == https://h:443).
_DEFAULT_PORTS = {"http": 80, "https": 443}

# Peer task states the panel understands (A2A v1.0 SCREAMING_SNAKE_CASE normalized here).
_STATE_ALIASES = {
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_INPUT_REQUIRED": "input-required",
    "TASK_STATE_CANCELED": "canceled",
    "TASK_STATE_REJECTED": "rejected",
    "TASK_STATE_WORKING": "working",
    "TASK_STATE_SUBMITTED": "submitted",
    # v0.3 spellings pass through too.
    "COMPLETED": "completed", "FAILED": "failed", "CANCELED": "canceled", "REJECTED": "rejected",
    "INPUT_REQUIRED": "input-required", "WORKING": "working", "SUBMITTED": "submitted",
}


def normalize_peer_state(raw: Any) -> str:
    value = str(raw or "").strip()
    return _STATE_ALIASES.get(value, value.removeprefix("TASK_STATE_").replace("_", "-").lower())


def peer_label(peer: dict, peer_ref: str) -> str:
    if peer.get("source") == "url":
        from .peers import peer_label_for_url

        return peer_label_for_url(str(peer.get("url") or peer_ref))
    return peer_ref


class ExchangeFailed(Exception):
    """Raised inside the worker to land in ``rec.error`` (kind + token-free message)."""

    def __init__(self, kind: str, message: str, http_status: Optional[int] = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.http_status = http_status


def origin_of(url: str) -> str:
    """``scheme://host[:port]`` for an http(s) URL (lowercased host, default port kept
    implicit); ``""`` when the URL has no usable scheme/host. A malformed port (the
    ``.port`` accessor raising ``ValueError`` — non-numeric or outside 0-65535) also
    returns ``""``, so :func:`same_origin` answers False for such an address. Display
    only (guard messages name both origins): the same-origin comparison runs on the
    structured tuples from :func:`_origin_parts`, never on this string."""
    try:
        parsed = urllib.parse.urlsplit(url or "")
        scheme = (parsed.scheme or "").strip().lower()
        host = (parsed.hostname or "").strip().lower()
        if scheme not in _DEFAULT_PORTS or not host:
            return ""
        port = parsed.port
        if port is None or _DEFAULT_PORTS[scheme] == port:
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"
    except ValueError:
        return ""


def _origin_parts(url: str) -> Optional[tuple[str, str, int]]:
    """Structured ``(scheme, host, port)`` origin behind :func:`same_origin`: the host is
    ``ipaddress``-compressed when it is an IPv4/IPv6 literal (so ``[::1]`` and
    ``[0:0:0:0:0:0:0:1]`` compare equal and a bracketed literal can never splice into a
    following port), the port is normalized to the scheme default when omitted
    (http=80, https=443). ``None`` when the URL has no usable scheme/host or carries a
    malformed port (the ``.port`` accessor raising ``ValueError``) — "no origin", so
    :func:`same_origin` answers False. :func:`origin_of` keeps the display string; this
    carries the comparison."""
    try:
        parsed = urllib.parse.urlsplit(url or "")
        scheme = (parsed.scheme or "").strip().lower()
        host = (parsed.hostname or "").strip().lower()
        if scheme not in _DEFAULT_PORTS or not host:
            return None
        port = parsed.port
        if port is None:
            port = _DEFAULT_PORTS[scheme]
        try:
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            pass  # a name — lowercase, verbatim
        return (scheme, host, port)
    except ValueError:
        return None


def same_origin(configured_url: str, rpc_url: str) -> bool:
    """True when *rpc_url* may carry the credentials configured for *configured_url*:
    same scheme, same host and same port as structured ``(scheme, host, port)`` tuples —
    IPv4/IPv6 literals compressed via :mod:`ipaddress` first (``[::1]`` vs
    ``[0:0:0:0:0:0:0:1]`` is one origin; ``[::1]:8080`` vs ``[::1:8080]`` never is) —
    with default ports normalized (http=80, https=443); any userinfo on either side
    disqualifies. Path/query/fragment are not part of the origin. A malformed port
    means "no origin" on either side: False."""
    try:
        configured = urllib.parse.urlsplit(configured_url or "")
        rpc = urllib.parse.urlsplit(rpc_url or "")
    except ValueError:
        return False
    if configured.username or configured.password or rpc.username or rpc.password:
        return False
    configured_parts = _origin_parts(configured_url)
    rpc_parts = _origin_parts(rpc_url)
    return configured_parts is not None and configured_parts == rpc_parts


def token_guard(rpc_url: str, configured_url: str, headers: dict) -> tuple[dict, Optional[dict]]:
    """Scope credentials to the configured peer's origin.

    Returns ``(headers, warning)``. Same origin (or an empty header set — hand-typed
    targets never carry credentials): the headers pass through unchanged with no
    warning. Cross origin with a configured token: the Authorization header is dropped
    and a structured ``warning`` is returned — the caller records it on the result so
    the UI can explain why the peer will answer 401 and what to do about it.

    Note the guard-decision rule lives in :func:`needs_temporary_guard`: even a
    credential-less request to a cross-origin ``rpc_url`` must pass the temporary-URL
    policy before anything is dialed (a hostile card cannot aim the follow-up at an
    intranet address).
    """
    from . import safety

    if not headers or same_origin(configured_url, rpc_url):
        return headers, None
    configured_origin = origin_of(configured_url)
    rpc_origin = origin_of(rpc_url)
    message = (
        f"The configured token was not sent: the peer's card names its JSON-RPC interface on a "
        f"different origin ({rpc_origin}) than the configured address ({configured_origin}), so this "
        f"call went out without credentials and the peer will probably answer 401. If that is expected, "
        f"either add {rpc_origin} as its own peer in a2a_agents (its token is then only ever sent there), "
        f"or call it from the Debug tab's raw JSON-RPC console with that address — typed addresses never "
        f"carry credentials and never follow redirects."
    )
    warning = {
        "code": "token_withheld",
        "configured_origin": configured_origin,
        "rpc_origin": rpc_origin,
        "rpc_url": safety.mask_text(rpc_url, safety.known_secrets()),
        "message": message,
    }
    return {k: v for k, v in headers.items() if k.lower() != "authorization"}, warning


def _modules():
    from . import a2a_module

    return a2a_module("protocol"), a2a_module("security")


def preflight() -> tuple:
    """Import-check the built-in modules from a route handler, so ``POST /call`` and
    ``POST /rpc`` can answer ``available: false`` immediately instead of failing inside
    the worker thread."""
    return _modules()


@contextlib.contextmanager
def _transition(rec):
    """Yield the record under the registry lock when it may still leave its current state;
    ``None`` when it already reached a terminal state (the terminal state always wins)."""
    from . import state

    with state.exchanges._lock:
        if rec.state in state.TERMINAL_EXCHANGE_STATES or rec.cancel_requested:
            yield None
            return
        yield rec
        rec.touch()
        state.exchanges._trim_locked()


def start_exchange(peer_ref: str, peer: dict, message: str, context_id: str) -> dict:
    """Enqueue one exchange and return its immediate view (``exchange_id`` etc.)."""
    from . import peerwire
    from . import state

    protocol, _security = _modules()
    label = peer_label(peer, peer_ref)
    task_id = protocol.new_task_id()
    rec = state.ExchangeRecord(label, message, context_id or protocol.new_context_id(), task_id)
    rec._headers = peerwire.auth_header(peer.get("auth") or {})
    state.exchanges.add(rec)
    state.hub.publish("task.update", {"exchange_id": rec.exchange_id, "state": rec.state, "peer": label})
    threading.Thread(target=_run, args=(rec, peer_ref, peer, message),
                     name=f"hermes-a2a-ui-{rec.exchange_id}", daemon=True).start()
    return rec.view()


def _run(rec, peer_ref: str, peer: dict, message: str) -> None:
    try:
        _run_inner(rec, peer_ref, peer, message)
    except PeerRedirected as exc:
        # A peer tried to bounce us elsewhere (30x): reported as a structured result,
        # no second request ever issued (see hermes_a2a_ui.peerhttp).
        _fail(rec, "redirected", exc.message(), exc.status, redirect=exc.payload())
    except ExchangeFailed as exc:
        _fail(rec, exc.kind, exc.message, exc.http_status)
    except Exception as exc:  # noqa: BLE001 - the worker must never die silently
        log.debug("hermes-a2a-ui: exchange %s failed", rec.exchange_id, exc_info=True)
        _fail(rec, "error", exc.__class__.__name__)


def _run_inner(rec, peer_ref: str, peer: dict, message: str) -> None:
    from . import peerwire
    from . import state

    protocol, security = _modules()
    with _transition(rec) as target:
        if target is None:
            return
        target.state = state.EXCHANGE_WORKING
    state.hub.publish("task.update", {"exchange_id": rec.exchange_id, "state": rec.state})

    label = peer_label(peer, peer_ref)
    base_url = str(peer.get("url") or "")
    headers = peerwire.auth_header(peer.get("auth") or {})
    rec._headers = headers
    timeout = int(peer.get("timeout") or 120)

    card = None
    try:
        card = peerwire.fetch_card(base_url, headers, min(timeout, 30))
    except PeerRedirected:
        raise  # _run turns this into the structured redirect result
    except Exception:
        card = None  # best-effort, exactly like the built-in send; plain message/send at base url
    rec._card = card if isinstance(card, dict) else None
    rpc_url = peerwire.rpc_url(base_url, rec._card)
    rec._rpc_url = rpc_url

    # Token scope (0.2.2): the configured token only rides to the configured origin.
    # A cross-origin rpc_url still gets the request — without credentials — after the
    # temporary-URL guard approves it. The guard applies whenever the request would go
    # somewhere other than the configured origin (credential-less hand-typed targets
    # included), so a hostile card cannot aim the follow-up at an intranet address.
    headers, warning = token_guard(rpc_url, base_url, headers)
    if warning is not None:
        enforce_temporary_url(rpc_url)  # ExchangeFailed(policy_refused) when refused
        rec.warning = warning
    elif not same_origin(base_url, rpc_url):
        # No token on this request anyway (hand-typed target, or a peer without auth):
        # the address is still card-chosen, so the same policy applies before dialing.
        enforce_temporary_url(rpc_url)
    # Every later request of this exchange (the SSE stream, the remote cancel) reads
    # rec._headers, so it must hold the token-scoped set — not the configured peer's raw
    # credentials, or a cross-origin rpc_url would receive the token on those paths.
    rec._headers = dict(headers)
    iface = peerwire.select_jsonrpc_interface(rec._card)
    tenant = str(iface["tenant"]) if iface and iface.get("tenant") else str(peer.get("tenant") or "")

    ctx = rec.context_id or protocol.new_context_id()
    rec.context_id = ctx
    # Same semantic steps as the built-in send: redact -> audit -> persist. Additionally,
    # any *known* credential value typed into the panel is masked before the text reaches
    # the peer, the audit log, or the conversation file. The platform's shared metrics
    # counters are deliberately NOT written (read-only snapshot() stays).
    safe_message = security.redact_outbound(message)
    from . import safety as safety_mod

    safe_message = safety_mod.mask_text(safe_message, safety_mod.known_secrets())
    rpc_id = rec.task_id or protocol.new_task_id()
    rec.task_id = rpc_id
    rpc_body: dict[str, Any] = {
        "jsonrpc": "2.0", "id": rpc_id, "method": "SendMessage",
        "params": {"message": protocol.text_message(protocol.ROLE_USER, safe_message, context_id=ctx)},
    }
    if tenant:
        rpc_body["params"]["tenant"] = tenant

    security.audit("outbound", label, rpc_id, AUDIT_MARKER + safe_message)
    protocol.persist_message(ctx, "user", safe_message, rpc_id, input_id=f"{INPUT_ID_PREFIX}{rec.exchange_id}")

    streaming = bool(isinstance(rec._card, dict) and (rec._card.get("capabilities") or {}).get("streaming"))
    if streaming:
        outcome = _stream_send(rec, rpc_url, rpc_body, timeout)
    else:
        outcome = _blocking_send(rec, rpc_url, rpc_body, headers, timeout)
    if rec.cancel_requested:
        return  # the cancel path already owns the terminal state
    state_value, reply, artifacts, reply_ctx, remote_id = outcome
    rec._remote_task_id = remote_id
    _complete(rec, state_value, reply, artifacts, reply_ctx, protocol)


def enforce_temporary_url(url: str) -> None:
    """Apply the temporary-URL policy to a card-chosen address before anything is dialed;
    raises ``ExchangeFailed("policy_refused", ...)`` when the address is refused, so a
    hostile card cannot point the follow-up request at an intranet or metadata target
    (loopback targets always pass, per the shared policy)."""
    from .safety import UrlPolicyError, guard_temporary_url

    try:
        guard_temporary_url(url)
    except UrlPolicyError as exc:
        raise ExchangeFailed("policy_refused", exc.detail) from exc


def _blocking_send(rec, rpc_url, rpc_body, headers, timeout) -> tuple:
    """One blocking ``SendMessage`` — mirrors the tail of the built-in send."""
    from . import peerwire

    protocol, _security = _modules()
    try:
        resp = peerwire.http_post_json(rpc_url, rpc_body, headers, timeout)
    except PeerRedirected:
        raise  # structured redirect result — no second request, any peer
    except urllib.error.HTTPError as exc:
        rec.http_status = exc.code
        raise _http_failure(exc) from exc
    except urllib.error.URLError as exc:
        raise ExchangeFailed(*_urlopen_error(exc), http_status=0) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ExchangeFailed("timeout", "peer request timed out", 0) from exc
    except ValueError as exc:  # json.JSONDecodeError from the blocking POST
        raise ExchangeFailed("bad_response", f"peer returned an unreadable response ({exc.__class__.__name__})",
                             200) from exc
    except http.client.HTTPException as exc:  # InvalidURL & friends: not ValueError subclasses
        raise ExchangeFailed("bad_response", f"peer returned an unreadable response ({exc.__class__.__name__})",
                             200) from exc
    except OSError as exc:
        raise ExchangeFailed("network", f"connection failed ({exc.__class__.__name__})", 0) from exc
    rec.http_status = 200
    if not isinstance(resp, dict):
        raise ExchangeFailed("bad_response", "peer returned a non-object JSON-RPC response", 200)
    if "error" in resp:
        detail = resp["error"]
        message = detail.get("message", detail) if isinstance(detail, dict) else str(detail)
        raise ExchangeFailed("peer_error", f"Peer returned an error: {message}", 200)
    payload = protocol.unwrap_send_message_response(resp.get("result", {}))
    reply, artifacts = _extract_reply(payload, protocol)
    state_raw = (payload.get("status") or {}).get("state", "") if isinstance(payload, dict) else ""
    remote_id = str(payload.get("id") or "") if isinstance(payload, dict) else ""
    reply_ctx = str(payload.get("contextId") or "") if isinstance(payload, dict) else ""
    return normalize_peer_state(state_raw), reply, artifacts, reply_ctx, remote_id


def _extract_reply(payload: Any, protocol) -> tuple[str, list[str]]:
    """Reply text + artifact texts from a Task/Message result (built-in extraction order,
    via the built-in public ``protocol.*`` primitives)."""
    if not isinstance(payload, dict):
        return (str(payload) if payload is not None else ""), []
    reply = _reply_text_from_result(payload, protocol)
    artifacts = []
    for artifact in payload.get("artifacts") or []:
        if isinstance(artifact, dict):
            text = protocol.extract_text(artifact)
            if text:
                artifacts.append(text)
    return reply, artifacts


def _reply_text_from_result(result: Any, protocol) -> str:
    """The built-in reply-extraction semantics over public ``protocol.*`` names: unwrap, artifacts first (final output), then status message (interim/clarify),
    else the bare Message."""
    result = protocol.unwrap_send_message_response(result)
    if not isinstance(result, dict):
        return str(result)
    for artifact in result.get("artifacts", []) or []:
        txt = protocol.extract_text(artifact)
        if txt:
            return txt
    return protocol.extract_text((result.get("status", {}) or {}).get("message") or result)


def _stream_send(rec, rpc_url, rpc_body, timeout) -> tuple:
    """``SendStreamingMessage`` over SSE; each status update becomes a progress event.
    Stream closure signals the terminal state (v1.0 §streaming)."""
    from . import state

    protocol, _security = _modules()
    stream_body = dict(rpc_body, method=STREAM_RPC_METHOD)
    request = urllib.request.Request(
        rpc_url,
        data=json.dumps(stream_body).encode("utf-8"),
        headers={**rec._headers, "Content-Type": "application/json", "Accept": "text/event-stream",
                 "A2A-Version": protocol.PROTOCOL_VERSION},
        method="POST",
    )
    state_value = ""
    reply = ""
    artifacts: list[str] = []
    remote_id = ""
    reply_ctx = ""
    saw_any = False
    deadline = time.time() + max(1, timeout)
    try:
        with peerhttp.open_no_redirect(request, timeout=max(1, timeout)) as resp:
            rec.http_status = int(getattr(resp, "status", 200) or 200)
            for raw_line in resp:
                if rec.cancel_requested:
                    return "", "", [], "", remote_id
                if time.time() > deadline:
                    raise ExchangeFailed("timeout", "stream exceeded the configured peer timeout", rec.http_status)
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or line.startswith(":"):
                    continue  # keepalive / ": done" comment: closure is handled by EOF
                if not line.startswith("data:"):
                    continue
                try:
                    frame = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue  # tolerate junk frames; the closure still decides the outcome
                result = frame.get("result", frame) if isinstance(frame, dict) else None
                if not isinstance(result, dict):
                    continue
                saw_any = True
                if remote_id:  # visible to the cancel path while the stream is still open
                    rec._remote_task_id = remote_id
                if "statusUpdate" in result:
                    update = result["statusUpdate"]
                    remote_id = str(update.get("taskId") or "") or remote_id
                    reply_ctx = str(update.get("contextId") or "") or reply_ctx
                    status = update.get("status") or {}
                    text = protocol.extract_text(status.get("message") or {})
                    state_value = normalize_peer_state(status.get("state"))
                    _push_progress(rec, state, "status", state_value, text)
                    if state_value in ("completed", "failed", "input-required", "canceled", "rejected"):
                        reply = text or reply
                elif "artifactUpdate" in result:
                    update = result["artifactUpdate"]
                    remote_id = str(update.get("taskId") or "") or remote_id
                    text = protocol.extract_text(update.get("artifact") or {})
                    if text:
                        artifacts.append(text)
                        _push_progress(rec, state, "artifact", state_value, text)
                elif "task" in result:
                    task = result["task"]
                    if isinstance(task, dict):
                        remote_id = str(task.get("id") or "") or remote_id
                        reply_ctx = str(task.get("contextId") or "") or reply_ctx
                        status = task.get("status") or {}
                        state_value = normalize_peer_state(status.get("state"))
                        for artifact in task.get("artifacts") or []:
                            if isinstance(artifact, dict):
                                artifact_text = protocol.extract_text(artifact)
                                if artifact_text and artifact_text not in artifacts:
                                    artifacts.append(artifact_text)
                        _push_progress(rec, state, "task", state_value,
                                       protocol.extract_text(status.get("message") or {}))
    except urllib.error.HTTPError as exc:
        rec.http_status = exc.code
        raise _http_failure(exc) from exc
    except urllib.error.URLError as exc:
        raise ExchangeFailed(*_urlopen_error(exc), http_status=0) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ExchangeFailed("timeout", "stream read timed out", rec.http_status or 0) from exc
    if rec.cancel_requested:
        return "", "", [], "", remote_id
    if not saw_any:
        raise ExchangeFailed("bad_response", "stream closed without any SSE data frame", rec.http_status)
    if not state_value or state_value in ("working", "submitted"):
        if reply or artifacts:
            state_value = "completed"
        else:
            raise ExchangeFailed("bad_response", "stream closed without a terminal state or reply", rec.http_status)
    if not reply and artifacts:
        reply = artifacts[-1]
    return state_value, reply, artifacts, reply_ctx, remote_id


def _push_progress(rec, state_module, kind: str, state_value: str, text: str) -> None:
    from . import safety

    entry = {"seq": len(rec.progress) + 1, "kind": kind, "state": state_value or None,
             "text": safety.mask_text((text or "")[:PROGRESS_TEXT_LIMIT], safety.known_secrets())}
    rec.progress.append(entry)
    state_module.hub.publish("task.update", {"exchange_id": rec.exchange_id, "state": state_value or rec.state,
                                            "progress_seq": entry["seq"]})


def _http_failure(exc: urllib.error.HTTPError) -> ExchangeFailed:
    code = exc.code
    if code in (401, 403):
        return ExchangeFailed("auth", f"peer rejected auth (HTTP {code}). Check the configured token.", code)
    if code == 429:
        return ExchangeFailed("rate_limited", "peer rate limited us (HTTP 429). Retry later.", code)
    return ExchangeFailed("http", f"call failed — HTTP {code}", code)


def _urlopen_error(exc: urllib.error.URLError) -> tuple[str, str]:
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason or "").lower():
        return "timeout", "peer request timed out"
    return "network", f"connection failed ({exc.__class__.__name__})"


def _complete(rec, state_value: str, reply: str, artifacts: list[str], reply_ctx: str, protocol) -> None:
    from . import safety
    from . import state

    normalized = state_value if state_value in ("completed", "failed", "input-required", "canceled") else None
    error_note = ""
    if normalized is None:
        if state_value == "rejected":
            normalized, error_note = state.EXCHANGE_FAILED, "peer rejected the task"
        elif reply or artifacts:
            normalized = state.EXCHANGE_COMPLETED  # non-terminal status, but a reply came back
        else:
            _fail(rec, "bad_response", f"peer returned non-terminal state {state_value or '<none>'} without a reply")
            return

    secrets = safety.known_secrets()
    reply_text = safety.mask_text(reply or "", secrets)
    artifact_texts = [safety.mask_text(a, secrets) for a in artifacts]

    with _transition(rec) as target:
        if target is None:
            return
        target.reply = reply_text
        target.artifacts = artifact_texts
        target.state = normalized
        target.finished_iso = state.iso_now()
        target.duration_ms = round((time.time() - target._started) * 1000, 1)
        if error_note:
            target.error = {"kind": "peer_error", "message": error_note}

    # Persist the reply through the built-in writer in the SAME masked shape the API
    # returned (token boundary: a2a_conversations/*.jsonl is readable by the agent via
    # a2a_history, so a peer echoing our Authorization header must not land there raw).
    try:
        final_ctx = (reply_ctx or "").strip() or rec.context_id
        if normalized in (state.EXCHANGE_COMPLETED, state.EXCHANGE_INPUT_REQUIRED) and reply:
            protocol.persist_message(final_ctx, "agent", reply_text, rec.task_id)
            if final_ctx != rec.context_id:
                rec.context_id = final_ctx
    except Exception:
        log.debug("hermes-a2a-ui: reply persistence failed", exc_info=True)
    state.hub.publish("task.update", {"exchange_id": rec.exchange_id, "state": rec.state})


def _fail(rec, kind: str, message: str, http_status: Optional[int] = None,
          redirect: Optional[dict] = None) -> None:
    from . import safety
    from . import state

    # Error text can quote peer-supplied content (e.g. a JSON-RPC error echoing our
    # Authorization header): mask before it lands on the record — the record feeds the
    # API view, events, and any future disk/log surface.
    safe_message = safety.mask_text(str(message or ""), safety.known_secrets())
    with _transition(rec) as target:
        if target is None:
            return
        target.state = state.EXCHANGE_FAILED
        target.error = {"kind": kind, "message": safe_message}
        if redirect:
            target.redirect = dict(redirect)
        target.finished_iso = state.iso_now()
        target.duration_ms = round((time.time() - target._started) * 1000, 1)
        if http_status is not None:
            target.http_status = http_status
    state.hub.publish("task.update", {"exchange_id": rec.exchange_id, "state": rec.state, "error_kind": kind})


def cancel_exchange(exchange_id: str) -> Optional[dict]:
    """Stop waiting on an exchange. The peer's ``tasks/cancel`` is attempted only when the
    exchange learned a JSONRPC interface from the peer's card and knows its remote task id;
    regardless of the peer's answer the local terminal state becomes ``canceled``."""
    from . import state

    rec = state.exchanges.get(exchange_id)
    if rec is None:
        return None
    if rec.state in state.TERMINAL_EXCHANGE_STATES:
        return {"canceled": False, "reason": f"exchange already {rec.state}", "exchange": rec.view()}

    remote_attempted = False
    if rec._rpc_url and rec._remote_task_id and isinstance(rec._card, dict):
        remote_attempted = True
        try:
            from . import peerwire

            protocol, _security = _modules()
            body = {"jsonrpc": "2.0", "id": protocol.new_task_id(), "method": "CancelTask",
                    "params": {"id": rec._remote_task_id, "taskId": rec._remote_task_id}}
            # rec._headers holds the token-scoped set written after token_guard ran while the
            # exchange started (empty Authorization when rpc_url is cross-origin), and the
            # cancel POST rides the same no-redirect path: a cross-origin rpc_url never
            # receives the configured token from here either.
            peerwire.http_post_json(rec._rpc_url, body, rec._headers, CANCEL_TIMEOUT)
        except Exception:
            log.debug("hermes-a2a-ui: remote tasks/cancel failed (ignored)", exc_info=True)

    with _transition(rec) as target:
        if target is None:
            return {"canceled": rec.state == state.EXCHANGE_CANCELED, "exchange": rec.view()}
        target.cancel_requested = True
        target.state = state.EXCHANGE_CANCELED
        target.finished_iso = state.iso_now()
        target.duration_ms = round((time.time() - target._started) * 1000, 1)
        view = target.view()
    state.hub.publish("task.update", {"exchange_id": rec.exchange_id, "state": state.EXCHANGE_CANCELED})
    return {"canceled": True, "remote_cancel_attempted": remote_attempted, "exchange": view}
