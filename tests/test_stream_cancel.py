"""Streaming path (SSE progress sequence) and cancellation semantics."""

from __future__ import annotations

import time

from conftest import TOKEN_ALPHA, call_and_wait, wait_terminal
from fake_peer import FakePeer


def test_streaming_progress_sequence(console, peer_config):
    with FakePeer(token=TOKEN_ALPHA, streaming=True, reply="streamed answer") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view, final = call_and_wait(console.client, {"peer": "alpha", "message": "stream it"})
        assert final["state"] == "completed"
        assert final["reply"] == "streamed answer"
        kinds = [entry["kind"] for entry in final["progress"]]
        assert kinds == ["task", "status", "status", "artifact", "status"]
        states = [entry["state"] for entry in final["progress"]]
        assert states[0] == "submitted"
        assert states[1] == "working"
        assert states[-1] == "completed"
        assert "working on it" in final["progress"][2]["text"]
        # the streaming request went out as SendStreamingMessage with an SSE accept header
        stream_reqs = [r for r in peer.requests
                       if r.get("body") and r["body"].get("method") == "SendStreamingMessage"]
        assert stream_reqs and stream_reqs[0]["headers"].get("Accept") == "text/event-stream"


def test_stream_mid_stream_cancel(console, peer_config):
    with FakePeer(token=TOKEN_ALPHA, streaming=True, frame_delay=1.5, reply="slow answer") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view = console.client.post("/call", json={"peer": "alpha", "message": "cancel me"}).json()
        exchange_id = view["exchange_id"]
        deadline = time.time() + 10
        while time.time() < deadline:
            current = console.client.get(f"/exchanges/{exchange_id}").json()
            if current["remote_task_id"]:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("exchange never learned the remote task id")
        result = console.client.post(f"/exchanges/{exchange_id}/cancel").json()
        assert result["canceled"] is True
        assert result["remote_cancel_attempted"] is True
        final = console.client.get(f"/exchanges/{exchange_id}").json()
        assert final["state"] == "canceled"
        # the peer really received CancelTask
        assert any(r.get("body") and r["body"].get("method") == "CancelTask" for r in peer.requests)


def test_stream_cancel_before_first_frame(console, peer_config):
    # Cancel while the first frame has not arrived yet: local cancel only, still terminal.
    with FakePeer(token=TOKEN_ALPHA, streaming=True, frame_delay=3.0, reply="late") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view = console.client.post("/call", json={"peer": "alpha", "message": "early cancel"}).json()
        exchange_id = view["exchange_id"]
        deadline = time.time() + 5
        while time.time() < deadline:
            if console.client.get(f"/exchanges/{exchange_id}").json()["state"] == "working":
                break
            time.sleep(0.02)
        result = console.client.post(f"/exchanges/{exchange_id}/cancel").json()
        assert result["canceled"] is True
        assert console.client.get(f"/exchanges/{exchange_id}").json()["state"] == "canceled"


def test_blocking_cancel_marks_canceled_locally(console, peer_config):
    # Blocking send in flight: cancel returns immediately; the late reply cannot win.
    with FakePeer(token=TOKEN_ALPHA, delay=2.5, reply="too late") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view = console.client.post("/call", json={"peer": "alpha", "message": "stop"}).json()
        exchange_id = view["exchange_id"]
        deadline = time.time() + 5
        while time.time() < deadline:
            if console.client.get(f"/exchanges/{exchange_id}").json()["state"] == "working":
                break
            time.sleep(0.02)
        result = console.client.post(f"/exchanges/{exchange_id}/cancel").json()
        assert result["canceled"] is True
        assert result["remote_cancel_attempted"] is False  # no remote task id known yet
        assert console.client.get(f"/exchanges/{exchange_id}").json()["state"] == "canceled"
        wait_terminal(console.client, exchange_id, timeout=15)  # worker drains; state stays canceled
        assert console.client.get(f"/exchanges/{exchange_id}").json()["state"] == "canceled"


def test_cancel_completed_exchange(console, peer_config):
    with FakePeer() as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view, _final = call_and_wait(console.client, {"peer": "alpha", "message": "finish"})
        result = console.client.post(f"/exchanges/{view['exchange_id']}/cancel").json()
        assert result["canceled"] is False
        assert "completed" in result["reason"]
        assert result["exchange"]["state"] == "completed"


def test_cancel_unknown_exchange(console):
    assert console.client.post("/exchanges/xchg-does-not-exist/cancel").status_code == 404
