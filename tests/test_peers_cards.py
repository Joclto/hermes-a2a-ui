"""Peer listing, probing, card endpoints, discovery policy, and /rpc method gating."""

from __future__ import annotations

from conftest import TOKEN_ALPHA, TOKEN_BETA
from fake_peer import FakePeer


def _set(config, name, url):
    config["a2a_agents"][name]["url"] = url


def test_peers_listing_masks_tokens(console, peer_config):
    response = console.client.get("/peers")
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is True and payload["count"] == 2
    peers = {p["name"]: p for p in payload["peers"]}
    assert peers["alpha"]["auth_type"] == "bearer"
    assert peers["alpha"]["auth_configured"] is True
    assert peers["alpha"]["capabilities"] == ["research"]
    assert peers["beta"]["auth_configured"] is False
    assert peers["beta"]["auth_type"] is None
    assert TOKEN_ALPHA not in response.text


def test_probe_reachable(console, peer_config):
    with FakePeer() as peer:
        _set(peer_config, "alpha", peer.base_url)
        payload = console.client.get("/peers?probe=1").json()
        probes = {p["name"]: p for p in payload["probes"]}
        entry = probes["alpha"]
        assert entry["reachable"] is True
        assert isinstance(entry["latency_ms"], (int, float))
        assert entry["agent_name"] == "fake-agent"
        assert entry["protocol"] == "1.0"
        assert not any(f["severity"] == "error" for f in entry["findings"])


def test_probe_auth_error_and_budget(console, peer_config, monkeypatch):
    with FakePeer(token="a-completely-different-token-42") as guarded, FakePeer(card_delay=1.6) as slow:
        _set(peer_config, "alpha", slow.base_url)
        _set(peer_config, "beta", guarded.base_url)
        monkeypatch.setenv("A2A_CONSOLE_PROBE_BUDGET", "1")
        payload = console.client.get("/peers?probe=1").json()
        probes = {p["name"]: p for p in payload["probes"]}
        assert probes["beta"]["reachable"] is False
        assert probes["beta"]["error"]["kind"] in ("auth", "budget_exhausted")
        assert probes["alpha"]["reachable"] is False
        assert probes["alpha"]["error"]["kind"] == "timeout"


def test_peer_card_valid(console, peer_config):
    with FakePeer() as peer:
        _set(peer_config, "alpha", peer.base_url)
        response = console.client.get("/peers/alpha/card")
        payload = response.json()
        assert payload["reachable"] is True
        assert payload["card"]["name"] == "fake-agent"
        assert payload["summary"]["rpc_url"].startswith("http://127.0.0.1")
        assert payload["summary"]["streaming"] is False
        assert not any(f["severity"] == "error" for f in payload["findings"])


def test_peer_card_malformed_and_bad_json(console, peer_config):
    with FakePeer(card_kind="malformed") as peer:
        _set(peer_config, "alpha", peer.base_url)
        payload = console.client.get("/peers/alpha/card").json()
        assert payload["reachable"] is True
        codes = {f["code"] for f in payload["findings"]}
        assert "name-missing" in codes and "description-missing" in codes
        assert any(f["severity"] == "error" for f in payload["findings"])
    with FakePeer(card_kind="bad_json") as peer:
        _set(peer_config, "alpha", peer.base_url)
        payload = console.client.get("/peers/alpha/card").json()
        assert payload["reachable"] is False
        assert payload["error"]["kind"] == "bad_response"


def test_peer_card_unknown_peer(console, peer_config):
    assert console.client.get("/peers/ghost/card").status_code == 404


def test_discover_sends_no_credentials(console):
    with FakePeer() as peer:
        payload = console.client.post("/discover", json={"url": peer.base_url}).json()
        assert payload["reachable"] is True
        assert payload["summary"]["available"] is True
        card_requests = [r for r in peer.requests if r["path"].startswith("/.well-known/")]
        assert card_requests and all("Authorization" not in r["headers"] or not r["headers"]["Authorization"]
                                     for r in card_requests)
        assert payload.get("note")


def test_discover_url_policy(console):
    client = console.client
    for url in ("ftp://example.com/card", "file:///etc/hosts", "http://169.254.169.254/latest/meta-data",
                "http://10.0.0.5/internal", "not-a-url"):
        response = client.post("/discover", json={"url": url})
        assert response.status_code == 400, url
        assert "detail" in response.json()


def test_rpc_method_whitelist(console, peer_config):
    client = console.client
    assert client.post("/rpc", json={"peer": "alpha", "method": "rm -rf /"}).status_code == 400
    assert client.post("/rpc", json={"peer": "alpha", "method": "message/stream"}).status_code == 400
    assert client.post("/rpc", json={"peer": "alpha", "method": "SendStreamingMessage"}).status_code == 400
    assert client.post("/rpc", json={"method": "GetTask"}).status_code == 422
    assert client.post("/rpc", json={"peer": "alpha", "url": "http://example.com", "method": "GetTask"}).status_code == 422
    assert client.post("/rpc", json={"peer": "ghost", "method": "GetTask"}).status_code == 404
    assert client.post("/rpc", json={"url": "http://10.0.0.9/", "method": "GetTask"}).status_code == 400
    assert client.post("/rpc", json={"url": "ftp://example.com/", "method": "GetTask"}).status_code == 400


def test_rpc_url_form_reaches_peer_without_credentials(console, peer_config):
    with FakePeer(token=TOKEN_BETA) as peer:
        payload = console.client.post("/rpc", json={"url": peer.base_url, "method": "GetTask",
                                                    "params": {"id": "task-fake-1"}}).json()
        assert payload["ok"] is False  # the peer required a token the console must not send
        assert payload["http_status"] == 401


def test_rpc_peer_form_injects_credentials(console, peer_config):
    with FakePeer(token=TOKEN_ALPHA) as peer:
        _set(peer_config, "alpha", peer.base_url)
        payload = console.client.post("/rpc", json={"peer": "alpha", "method": "GetTask",
                                                    "params": {"id": "task-fake-1"}}).json()
        assert payload["ok"] is True
        assert payload["result"]["id"] == "task-fake-1"  # GetTask result is the Task itself
        authed = [r for r in peer.requests if r["headers"].get("Authorization") == f"Bearer {TOKEN_ALPHA}"]
        assert authed, "the console must inject the configured bearer header"
