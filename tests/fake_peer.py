"""A configurable fake A2A v1.0 agent for tests.

Stdlib ``http.server`` bound to 127.0.0.1 on an ephemeral port — the only network the
tests ever touch. Behaviors are toggled per instance:

- ``token``: require ``Authorization: Bearer <token>`` on every route (401 otherwise)
- ``streaming``: card advertises streaming; ``SendStreamingMessage`` answers SSE
- ``delay`` / ``frame_delay``: slow responses (timeouts / mid-stream cancel)
- ``rpc_status``: answer every POST with a raw HTTP status (401 / 429)
- ``rpc_body``: ``"ok"`` | ``"bad_json"`` | ``"rpc_error"`` | ``"echo_auth_error"``
- ``card_kind``: ``"ok"`` | ``"bad_json"`` | ``"malformed"`` (missing required fields)
  | ``"observed"`` (legal v1.0 card with the version only on its interfaces)
- ``state`` / ``reply``: the Task state and text a ``SendMessage`` returns
- ``stream_shape``: ``"default"`` | ``"observed"`` — observed replays the four-frame shape
  captured from a real streaming v1.0 peer: no status frame carries a message and the
  answer arrives only via ``artifactUpdate``
- ``artifact_reply``: text used for artifacts / ``artifactUpdate`` frames (defaults to
  ``reply``) — lets the status message and the artifact carry different texts
- ``final_status_message``: attach ``reply`` as the terminal status frame's message
  (streaming default shape)
- ``artifact_only``: the blocking ``SendMessage`` result omits the status message, so the
  answer exists only as a task artifact
- ``repeat_artifact``: observed stream emits the artifact frame twice (same text)
- ``cancel_ok``: whether ``CancelTask`` succeeds (else a -32002 JSON-RPC error)
- ``echo_auth``: append the received ``Authorization`` header to reply texts (blocking
  and streaming) — the token-leak probe: a peer echoing credentials into content
- ``redirect_to``: answer every route with a 3xx to this Location (GET: 302; POST:
  ``post_redirect_status``, default 302) — the redirect-safety probe
- ``post_redirect_to``: like ``redirect_to`` but for POST routes only, so a peer can
  serve its card normally and still answer the JSON-RPC POST with a redirect
- ``card_override``: serve this exact card dict on the well-known card paths (used to
  point a card's JSONRPC interface at another origin — the token-scope probe)

Every request is recorded in ``.requests`` (path, headers, parsed body) so tests can
assert on what actually crossed the wire.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def observed_v10_card(base_url: str) -> dict:
    """A legal v1.0 card in the layout real peers ship: no top-level ``protocolVersion`` —
    the version is declared on ``supportedInterfaces`` entries only. Addresses stay
    loopback / document-reserved."""
    return {
        "name": "example-agent",
        "description": "peer agent card (field-observed shape fixture)",
        "url": base_url + "/",
        "provider": {"organization": "Example Org", "url": "https://example.com"},
        "version": "0.9.2",
        "capabilities": {"streaming": True, "pushNotifications": False,
                         "stateTransitionHistory": False},
        "security": ["none"],
        "securitySchemes": {"none": {"type": "noAuth"}},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [
            {"id": "chat", "name": "chat", "description": "answer questions", "tags": ["chat"]},
            {"id": "research", "name": "research", "description": "look things up", "tags": ["research"]},
        ],
        "supportedInterfaces": [
            {"protocolBinding": "JSONRPC", "url": base_url + "/", "protocolVersion": "1.0"},
        ],
    }


def make_card(base_url: str, *, streaming: bool = False, name: str = "fake-agent",
              missing: tuple = (), version: str = "1.0") -> dict:
    card = {
        "name": name,
        "description": "fake peer for tests",
        "url": base_url + "/",
        "version": "1.0.0",
        "protocolVersion": version,
        "supportedInterfaces": [
            {"url": base_url + "/", "protocolBinding": "JSONRPC", "protocolVersion": version},
        ],
        "capabilities": {"streaming": streaming, "pushNotifications": False,
                         "stateTransitionHistory": False},
        "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "echo", "name": "echo", "description": "echoes back", "tags": ["echo"]}],
    }
    for field in missing:
        card.pop(field, None)
    return card


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence the stderr access log
        pass

    @property
    def peer(self):
        return self.server.peer

    def _authorized(self) -> bool:
        token = self.peer.token
        if not token:
            return True
        return self.headers.get("Authorization") == f"Bearer {token}"

    def _send_json(self, code: int, payload) -> None:
        body = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode("utf-8")
        self.send_response(code)
        for key, value in (("Content-Type", "application/json"), ("Content-Length", str(len(body)))):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(bytes(body))

    def _send_redirect(self, status: int, location: str) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        peer = self.peer
        if peer.redirect_to:
            return self._send_redirect(302, peer.redirect_to)
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            peer.requests.append({"path": path, "headers": dict(self.headers.items()), "body": None})
            if peer.card_delay:
                time.sleep(peer.card_delay)
            if not self._authorized():
                return self._send_json(401, {"error": "unauthorized"})
            if peer.card_override is not None:
                return self._send_json(200, peer.card_override)
            if peer.card_kind == "bad_json":
                return self._send_json(200, b"{not json at all")
            if peer.card_kind == "malformed":
                return self._send_json(200, make_card(peer.base_url, missing=("name", "description")))
            if peer.card_kind == "observed":
                return self._send_json(200, observed_v10_card(peer.base_url))
            return self._send_json(200, make_card(peer.base_url, streaming=peer.streaming))
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        peer = self.peer
        # Drain the request body BEFORE any answer, 401 included: closing a socket that still
        # holds unread data resets the connection on Windows (WinError 10053) and the client
        # loses the response it was about to read — about 2% of undrained 401s under load.
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if not self._authorized():
            return self._send_json(401, {"error": "unauthorized"})
        try:
            request = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            request = {}
        peer.requests.append({"path": self.path, "headers": dict(self.headers.items()), "body": request})
        if peer.post_redirect_to:
            # Redirect only after draining the request body: answering before the
            # client's bytes are read can RST the connection mid-response.
            return self._send_redirect(peer.post_redirect_status, peer.post_redirect_to)
        if peer.redirect_to:
            return self._send_redirect(peer.post_redirect_status, peer.redirect_to)
        if peer.rpc_status is not None:
            return self._send_json(peer.rpc_status, {"error": "raw status"})
        if peer.delay:
            time.sleep(peer.delay)
        if peer.rpc_body == "bad_json":
            return self._send_json(200, b"<<<not json>>>")
        if peer.rpc_body == "echo_auth_error":
            return self._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"),
                                         "error": {"code": -32050,
                                                   "message": f"rejected credential {self.headers.get('Authorization')}"}})
        if peer.rpc_body == "rpc_error":
            return self._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"),
                                         "error": {"code": -32000, "message": "nope"}})
        method = request.get("method", "")
        handler_map = {
            "SendMessage": FakePeer._rpc_send,
            "SendStreamingMessage": FakePeer._rpc_stream,
            "CancelTask": FakePeer._rpc_cancel,
            "ListTasks": FakePeer._rpc_list_tasks,
            "GetTask": FakePeer._rpc_get_task,
        }
        peer_method = handler_map.get(method)
        if peer_method is None:
            return self._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"),
                                         "error": {"code": -32601, "message": f"method not found: {method}"}})
        peer_method(peer, self, request)


class FakePeer:
    """Run one fake peer: ``peer = FakePeer(...); peer.start(); ... peer.stop()``."""

    def __init__(self, *, token: str | None = None, streaming: bool = False, reply: str = "fake reply",
                 state: str = "TASK_STATE_COMPLETED", delay: float = 0.0, frame_delay: float = 0.0,
                 card_delay: float = 0.0, rpc_status: int | None = None, rpc_body: str = "ok",
                 card_kind: str = "ok", stream_shape: str = "default", artifact_reply: str | None = None,
                 final_status_message: bool = False, artifact_only: bool = False,
                 repeat_artifact: bool = False, cancel_ok: bool = True, echo_auth: bool = False,
                 redirect_to: str = "", post_redirect_status: int = 302,
                 post_redirect_to: str = "", card_override: dict | None = None):
        self.token = token
        self.streaming = streaming
        self.reply = reply
        self.state = state
        self.delay = delay
        self.frame_delay = frame_delay
        self.card_delay = card_delay
        self.rpc_status = rpc_status
        self.rpc_body = rpc_body
        self.card_kind = card_kind
        self.stream_shape = stream_shape
        self.artifact_reply = artifact_reply
        self.final_status_message = final_status_message
        self.artifact_only = artifact_only
        self.repeat_artifact = repeat_artifact
        self.cancel_ok = cancel_ok
        self.echo_auth = echo_auth
        self.redirect_to = redirect_to
        self.post_redirect_status = post_redirect_status
        self.post_redirect_to = post_redirect_to
        self.card_override = card_override
        self.base_url = ""
        self.requests: list[dict] = []
        self._server: ThreadingHTTPServer | None = None

    # -- lifecycle ------------------------------------------------------------
    def start(self) -> "FakePeer":
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._server.peer = self
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, name="fake-a2a-peer", daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc_info):
        self.stop()

    # -- JSON-RPC handlers ------------------------------------------------------
    def _echo(self, handler) -> str:
        if not self.echo_auth:
            return ""
        return f"\n(received auth: {handler.headers.get('Authorization', '')})"

    def _message_text(self, request: dict) -> str:
        message = (request.get("params") or {}).get("message") or {}
        return "".join(part.get("text", "") for part in message.get("parts", []) if isinstance(part, dict))

    def _task(self, request: dict, state: str | None = None, reply: str | None = None,
              task_id: str = "task-fake-1", extra: str = "") -> dict:
        message = (request.get("params") or {}).get("message") or {}
        context_id = message.get("contextId", "ctx-fake")
        state = state or self.state
        reply = self.reply if reply is None else reply
        artifact_text = reply if self.artifact_reply is None else self.artifact_reply
        task: dict = {"id": task_id, "contextId": context_id,
                      "status": {"state": state, "timestamp": "2026-01-01T00:00:00.000Z"}}
        if reply and state in ("TASK_STATE_COMPLETED", "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_WORKING") \
                and not self.artifact_only:
            task["status"]["message"] = {"role": "ROLE_AGENT", "contextId": context_id, "messageId": "m-fake-1",
                                         "parts": [{"text": reply + extra, "mediaType": "text/plain"}]}
        if state == "TASK_STATE_COMPLETED" and artifact_text:
            task["artifacts"] = [{"artifactId": "artifact-fake-1",
                                  "parts": [{"text": artifact_text + extra, "mediaType": "text/plain"}]}]
        return task

    def _rpc_send(self, handler, request: dict) -> None:
        task = self._task(request, extra=self._echo(handler))
        handler._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"), "result": {"task": task}})

    def _rpc_stream(self, handler, request: dict) -> None:
        if self.stream_shape == "observed":
            return self._rpc_stream_observed(handler, request)
        request_id = request.get("id")
        artifact_text = self.reply if self.artifact_reply is None else self.artifact_reply
        task = self._task(request, state="TASK_STATE_SUBMITTED", reply="")
        frames: list[str] = []

        def frame(payload: dict) -> None:
            frames.append("data: " + json.dumps({"jsonrpc": "2.0", "id": request_id, "result": payload},
                                                ensure_ascii=False) + "\n\n")

        frame({"task": task})
        frame({"statusUpdate": {"taskId": task["id"], "contextId": task["contextId"],
                                "status": {"state": "TASK_STATE_WORKING", "timestamp": ""}}})
        frame({"statusUpdate": {"taskId": task["id"], "contextId": task["contextId"],
                                "status": {"state": "TASK_STATE_WORKING", "timestamp": "",
                                           "message": {"role": "ROLE_AGENT", "messageId": "m-2",
                                                       "parts": [{"text": "working on it", "mediaType": "text/plain"}]}}}})
        frame({"artifactUpdate": {"taskId": task["id"], "contextId": task["contextId"],
                                  "artifact": {"artifactId": "artifact-fake-1",
                                               "parts": [{"text": artifact_text + self._echo(handler),
                                                          "mediaType": "text/plain"}]}}})
        final_status = {"state": self.state, "timestamp": ""}
        if self.final_status_message:
            final_status["message"] = {"role": "ROLE_AGENT", "messageId": "m-final",
                                       "parts": [{"text": self.reply, "mediaType": "text/plain"}]}
        frame({"statusUpdate": {"taskId": task["id"], "contextId": task["contextId"],
                                "status": final_status}})
        frames.append(": done\n\n")
        self._send_sse(handler, frames)

    def _rpc_stream_observed(self, handler, request: dict) -> None:
        """Replay of the frame shape captured from a real streaming v1.0 peer: the
        submitted/working/completed status frames carry no message and the answer only
        arrives as an ``artifactUpdate`` (no name, no last-chunk flag)."""
        request_id = request.get("id")
        message = (request.get("params") or {}).get("message") or {}
        context_id = message.get("contextId", "ctx-fake")
        task_id = "task-fake-1"
        frames: list[str] = []

        def frame(payload: dict) -> None:
            frames.append("data: " + json.dumps({"jsonrpc": "2.0", "id": request_id, "result": payload},
                                                ensure_ascii=False) + "\n\n")

        frame({"task": {"id": task_id, "contextId": context_id,
                        "status": {"state": "TASK_STATE_SUBMITTED", "timestamp": ""}}})
        frame({"statusUpdate": {"taskId": task_id, "contextId": context_id,
                                "status": {"state": "TASK_STATE_WORKING", "timestamp": ""}}})
        artifact = {"artifactId": "artifact-fake-1",
                    "parts": [{"text": self.reply + self._echo(handler), "mediaType": "text/plain"}]}
        frame({"artifactUpdate": {"taskId": task_id, "contextId": context_id, "artifact": artifact}})
        if self.repeat_artifact:
            frame({"artifactUpdate": {"taskId": task_id, "contextId": context_id,
                                      "artifact": {"artifactId": "artifact-fake-2",
                                                   "parts": [dict(artifact["parts"][0])]}}})
        frame({"statusUpdate": {"taskId": task_id, "contextId": context_id,
                                "status": {"state": self.state, "timestamp": ""}}})
        frames.append(": done\n\n")
        self._send_sse(handler, frames)

    def _send_sse(self, handler, frames: list[str]) -> None:
        handler.send_response(200)
        for key, value in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache")):
            handler.send_header(key, value)
        handler.end_headers()
        for chunk in frames:
            if self.frame_delay:
                time.sleep(self.frame_delay)
            handler.wfile.write(chunk.encode("utf-8"))
            handler.wfile.flush()

    def _rpc_cancel(self, handler, request: dict) -> None:
        task_id = (request.get("params") or {}).get("id") or (request.get("params") or {}).get("taskId")
        if not self.cancel_ok:
            return handler._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"),
                                         "error": {"code": -32002, "message": "task not cancelable"}})
        task = self._task(request, state="TASK_STATE_CANCELED", reply="", task_id=task_id or "task-fake-1")
        handler._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"), "result": {"task": task}})

    def _rpc_list_tasks(self, handler, request: dict) -> None:
        handler._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"),
                              "result": {"tasks": [self._task(request)], "nextPageToken": "", "totalSize": 1}})

    def _rpc_get_task(self, handler, request: dict) -> None:
        task_id = (request.get("params") or {}).get("id") or (request.get("params") or {}).get("taskId")
        handler._send_json(200, {"jsonrpc": "2.0", "id": request.get("id"),
                              "result": self._task(request, task_id=task_id or "task-fake-1")})
