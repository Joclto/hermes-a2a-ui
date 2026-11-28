"""Bounded memory (ring buffer + exchange registry), degradation when the built-in A2A
plugin cannot be imported, and malformed-input handling."""

from __future__ import annotations

import sys

from conftest import TOKEN_ALPHA, wait_terminal
from fake_peer import FakePeer


def test_traffic_ring_cap(console, peer_config, monkeypatch):
    from hermes_a2a_ui import state

    with FakePeer() as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        monkeypatch.setattr(state.traffic, "maxlen", 5)
        for index in range(7):
            response = console.client.post("/rpc", json={"peer": "alpha", "method": "GetTask",
                                                         "params": {"id": f"t-{index}"}})
            assert response.json()["ok"] is True
        traffic = console.client.get("/traffic?limit=200").json()
        assert traffic["in_ring"] == 5
        assert traffic["count"] == 5
        kept_ids = [record["request"]["params"]["id"] for record in traffic["records"]]
        assert kept_ids == ["t-2", "t-3", "t-4", "t-5", "t-6"]  # oldest two evicted in order
        assert "t-0" not in kept_ids and "t-1" not in kept_ids


def test_exchange_registry_cap(console, peer_config, monkeypatch):
    from hermes_a2a_ui import state

    with FakePeer() as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        monkeypatch.setattr(state.exchanges, "cap", 3)
        ids = []
        for _ in range(4):
            view = console.client.post("/call", json={"peer": "alpha", "message": "x"}).json()
            wait_terminal(console.client, view["exchange_id"])
            ids.append(view["exchange_id"])
        assert console.client.get(f"/exchanges/{ids[0]}").status_code == 404  # oldest terminal evicted
        for exchange_id in ids[1:]:
            assert console.client.get(f"/exchanges/{exchange_id}").status_code == 200


def test_degrades_when_builtin_plugin_unimportable(console, peer_config, monkeypatch):
    """Endpoints that still need the built-in A2A platform modules degrade to
    ``available: false`` with a reason; the plugin-own surfaces (config-backed peer
    listing, the local audit file, the removed-store degradation) answer normally
    without it — 0.2.0 reads config through the public ``hermes_cli.config`` and does
    its own peer wire, so only the shared protocol/security surfaces depend on the
    built-in plugin."""
    for short in ("tools", "protocol", "security"):
        monkeypatch.setitem(sys.modules, f"plugins.platforms.a2a.{short}", None)
    client = console.client
    degrading = [
        ("GET", "/status", None),
        ("GET", "/card", None),
        ("POST", "/call", {"peer": "alpha", "message": "hi"}),
        ("POST", "/rpc", {"peer": "alpha", "method": "GetTask", "params": {}}),
        ("GET", "/conversations", None),
    ]
    for method, path, body in degrading:
        response = client.get(path) if method == "GET" else client.post(path, json=body)
        assert response.status_code == 200, f"{method} {path} -> {response.status_code}"
        payload = response.json()
        assert payload.get("available") is False, f"{method} {path} did not degrade: {payload}"
        assert payload.get("reason")
    status = client.get("/status").json()
    assert status["platform_plugin_available"] is False
    # Plugin-own surfaces keep answering without the built-in plugin (no network here:
    # the listing reads config, the audit tail reads the local file, and the no-peer
    # /tasks form carries the structural removed-store degradation either way).
    listing = client.get("/peers").json()
    assert listing["available"] is True
    assert listing["count"] == 2
    audit = client.get("/audit?limit=10").json()
    assert audit["available"] is True
    tasks = client.get("/tasks").json()
    assert tasks["available"] is False
    assert tasks["reason"]


def test_audit_reads_without_builtin_plugin(console, monkeypatch):
    monkeypatch.setitem(sys.modules, "plugins.platforms.a2a.tools", None)
    response = console.client.get("/audit?limit=10")
    assert response.status_code == 200
    assert response.json()["available"] is True


def test_malformed_inputs_4xx(console, peer_config):
    client = console.client
    assert client.post("/discover", json={}).status_code == 422
    assert client.get("/traffic?limit=0").status_code == 422
    assert client.get("/traffic?limit=99999").status_code == 422
    assert client.get("/audit?limit=0").status_code == 422
    assert client.get("/audit?limit=5000").status_code == 422
    assert client.get("/exchanges/nope").status_code == 404
    assert client.get("/conversations/nope").status_code == 404
    assert client.get("/tasks?peer=ghost").status_code == 404
