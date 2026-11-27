"""Call exchange lifecycle: completion, input-required, HTTP errors, timeout, peer
JSON-RPC errors, and outbound redaction parity with the built-in tools."""

from __future__ import annotations

from conftest import TOKEN_ALPHA, call_and_wait, wait_terminal
from fake_peer import FakePeer


def _wire_message(peer):
    sent = [r["body"] for r in peer.requests if r.get("body") and r["body"].get("method") == "SendMessage"]
    assert sent, "no SendMessage reached the fake peer"
    return sent[0]


def test_call_completed(console, peer_config):
    with FakePeer(token=TOKEN_ALPHA) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        response = console.client.post("/call", json={"peer": "alpha", "message": "hello peer"})
        assert response.status_code == 200
        view = response.json()
        assert view["exchange_id"].startswith("xchg-")
        assert view["context_id"].startswith("ctx-")
        assert view["task_id"].startswith("task-")
        final = wait_terminal(console.client, view["exchange_id"])
        assert final["state"] == "completed"
        assert final["reply"] == "fake reply"
        assert final["artifacts"] == ["fake reply"]
        assert final["http_status"] == 200
        # Auth header injected; context id carried into the v1.0 Message.
        authed = [r for r in peer.requests if r["headers"].get("Authorization") == f"Bearer {TOKEN_ALPHA}"]
        assert authed
        body = _wire_message(peer)
        assert body["params"]["message"]["contextId"] == view["context_id"]


def test_call_input_required(console, peer_config):
    with FakePeer(state="TASK_STATE_INPUT_REQUIRED", reply="what size?") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "order"})
        assert final["state"] == "input-required"
        assert final["reply"] == "what size?"


def test_call_auth_rejected(console, peer_config):
    # Peer expects a different token than configured -> 401 surfaces as an auth failure
    # with a token-free message.
    with FakePeer(token="not-the-configured-token-99") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "auth"
        assert "401" in final["error"]["message"]
        assert TOKEN_ALPHA not in final["error"]["message"]


def test_call_rate_limited(console, peer_config):
    with FakePeer(rpc_status=429) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "rate_limited"


def test_call_timeout(console, peer_config):
    with FakePeer(delay=3.0) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        peer_config["a2a_agents"]["alpha"]["timeout"] = 1
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "timeout"


def test_call_peer_jsonrpc_error(console, peer_config):
    with FakePeer(rpc_body="rpc_error") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "peer_error"
        assert "nope" in final["error"]["message"]


def test_call_peer_bad_json(console, peer_config):
    with FakePeer(rpc_body="bad_json") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "bad_response"


def test_call_redacts_credentials_outbound(console, peer_config):
    with FakePeer() as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        message = "deploy with sk-live-abcdef1234567890ghi and mention tok-alpha-peer-a1b2c3d4e5f6"
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": message})
        assert final["state"] == "completed"
        wire_text = _wire_message(peer)["params"]["message"]["parts"][0]["text"]
        assert "sk-live-abcdef1234567890ghi" not in wire_text  # built-in egress redaction
        assert "tok-alpha-peer-a1b2c3d4e5f6" not in wire_text  # console mask of a configured token
        assert "[redacted]" in wire_text


def test_call_context_id_continues_exchange(console, peer_config):
    with FakePeer() as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        first = console.client.post("/call", json={"peer": "alpha", "message": "one"}).json()
        wait_terminal(console.client, first["exchange_id"])
        second = console.client.post("/call", json={"peer": "alpha", "message": "two",
                                                    "context_id": first["context_id"]}).json()
        wait_terminal(console.client, second["exchange_id"])
        assert second["context_id"] == first["context_id"]
        sent = [r["body"] for r in peer.requests if r.get("body") and r["body"].get("method") == "SendMessage"]
        assert sent[1]["params"]["message"]["contextId"] == first["context_id"]


def test_call_malformed_input(console, peer_config):
    client = console.client
    assert client.post("/call", json={"peer": "alpha"}).status_code == 422  # message required
    assert client.post("/call", json={"peer": "alpha", "message": ""}).status_code == 422
    assert client.post("/call", json={"peer": "ghost", "message": "x"}).status_code == 404
