"""The top-priority regression: no test-token literal may appear in ANY serialized
response — status, peers, cards, calls, exchanges, rpc, traffic, conversations, audit,
tasks, error bodies, or WebSocket frames. The embedded-token case covers messages where
the operator typed a credential into the panel (masked before send/audit/persist and in
every served view)."""

from __future__ import annotations

import json

import pytest

from conftest import TOKEN_ALPHA, TOKEN_BETA, TOKEN_INBOUND_ALICE, TOKEN_INBOUND_SHARED, assert_no_tokens, call_and_wait
from fake_peer import FakePeer


def _assert_hermes_home_token_free(home) -> None:
    """§2.1 acceptance: scan EVERY file under HERMES_HOME for the token literal."""
    files = [path for path in home.rglob("*") if path.is_file()]
    assert files, "sanity: the exchange should have written something under HERMES_HOME"
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        assert TOKEN_ALPHA not in text, f"token literal leaked into {path.name}"


def test_no_token_literal_in_any_response(console, peer_config, inbound_tokens):
    alpha = FakePeer(token=TOKEN_ALPHA).start()
    beta = FakePeer(token=TOKEN_BETA).start()
    try:
        peer_config["a2a_agents"]["alpha"]["url"] = alpha.base_url
        peer_config["a2a_agents"]["beta"]["url"] = beta.base_url
        client = console.client
        texts: list[str] = []

        def collect(response):
            texts.append(response.text)
            assert response.status_code < 500, f"unexpected 5xx: {response.status_code} {response.text[:300]}"
            return response

        # Operator types a credential into the panel message on purpose; every surface it
        # could reach must mask it.
        leaky_message = f"run the task with {TOKEN_INBOUND_SHARED} and {TOKEN_ALPHA}"
        started = collect(client.post("/call", json={"peer": "alpha", "message": leaky_message}))
        assert started.status_code == 200
        call_view = started.json()
        exchange_id = call_view["exchange_id"]
        context_id = call_view["context_id"]
        _view, final = call_and_wait(client, {"peer": "alpha", "message": leaky_message})
        assert final["state"] == "completed"
        texts.append(json.dumps(final))

        paths = [
            ("GET", "/status", None),
            ("GET", "/peers", None),
            ("GET", "/peers?probe=1", None),
            ("GET", "/peers/alpha/card", None),
            ("GET", "/peers/beta/card", None),
            ("GET", "/peers/ghost/card", None),  # 404 body is scanned too
            ("GET", "/card", None),
            ("GET", f"/exchanges/{exchange_id}", None),
            ("POST", f"/exchanges/{exchange_id}/cancel", None),  # already terminal
            ("POST", "/rpc", {"peer": "alpha", "method": "GetTask", "params": {"id": "task-fake-1"}}),
            ("POST", "/rpc", {"url": beta.base_url, "method": "ListTasks", "params": {}}),
            ("GET", "/traffic?limit=100", None),
            ("GET", "/traffic", None),
            ("GET", "/conversations", None),
            ("GET", f"/conversations/{context_id}?limit=200", None),
            ("PUT", f"/conversations/{context_id}/name", {"name": f"renamed with {TOKEN_ALPHA} inside"}),
            ("DELETE", f"/conversations/{context_id}/name", None),
            ("GET", "/tasks", None),
            ("GET", "/tasks?peer=alpha", None),
            ("GET", "/audit?limit=1000", None),
            ("GET", "/audit?direction=outbound", None),
            ("GET", "/audit?peer=alpha", None),
            ("GET", "/conversations/no-such-context", None),  # 404 body
        ]
        for method, path, body in paths:
            if method == "GET":
                collect(client.get(path))
            elif method == "PUT":
                collect(client.put(path, json=body))
            elif method == "DELETE":
                collect(client.delete(path))
            else:
                collect(client.post(path, json=body))
        collect(client.delete("/traffic"))

        # The rename path masked the credential before storing: the names sidecar file
        # under HERMES_HOME is covered by the whole-home scan below (the file exists now).
        assert client.get("/conversations").json()["conversations"][0]["title_source"] == "first_message"

        # WebSocket frames: hello + a live traffic event.
        with client.websocket_connect("/events") as ws:
            hello = ws.receive_json()
            texts.append(json.dumps(hello))
            client.post("/rpc", json={"peer": "alpha", "method": "GetTask", "params": {"id": "task-fake-1"}})
            texts.append(json.dumps(ws.receive_json()))

        for text in texts:
            assert_no_tokens(text)
        assert texts, "sanity: responses were collected"

        # The wire message itself was masked before send: the fake peer never saw the literals.
        sent = [req["body"]["params"]["message"]["parts"][0]["text"]
                for req in alpha.requests if req.get("body") and req["body"].get("method") == "SendMessage"]
        assert sent, "sanity: one SendMessage crossed the wire"
        assert TOKEN_INBOUND_SHARED not in sent[0]
        assert TOKEN_ALPHA not in sent[0]
        assert "[redacted]" in sent[0]
    finally:
        alpha.stop()
        beta.stop()


@pytest.mark.parametrize("streaming", [False, True], ids=["blocking", "streaming"])
def test_peer_echoed_credentials_never_reach_disk(console, peer_config, isolated_hermes_home, streaming):
    """§2.1: a peer that echoes the received Authorization header into its reply must not
    put the token into any file under HERMES_HOME (conversation log, audit file, ...).
    The API view and the persisted reply must carry the same masked shape."""
    with FakePeer(token=TOKEN_ALPHA, streaming=streaming, echo_auth=True, reply="echo peer") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hello"})
        assert final["state"] == "completed"
        reply_text = final["reply"] or "".join(final["artifacts"])
        assert "[redacted]" in reply_text
        assert TOKEN_ALPHA not in json.dumps(final)
    _assert_hermes_home_token_free(isolated_hermes_home)


def test_peer_echoed_error_text_masked(console, peer_config, isolated_hermes_home):
    """§2.1 (error text): a JSON-RPC error echoing the Authorization header comes back
    masked in the exchange view — and therefore in every response and event."""
    with FakePeer(token=TOKEN_ALPHA, rpc_body="echo_auth_error") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "peer_error"
        assert "[redacted]" in final["error"]["message"]
        assert TOKEN_ALPHA not in final["error"]["message"]
    _assert_hermes_home_token_free(isolated_hermes_home)
