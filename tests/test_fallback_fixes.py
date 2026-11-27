"""Phase-3 regressions: /status port fallback chain (A), protocol-version resolution
(B), and the v1.0 card validation false positive (C). Each fix mirrors how the built-in
adapter / real v1.0 peers actually expose these values.
"""

from __future__ import annotations

from types import SimpleNamespace

from conftest import assert_no_tokens
from fake_peer import FakePeer


def _status(console) -> dict:
    response = console.client.get("/status")
    assert response.status_code == 200
    return response.json()


# --- A: /status port + port_source -------------------------------------------------

def test_port_source_adapter(console, inbound_tokens, monkeypatch):
    from a2a_console import localstate

    adapter = SimpleNamespace(port=9911, is_connected=True, host="127.0.0.1",
                              agent_name="test-agent")
    monkeypatch.setattr(localstate, "running_adapter", lambda: adapter)
    payload = _status(console)
    assert payload["adapter_connected"] is True
    assert payload["port"] == 9911
    assert payload["port_source"] == "adapter"
    assert_no_tokens(console.client.get("/status").text)


def test_port_source_env_beats_config(console, inbound_tokens, monkeypatch):
    from a2a_console import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True, "extra": {"port": 9124}}}})
    monkeypatch.setenv("A2A_PORT", "9123")
    payload = _status(console)
    assert payload["port"] == 9123
    assert payload["port_source"] == "env"


def test_port_source_config(console, inbound_tokens, monkeypatch):
    from a2a_console import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True, "extra": {"port": 9124}}}})
    payload = _status(console)
    assert payload["port"] == 9124
    assert payload["port_source"] == "config"


def test_port_source_default(console, inbound_tokens, monkeypatch):
    from a2a_console import localstate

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
