"""Call exchange lifecycle: completion, input-required, HTTP errors, timeout, peer
JSON-RPC errors, and outbound redaction parity with the built-in tools."""

from __future__ import annotations

import time

import pytest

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
        # The fake's blocking result repeats the reply inside task artifacts; the view
        # contract serves such an artifact only once (as the reply).
        assert final["artifacts"] == []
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


def test_call_malformed_interface_port_answers_bad_response(console, peer_config):
    """Red-team review F5: ``http.client.InvalidURL`` is not a ``ValueError`` subclass, so
    a card naming its JSONRPC interface with a malformed port (``:evil``) used to fall
    into the catch-all handler and surface the bare class name. It is a
    ``bad_response`` like every other unreadable peer answer, with the same human
    message format."""
    hostile_card = {
        "name": "bad-port-agent",
        "description": "card whose JSONRPC interface port is not a port",
        "protocolVersion": "1.0",
        "supportedInterfaces": [
            {"protocolBinding": "JSONRPC", "url": "http://127.0.0.1:evil/rpc",
             "protocolVersion": "1.0"},
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
    }
    with FakePeer(card_override=hostile_card) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "bad_response"
        assert final["error"]["message"].startswith("peer returned an unreadable response")
        assert final["error"]["message"] != "InvalidURL"


def test_blocking_send_http_exception_is_bad_response(console, peer_config):
    """Unit level: ``http.client.HTTPException`` (InvalidURL included) joins the
    ``bad_response`` branch of ``_blocking_send``'s except chain instead of the bare
    ``Exception`` fallback. (``console`` execs ``dashboard/plugin_api.py`` so the import
    resolves when this file runs alone.)"""
    import http.client

    from hermes_a2a_ui.exchange import ExchangeFailed, _blocking_send

    rec = type("Rec", (), {"http_status": None})()
    with pytest.raises(ExchangeFailed) as excinfo:
        _blocking_send(rec, "http://127.0.0.1:evil/rpc", {"jsonrpc": "2.0"}, {}, 5)
    assert excinfo.value.kind == "bad_response"
    assert excinfo.value.message.startswith("peer returned an unreadable response")
    assert "InvalidURL" in excinfo.value.message
    # the class-level contract: HTTPException is no longer the anonymous fallback
    assert issubclass(http.client.InvalidURL, http.client.HTTPException)
    assert not issubclass(http.client.InvalidURL, ValueError)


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


# Verbatim artifact text from the captured real-peer stream fixture (peer_stream_frames
# reference for this repo): a generic answer with no machine-specific identifiers.
OBSERVED_REPLY = ("模型：glm-5.4（provider: custom，Hermes Agent 运行）。"
                  "思考强度：当前上下文未显式暴露 effort 设置，无法确认具体档位。")


def test_streaming_observed_shape_reply_not_duplicated(console, peer_config, isolated_hermes_home):
    """T1: real streaming peers send status frames without a message and the answer only
    via artifactUpdate. The reply is promoted from the artifact, the artifact is not
    repeated, progress keeps all four events, and the conversation file holds exactly
    the question and the answer."""
    from plugins.platforms.a2a import protocol as a2a_protocol

    with FakePeer(token=TOKEN_ALPHA, streaming=True, stream_shape="observed",
                  reply=OBSERVED_REPLY) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view, final = call_and_wait(console.client, {"peer": "alpha", "message": "peer stream"})
        assert final["state"] == "completed"
        assert final["reply"] == OBSERVED_REPLY
        assert final["artifacts"] == []
        assert [entry["seq"] for entry in final["progress"]] == [1, 2, 3, 4]
        assert [entry["kind"] for entry in final["progress"]] == ["task", "status", "artifact", "status"]
        assert final["progress"][2]["text"] == OBSERVED_REPLY
        entries = a2a_protocol.load_conversation(view["context_id"], limit=0)
        assert [entry["role"] for entry in entries] == ["user", "agent"]
        assert entries[1]["text"] == OBSERVED_REPLY


def test_blocking_artifact_only_reply_not_repeated(console, peer_config):
    """T2: a blocking result carrying the answer only as a task artifact (no status
    message): the artifact is promoted to the reply and not listed again."""
    with FakePeer(artifact_only=True, reply="artifact answer") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "completed"
        assert final["reply"] == "artifact answer"
        assert final["artifacts"] == []


def test_streaming_completed_message_keeps_distinct_artifact(console, peer_config):
    """T3: a terminal status message (B) and a different artifact (A) both survive:
    reply == B, artifacts == [A]."""
    with FakePeer(streaming=True, reply="status message answer",
                  artifact_reply="distinct artifact text", final_status_message=True) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "completed"
        assert final["reply"] == "status message answer"
        assert final["artifacts"] == ["distinct artifact text"]


def test_duplicate_artifact_frames_listed_once(console, peer_config):
    """T4: an artifact text repeated across frames — or identical to the reply taken
    from the status message — is listed at most once; progress still records every
    event."""
    with FakePeer(token=TOKEN_ALPHA, streaming=True, stream_shape="observed",
                  reply="echo answer", repeat_artifact=True) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "completed"
        assert final["reply"] == "echo answer"
        assert final["artifacts"] == []
        assert [entry["kind"] for entry in final["progress"]] == \
            ["task", "status", "artifact", "artifact", "status"]
    with FakePeer(reply="same words", artifact_reply="same words") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "completed"
        assert final["reply"] == "same words"
        assert final["artifacts"] == []


def _conversation_item(client, context_id: str) -> dict:
    listing = client.get("/conversations").json()
    assert listing["available"] is True
    match = next((c for c in listing["conversations"] if c["context_id"] == context_id), None)
    assert match is not None, f"conversation {context_id} missing from the list"
    return match


def test_conversations_list_reports_active_exchange(console, peer_config):
    """T5: while a slow exchange runs, its conversation's list entry carries
    active_exchange_id == the exchange id; after a terminal state the field is ""."""
    with FakePeer(token=TOKEN_ALPHA, delay=3.0) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view = console.client.post("/call", json={"peer": "alpha", "message": "slow please"}).json()
        assert view["exchange_id"].startswith("xchg-")
        # The worker persists the question right after POST /call returns; wait for the
        # conversation row to appear while the exchange is still mid-flight.
        deadline = time.time() + 5.0
        item = None
        while time.time() < deadline:
            listing = console.client.get("/conversations").json()
            item = next((c for c in listing["conversations"] if c["context_id"] == view["context_id"]), None)
            if item is not None:
                break
            time.sleep(0.05)
        assert item is not None, "conversation did not appear while the exchange ran"
        assert item["active_exchange_id"] == view["exchange_id"]
        final = wait_terminal(console.client, view["exchange_id"])
        assert final["state"] == "completed"
        assert _conversation_item(console.client, view["context_id"])["active_exchange_id"] == ""


def test_active_exchange_id_only_for_running_exchange(console, peer_config):
    """T6: a conversation with no exchange at all reports ""; with a finished and a
    running exchange on the same context, only the running one is reported."""
    from plugins.platforms.a2a import protocol as a2a_protocol

    # A conversation persisted outside the console never carries the field.
    direct_ctx = a2a_protocol.new_context_id()
    a2a_protocol.persist_message(direct_ctx, "user", "agent-initiated turn", "task-direct")
    assert _conversation_item(console.client, direct_ctx)["active_exchange_id"] == ""

    with FakePeer(token=TOKEN_ALPHA) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        first = console.client.post("/call", json={"peer": "alpha", "message": "one"}).json()
        wait_terminal(console.client, first["exchange_id"])
        assert _conversation_item(console.client, first["context_id"])["active_exchange_id"] == ""

    with FakePeer(token=TOKEN_ALPHA, delay=1.5) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        second = console.client.post("/call", json={"peer": "alpha", "message": "two",
                                                    "context_id": first["context_id"]}).json()
        deadline = time.time() + 5.0
        active = ""
        while time.time() < deadline:
            active = _conversation_item(console.client, first["context_id"])["active_exchange_id"]
            if active:
                break
            time.sleep(0.05)
        assert active == second["exchange_id"]
        assert active != first["exchange_id"]
        wait_terminal(console.client, second["exchange_id"])
        assert _conversation_item(console.client, first["context_id"])["active_exchange_id"] == ""
