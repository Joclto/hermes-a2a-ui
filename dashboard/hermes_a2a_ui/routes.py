"""Route assembly for the hermes-a2a-ui backend (mounted at ``/api/plugins/hermes-a2a-ui/``).

Conventions:

- Handlers that touch the network are plain ``def`` (FastAPI runs them on the worker
  threadpool; the event loop is never blocked).
- Malformed input -> FastAPI's 4xx validation errors. Policy violations -> 400 with a
  reason. Missing resources -> 404. A missing built-in platform plugin -> 200 with
  ``{"available": false, "reason": ...}`` — never a 500. The removed live inbound task
  endpoints answer the same structured degradation.
- Peer HTTP statuses are surfaced as structured ``ok: false`` payloads, NOT as 401/429
  responses (the dashboard's own auth layer owns those codes on this mount).
- No response body, log line, or event ever contains a credential value: peers expose
  ``auth_configured`` booleans, and peer-supplied strings pass ``safety.mask_json``.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import PLUGIN_ID, PLUGIN_VERSION, PluginUnavailable
from . import exchange, localstate, peers, peerhttp, peerwire, safety, state

log = logging.getLogger(__name__)

router = APIRouter()

# The JSON-RPC methods the raw console may forward. Streaming methods are deliberately
# absent — streaming belongs to ``POST /call`` (a raw SSE stream cannot answer over REST).
_RPC_METHODS = {
    "SendMessage", "message/send",
    "GetTask", "tasks/get",
    "ListTasks", "tasks/list",
    "CancelTask", "tasks/cancel",
    "CreateTaskPushNotificationConfig", "tasks/pushNotificationConfig/create",
    "GetTaskPushNotificationConfig", "tasks/pushNotificationConfig/get",
    "ListTaskPushNotificationConfigs", "tasks/pushNotificationConfig/list",
    "DeleteTaskPushNotificationConfig", "tasks/pushNotificationConfig/delete",
}
RPC_DEFAULT_TIMEOUT = 30
TRAFFIC_DEFAULT_LIMIT = 200
TRAFFIC_MAX_LIMIT = 1000


class CallBody(BaseModel):
    peer: str = Field(min_length=1, description="Configured peer name or a full http(s) URL")
    message: str = Field(min_length=1)
    context_id: str = ""


class DiscoverBody(BaseModel):
    url: str = Field(min_length=1)


class RpcBody(BaseModel):
    method: str = Field(min_length=1)
    params: dict = Field(default_factory=dict)
    peer: str = ""
    url: str = ""
    timeout: int = Field(default=RPC_DEFAULT_TIMEOUT, ge=1, le=600)


def _unavailable(exc: PluginUnavailable) -> dict:
    return {"available": False, "reason": exc.detail}


def _rpc_response_body(resp: Any, rpc_url: str, method: str, request_body: dict,
                       http_status: int, latency_ms: float, ts: str,
                       redirect_payload: Optional[dict] = None,
                       redirect_message: str = "") -> dict:
    """Build the console reply + traffic record for one /rpc exchange (both masked)."""
    secrets = safety.known_secrets()
    if redirect_payload is not None:
        # Temporary target answered 3xx: structured result, no follow-up request happened.
        error_body = {"code": -32603, "message": redirect_message}
        response_value: Any = {"error": error_body}
        payload = {"ok": False, "http_status": http_status, "redirect": redirect_payload,
                   "error": error_body}
    elif isinstance(resp, dict) and "error" not in resp:
        masked_result = safety.mask_json(resp.get("result"), secrets)
        response_value = masked_result
        payload = {"ok": True, "http_status": http_status, "result": masked_result}
    else:
        error = resp.get("error") if isinstance(resp, dict) else {"code": -32603,
                                                                  "message": f"peer returned a non-object response ({type(resp).__name__})"}
        masked_error = safety.mask_json(error, secrets)
        response_value = {"error": masked_error}
        payload = {"ok": False, "http_status": http_status, "error": masked_error}
    record = {
        "ts": ts,
        "target": peers.peer_label_for_url(rpc_url),
        "method": method,
        "http_status": http_status,
        "latency_ms": round(latency_ms, 1),
        "request": safety.mask_json(request_body, secrets),
        "response": response_value,
        "findings": [],
    }
    if redirect_payload is not None:
        record["redirect"] = redirect_payload
    state.traffic.add(record)
    state.hub.publish("traffic.new", {"target": record["target"], "method": record["method"],
                                      "http_status": record["http_status"], "ts": record["ts"]})
    return payload


# --- Status / local card --------------------------------------------------------------------

@router.get("/status")
def status() -> dict:
    return localstate.status_payload(PLUGIN_VERSION)


@router.get("/card")
def local_card() -> dict:
    try:
        return localstate.local_card()
    except PluginUnavailable as exc:
        return _unavailable(exc)


# --- Peers -----------------------------------------------------------------------------------

@router.get("/peers")
def list_peers(probe: bool = False) -> dict:
    try:
        return peers.list_peers(probe=probe)
    except PluginUnavailable as exc:
        return _unavailable(exc)


@router.get("/peers/{name}/card")
def peer_card(name: str) -> dict:
    try:
        peer = peers.resolve_peer_ref(name)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown peer '{name}'")
    except PluginUnavailable as exc:
        return _unavailable(exc)
    except safety.UrlPolicyError as exc:
        raise HTTPException(status_code=400, detail=exc.detail)
    try:
        from .peerhttp import PeerRedirected

        headers = peerwire.auth_header(peer.get("auth") or {})
        card = peers.fetch_card(str(peer.get("url") or ""), headers, 15)
    except PeerRedirected as exc:
        return _redirected(exc, {"available": True, "name": name, "reachable": False})
    except PluginUnavailable as exc:
        return _unavailable(exc)
    except Exception as exc:
        kind, message = peers.error_kind(exc)
        return {"available": True, "name": name, "reachable": False,
                "error": {"kind": kind, "message": message}}
    secrets = safety.known_secrets()
    # Every peer-supplied value is masked before it enters the response body: a hostile
    # card may echo the Authorization header we sent into any of its fields.
    return {"available": True, "name": name, "reachable": True,
            "card": safety.mask_json(card, secrets),
            "summary": safety.mask_json(peers.card_summary(str(peer.get("url") or ""), card), secrets),
            "findings": safety.mask_json(peers.card_findings(card), secrets)}


def _redirected(exc, base: dict) -> dict:
    """Structured 3xx result (status + Location host; never followed — any peer)."""
    return {**base, "redirect": exc.payload(),
            "error": {"kind": "redirected", "message": exc.message()}}


@router.post("/discover")
def discover(body: DiscoverBody) -> dict:
    try:
        safety.guard_temporary_url(body.url)
    except safety.UrlPolicyError as exc:
        raise HTTPException(status_code=400, detail=exc.detail)
    try:
        from .peerhttp import PeerRedirected

        card = peers.fetch_card(body.url, {}, 15)  # ad-hoc: no credentials, no redirects
    except PeerRedirected as exc:
        return _redirected(exc, {"available": True, "url": body.url, "reachable": False})
    except PluginUnavailable as exc:
        return _unavailable(exc)
    except Exception as exc:
        kind, message = peers.error_kind(exc)
        return {"available": True, "url": body.url, "reachable": False,
                "error": {"kind": kind, "message": message}}
    secrets = safety.known_secrets()
    # Same mask as the peer card endpoint: the hostile-card echo rule has no exceptions,
    # ad-hoc discovery included.
    return {"available": True, "url": body.url, "reachable": True,
            "card": safety.mask_json(card, secrets),
            "summary": safety.mask_json(peers.card_summary(body.url, card), secrets),
            "findings": safety.mask_json(peers.card_findings(card), secrets),
            "note": "discovery sends no credentials and never writes config"}


# --- Exchanges --------------------------------------------------------------------------------

@router.post("/call")
def call(body: CallBody) -> dict:
    try:
        peer = peers.resolve_peer_ref(body.peer)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown peer '{body.peer}'")
    except PluginUnavailable as exc:
        return _unavailable(exc)
    except safety.UrlPolicyError as exc:
        raise HTTPException(status_code=400, detail=exc.detail)
    try:
        exchange.preflight()  # fail the POST here with available:false, not inside the worker
    except PluginUnavailable as exc:
        return _unavailable(exc)
    return exchange.start_exchange(body.peer, peer, body.message, body.context_id)


@router.get("/exchanges/{exchange_id}")
def get_exchange(exchange_id: str) -> dict:
    rec = state.exchanges.get(exchange_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"unknown exchange '{exchange_id}'")
    return rec.view()


@router.post("/exchanges/{exchange_id}/cancel")
def cancel_exchange_route(exchange_id: str) -> dict:
    try:
        result = exchange.cancel_exchange(exchange_id)
    except PluginUnavailable as exc:
        return _unavailable(exc)
    if result is None:
        raise HTTPException(status_code=404, detail=f"unknown exchange '{exchange_id}'")
    return result


# --- Raw JSON-RPC console ---------------------------------------------------------------------

@router.post("/rpc")
def rpc(body: RpcBody) -> dict:
    method = body.method.strip()
    if method not in _RPC_METHODS:
        raise HTTPException(status_code=400, detail=(
            f"method {method!r} is not an allowed A2A JSON-RPC method; allowed: "
            + ", ".join(sorted(_RPC_METHODS))
            + ("; streaming belongs to POST /call" if "stream" in method.lower() else "")))
    if not body.peer and not body.url:
        raise HTTPException(status_code=422, detail="provide 'peer' (configured name) or 'url'")
    if body.peer and body.url:
        raise HTTPException(status_code=422, detail="provide either 'peer' or 'url', not both")
    try:
        peer = peers.resolve_peer_ref(body.peer or body.url)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown peer '{body.peer}'")
    except PluginUnavailable as exc:
        return _unavailable(exc)
    except safety.UrlPolicyError as exc:
        raise HTTPException(status_code=400, detail=exc.detail)
    try:
        protocol, _security = exchange.preflight()
    except PluginUnavailable as exc:
        return _unavailable(exc)
    request_body = {"jsonrpc": "2.0", "id": protocol.new_task_id(), "method": method,
                    "params": body.params or {}}
    headers = peerwire.auth_header(peer.get("auth") or {})
    target_url = str(peer.get("url") or "")
    timeout = min(int(body.timeout), int(peer.get("timeout") or body.timeout))
    started = time.time()
    ts = state.iso_now()
    try:
        resp = peerwire.http_post_json(target_url, request_body, headers, max(1, timeout))
    except peerhttp.PeerRedirected as exc:
        return _rpc_response_body(None, target_url, method, request_body, exc.status,
                                  (time.time() - started) * 1000, ts,
                                  redirect_payload=exc.payload(), redirect_message=exc.message())
    except PluginUnavailable as exc:
        return _unavailable(exc)
    except Exception as exc:
        from .peers import error_kind

        kind, message = error_kind(exc)
        http_status = int(getattr(exc, "code", 0) or 0)
        return _rpc_response_body({"error": {"code": -32603, "message": message}}, target_url, method,
                                  request_body, http_status, (time.time() - started) * 1000, ts)
    latency_ms = (time.time() - started) * 1000
    return _rpc_response_body(resp if isinstance(resp, dict) else {"error": {"code": -32603, "message": "non-object response"}},
                              target_url, method, request_body, 200, latency_ms, ts)


# --- Traffic ----------------------------------------------------------------------------------

@router.get("/traffic")
def traffic_tail(limit: int = Query(default=TRAFFIC_DEFAULT_LIMIT, ge=1, le=TRAFFIC_MAX_LIMIT)) -> dict:
    records = state.traffic.tail(limit)
    return {"available": True, "count": len(records), "in_ring": len(state.traffic), "records": records}


@router.delete("/traffic")
def traffic_clear() -> dict:
    state.traffic.clear()
    return {"cleared": True}


# --- Conversations -----------------------------------------------------------------------------

@router.get("/conversations")
def conversations() -> dict:
    try:
        return localstate.conversations_list()
    except PluginUnavailable as exc:
        return _unavailable(exc)


@router.get("/conversations/{context_id}")
def conversation(context_id: str, limit: int = Query(default=200, ge=1, le=200)) -> dict:
    try:
        result = localstate.conversation_messages(context_id, limit)
    except PluginUnavailable as exc:
        return _unavailable(exc)
    if not result:
        raise HTTPException(status_code=404, detail=f"no persisted conversation '{context_id}'")
    result["messages"] = safety.mask_json(result.get("messages"), safety.known_secrets())
    return result


class ConversationNameBody(BaseModel):
    name: str = Field(min_length=1)


@router.put("/conversations/{context_id}/name")
def set_conversation_name(context_id: str, body: ConversationNameBody) -> Response:
    from . import names

    if not names.context_id_is_valid(context_id):
        raise HTTPException(status_code=400, detail=(
            "context_id must match ^[A-Za-z0-9_.:-]{1,128}$"))
    try:
        stored = names.set_name(context_id, body.name)
    except names.NameValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except names.NameStoreUnavailable as exc:
        return JSONResponse(status_code=503, content={"ok": False, "available": False, "reason": exc.reason})
    return {"ok": True, "context_id": context_id, "name": stored, "title_source": "custom"}


@router.delete("/conversations/{context_id}/name")
def clear_conversation_name(context_id: str) -> Response:
    from . import names

    if not names.context_id_is_valid(context_id):
        raise HTTPException(status_code=400, detail=(
            "context_id must match ^[A-Za-z0-9_.:-]{1,128}$"))
    try:
        cleared = names.clear_name(context_id)
    except names.NameStoreUnavailable as exc:
        return JSONResponse(status_code=503, content={"ok": False, "available": False, "reason": exc.reason})
    return {"ok": True, "context_id": context_id, "cleared": cleared}


# --- Tasks --------------------------------------------------------------------------------------
# Only the peer form is live. The live inbound task store was removed (catalog rule 9:
# listing/detail/cancel all need the running adapter object and the public plugin surface
# has no path to it); the routes stay so old clients get the structured degradation
# instead of a 404.

@router.get("/tasks")
def tasks(peer: str = "") -> dict:
    if peer:
        try:
            return localstate.peer_tasks(peer)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"unknown peer '{peer}'")
        except PluginUnavailable as exc:
            return _unavailable(exc)
        except safety.UrlPolicyError as exc:
            raise HTTPException(status_code=400, detail=exc.detail)
    return localstate.local_tasks()


@router.get("/tasks/{task_id}")
def task_detail(task_id: str) -> dict:
    return localstate.local_tasks()


@router.post("/tasks/{task_id}/cancel")
def task_cancel(task_id: str) -> dict:
    return {"canceled": False, "available": False,
            "reason": localstate.LOCAL_TASKS_UNAVAILABLE_REASON}


# --- Audit ---------------------------------------------------------------------------------------

@router.get("/audit")
def audit(limit: int = Query(default=200, ge=1, le=1000), direction: str = "", peer: str = "") -> dict:
    try:
        result = localstate.audit_tail(limit, direction=direction.strip(), peer=peer.strip())
    except PluginUnavailable as exc:
        return _unavailable(exc)
    result["records"] = safety.mask_json(result.get("records"), safety.known_secrets())
    return result


# --- Events WebSocket -----------------------------------------------------------------------------

@router.websocket("/events")
async def events(ws: WebSocket) -> None:
    """Optional half-push channel for ``task.update`` / ``traffic.new`` frames.

    Production auth is the dashboard's plugin-route gate on ``/api/plugins/<name>/``;
    REST polling remains the fallback (any socket can drop)."""
    from . import state

    await ws.accept()
    handle = state.hub.subscribe()
    try:
        await ws.send_json({"type": "hello", "plugin": PLUGIN_ID, "version": PLUGIN_VERSION})
        _loop, queue = handle
        while True:
            frame = await queue.get()
            await ws.send_json(frame)
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:
        log.debug("hermes-a2a-ui: /events client failed", exc_info=True)
    finally:
        state.hub.unsubscribe(handle)
        try:
            await ws.close()
        except Exception:
            pass
