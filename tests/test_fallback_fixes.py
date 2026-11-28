"""Phase-3 regressions: /status port fallback chain (A), protocol-version resolution
(B), and the v1.0 card validation false positive (C). Each fix mirrors how the built-in
adapter / real v1.0 peers actually expose these values. Since 0.2.0 the port chain has
no ``adapter`` rung (catalog rule 9: no private adapter access) and connection truth
comes from the public ``gateway.status`` runtime record.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from conftest import assert_no_tokens
from fake_peer import FakePeer


def _status(console) -> dict:
    response = console.client.get("/status")
    assert response.status_code == 200
    return response.json()


# --- A: /status port + port_source -------------------------------------------------

def test_port_chain_has_no_adapter_rung_and_connection_from_runtime(console, inbound_tokens,
                                                                    monkeypatch, isolated_hermes_home):
    """0.2.0: the adapter object is gone (catalog rule 9) — the port chain is
    ``env -> config -> default`` and connection truth comes only from the public
    ``gateway.status`` runtime record, never a running adapter."""
    from hermes_a2a_ui import localstate

    # A "running adapter" monkeypatch target must not exist anymore.
    assert not hasattr(localstate, "running_adapter")
    # With no runtime record and no port configured: null connection, null port.
    payload = _status(console)
    assert payload["adapter_connected"] is None
    assert payload["adapter_state_source"] == "missing"
    assert payload["port"] is None
    assert payload["port_source"] is None
    # The runtime record (fresh, a2a connected) is the only thing that flips the boolean.
    record = {
        "kind": "hermes-gateway", "pid": 1, "argv": [], "start_time": 1,
        "gateway_state": "running", "exit_reason": None, "restart_requested": False,
        "active_agents": 0,
        "updated_at": datetime.now(UTC).isoformat(),
        "platforms": {"a2a": {"state": "connected", "needs_attention": False,
                              "updated_at": datetime.now(UTC).isoformat(), "writer_pid": 1}},
    }
    (isolated_hermes_home / "gateway_state.json").write_text(json.dumps(record), encoding="utf-8")
    payload = _status(console)
    assert payload["adapter_connected"] is True
    assert payload["adapter_state_source"] == "runtime_status"
    assert payload["port_source"] != "adapter"  # the rung is gone; env/config/default only
    assert_no_tokens(console.client.get("/status").text)


def test_port_source_env_beats_config(console, inbound_tokens, monkeypatch):
    from hermes_a2a_ui import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True, "extra": {"port": 9124}}}})
    monkeypatch.setenv("A2A_PORT", "9123")
    payload = _status(console)
    assert payload["port"] == 9123
    assert payload["port_source"] == "env"


def test_port_source_config(console, inbound_tokens, monkeypatch):
    from hermes_a2a_ui import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True, "extra": {"port": 9124}}}})
    payload = _status(console)
    assert payload["port"] == 9124
    assert payload["port_source"] == "config"


def test_port_source_default(console, inbound_tokens, monkeypatch):
    from hermes_a2a_ui import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True, "extra": {"port": "not-a-port"}}}})
    payload = _status(console)
    assert payload["port"] == 9900 == localstate._INBOUND_PORT_DEFAULT
    assert payload["port_source"] == "default"


def test_port_null_when_platform_disabled(console):
    payload = _status(console)
    assert payload["platform_plugin_available"] is True
    assert payload["platform_enabled"] is False
    assert payload["port"] is None
    assert payload["port_source"] is None


def test_local_card_via_env_port(console, monkeypatch):
    """With the platform enabled (env port) and no running adapter, /card now resolves
    the port and fetches our own card over the loopback listener."""
    with FakePeer() as peer:
        port = int(peer.base_url.rsplit(":", 1)[1])
        monkeypatch.setenv("A2A_PORT", str(port))
        payload = console.client.get("/card").json()
        assert payload["available"] is True
        assert payload["platform_enabled"] is True
        assert payload["reachable"] is True
        assert payload["url"] == f"http://127.0.0.1:{port}/.well-known/agent-card.json"
        assert payload["card"]["name"] == "fake-agent"
        assert not any(f["severity"] == "warning" for f in payload["findings"])


# --- B: protocol version resolution -------------------------------------------------

def test_protocol_version_resolution_rules():
    from hermes_a2a_ui import peers

    # top-level wins even when interfaces also declare one
    assert peers.protocol_version_of({"protocolVersion": "1.0"}) == "1.0"
    # no top-level: the JSONRPC interfaces' version
    iface_card = {"supportedInterfaces": [
        {"protocolBinding": "JSONRPC", "url": "http://localhost:9900/", "protocolVersion": "1.0"}]}
    assert peers.protocol_version_of(iface_card) == "1.0"
    # disagreeing JSONRPC interfaces: all listed, non-JSONRPC ignored
    mixed = {"supportedInterfaces": [
        {"protocolBinding": "JSONRPC", "url": "http://localhost:9900/", "protocolVersion": "1.0"},
        {"protocolBinding": "JSONRPC", "url": "http://localhost:9900/legacy", "protocolVersion": "0.2"},
        {"protocolBinding": "GRPC", "url": "http://localhost:9900/grpc", "protocolVersion": "9.9"}]}
    assert peers.protocol_version_of(mixed) == ["1.0", "0.2"]
    # declared nowhere
    assert peers.protocol_version_of({}) is None
    assert peers.protocol_version_of({"supportedInterfaces": [
        {"protocolBinding": "JSONRPC", "url": "http://localhost:9900/"}]}) is None
    assert peers.protocol_version_of("not a card") is None


def test_peer_fields_use_interface_fallback(console, peer_config):
    """The field-observed v1.0 layout (no top-level protocolVersion) must surface a
    version in both the probe result and the card summary."""
    with FakePeer(card_kind="observed") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        probe = console.client.get("/peers?probe=1").json()["probes"][0]
        assert probe["protocol"] == "1.0"
        summary = console.client.get("/peers/alpha/card").json()["summary"]
        assert summary["protocol_version"] == "1.0"
        assert summary["interfaces"][0]["protocol_version"] == "1.0"


def test_summary_protocol_version_null_without_any_version():
    from hermes_a2a_ui import peers

    card = {"name": "example-agent", "description": "d", "url": "http://localhost:9900/",
            "supportedInterfaces": [
                {"protocolBinding": "JSONRPC", "url": "http://localhost:9900/"}]}
    assert peers.card_summary("http://localhost:9900", card)["protocol_version"] is None


# --- C: v1.0 card validation false positive -----------------------------------------

def test_observed_v10_card_has_no_warnings(console, peer_config):
    """The field-observed legal v1.0 card (version declared only on its interfaces)
    must produce zero warnings/errors over HTTP — at most one info note."""
    with FakePeer(card_kind="observed") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        payload = console.client.get("/peers/alpha/card").json()
        findings = payload["findings"]
        assert not any(f["severity"] in ("warning", "error") for f in findings), findings
        assert [(f["code"], f["severity"]) for f in findings] == \
            [("protocol-version-interface-only", "info")]


def test_card_findings_version_rules():
    from hermes_a2a_ui import peers
    from fake_peer import observed_v10_card

    base = {"name": "example-agent", "description": "d", "url": "http://localhost:9900/",
            "skills": [], "capabilities": {}}

    def codes(card):
        return [(f["code"], f["severity"]) for f in peers.card_findings(card)]

    version_codes = ("protocol-version", "protocol-version-missing", "protocol-version-interface-only")

    # top-level declared: no version findings at all
    assert not [c for c in codes({**base, "protocolVersion": "1.0"}) if c[0] in version_codes]
    # top-level wrong: still a warning
    assert ("protocol-version", "warning") in codes({**base, "protocolVersion": "0.3"})
    # interface-only (the observed v1.0 layout): exactly one info, zero warnings
    assert codes(observed_v10_card("http://localhost:9900")) == \
        [("protocol-version-interface-only", "info")]
    # interface on a non-JSONRPC binding also counts as "declared" for the missing check
    grpc_only = {**base, "supportedInterfaces": [
        {"protocolBinding": "GRPC", "url": "http://localhost:9900/grpc", "protocolVersion": "1.0"}]}
    assert ("protocol-version-interface-only", "info") in codes(grpc_only)
    # declared nowhere: warning comes back
    assert ("protocol-version-missing", "warning") in codes({
        **base, "supportedInterfaces": [
            {"protocolBinding": "JSONRPC", "url": "http://localhost:9900/"}]})
    assert ("protocol-version-missing", "warning") in codes(base)

