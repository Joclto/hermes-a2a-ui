"""Conversation persistence + listing, audit writing + filtering, and traffic masking."""

from __future__ import annotations

import json
import time

from conftest import TOKEN_ALPHA, assert_no_tokens, call_and_wait
from fake_peer import FakePeer


def _run_one_call(client, peer_config, message="hello there"):
    with FakePeer(token=TOKEN_ALPHA) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view, final = call_and_wait(client, {"peer": "alpha", "message": message})
        assert final["state"] == "completed"
    return view, final


def test_conversation_persisted_and_identified_as_panel(console, peer_config, isolated_hermes_home):
    from plugins.platforms.a2a import protocol as a2a_protocol

    view, _final = _run_one_call(console.client, peer_config)
    context_id = view["context_id"]
    entries = a2a_protocol.load_conversation(context_id, limit=0)
    assert [e["role"] for e in entries] == ["user", "agent"]
    assert entries[0]["input_id"].startswith("hermes-a2a-ui:")
    assert entries[0]["input_id"].endswith(view["exchange_id"])
    assert entries[0]["task_id"] == view["task_id"]

    listing = console.client.get("/conversations").json()
    assert listing["available"] is True
    match = next(c for c in listing["conversations"] if c["context_id"] == context_id)
    assert match["message_count"] == 2
    assert match["origin"] == "panel"
    assert match["direction"] == "outbound"
    assert match["peer"] == "alpha"

    messages = console.client.get(f"/conversations/{context_id}?limit=200").json()
    assert messages["count"] == 2
    assert messages["messages"][0]["ts"] <= messages["messages"][1]["ts"]
    assert console.client.get("/conversations/ctx-missing").status_code == 404


def test_conversation_limit(console, peer_config):
    view, _ = _run_one_call(console.client, peer_config)
    payload = console.client.get(f"/conversations/{view['context_id']}?limit=1").json()
    assert payload["count"] == 1  # the last message


def test_audit_written_filtered_and_prefixed(console, peer_config, isolated_hermes_home):
    view, _ = _run_one_call(console.client, peer_config)
    audit_path = isolated_hermes_home / "a2a_audit.jsonl"
    assert audit_path.exists()
    records = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    mine = [r for r in records if r["task_id"] == view["task_id"]]
    assert mine and mine[0]["direction"] == "outbound"
    assert mine[0]["peer"] == "alpha"
    assert mine[0]["summary"].startswith("[hermes-a2a-ui] ")

    payload = console.client.get("/audit?limit=100").json()
    assert payload["available"] is True and payload["count"] >= 1
    assert any(r["task_id"] == view["task_id"] for r in payload["records"])
    assert console.client.get("/audit?direction=inbound").json()["count"] == 0
    assert console.client.get("/audit?peer=nobody").json()["count"] == 0
    filtered = console.client.get("/audit?peer=alpha").json()
    assert all(r["peer"] == "alpha" for r in filtered["records"])


def test_audit_skips_corrupt_lines(console, peer_config, isolated_hermes_home):
    _run_one_call(console.client, peer_config)
    with (isolated_hermes_home / "a2a_audit.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("<<<totally not json>>>\n")
        fh.write("{\"ts\": 1, \"direction\": \"inbound\", \"peer\": \"weird\", \"task_id\": \"t-x\", \"summary\": \"ok\"}\n")
        fh.write("\n")
    payload = console.client.get("/audit?limit=100").json()
    task_ids = [r["task_id"] for r in payload["records"]]
    assert "t-x" in task_ids
    assert not any("not json" in json.dumps(r) for r in payload["records"])


def test_traffic_masks_echoed_credentials(console, peer_config):
    # The fake peer echoes our Authorization header into a JSON-RPC error message; both the
    # /rpc response and the traffic record must come back masked.
    with FakePeer(token=TOKEN_ALPHA, rpc_body="echo_auth_error") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        response = console.client.post("/rpc", json={"peer": "alpha", "method": "GetTask",
                                                     "params": {"id": "task-fake-1"}})
        assert response.status_code == 200
        assert_no_tokens(response.text)
        payload = response.json()
        assert payload["ok"] is False
        assert "[redacted]" in payload["error"]["message"]

        traffic = console.client.get("/traffic?limit=50").json()
        assert traffic["count"] == 1
        record = traffic["records"][0]
        assert record["method"] == "GetTask"
        assert record["http_status"] == 200
        assert isinstance(record["latency_ms"], (int, float))
        assert record["target"].startswith("127.0.0.1")
        assert "[redacted]" in json.dumps(record["response"])
        assert_no_tokens(json.dumps(traffic))


def test_traffic_clear_and_request_payload(console, peer_config):
    with FakePeer(token=TOKEN_ALPHA) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        console.client.post("/rpc", json={"peer": "alpha", "method": "GetTask", "params": {"id": "t-42"}})
        record = console.client.get("/traffic?limit=10").json()["records"][0]
        assert record["request"]["method"] == "GetTask"
        assert record["request"]["params"] == {"id": "t-42"}
        assert record["request"]["jsonrpc"] == "2.0"
        assert console.client.delete("/traffic").json() == {"cleared": True}
        assert console.client.get("/traffic").json()["in_ring"] == 0
