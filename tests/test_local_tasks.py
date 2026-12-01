"""Local inbound status/card endpoints and the degraded (removed) local task endpoints.

The live inbound task store was removed in 0.2.0 (catalog rule 9: its listing, detail
and cancel need the running adapter object, and the public plugin surface has no path
to it). The routes answer a structured degradation; peer task listing is untouched.
Connection truth for ``GET /status`` comes from the public ``gateway.status`` runtime
record.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from conftest import TOKEN_ALPHA, TOKEN_INBOUND_ALICE, assert_no_tokens
from fake_peer import FakePeer

LOCAL_REASON_KEY = "no public plugin access path"


def _write_runtime_status(home, *, state="connected", updated_at=None, platforms=None):
    """Write a gateway_state.json the way the gateway writer does (flat record)."""
    record = {
        "kind": "hermes-gateway", "pid": 1, "argv": [], "start_time": 1,
        "gateway_state": "running", "exit_reason": None, "restart_requested": False,
        "active_agents": 0, "updated_at": updated_at or datetime.now(UTC).isoformat(),
        "platforms": {"a2a": {"state": state, "needs_attention": False,
                              "updated_at": datetime.now(UTC).isoformat(), "writer_pid": 1}}
        if platforms is None else platforms,
    }
    (home / "gateway_state.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_status_without_runtime_record(console, peer_config, inbound_tokens):
    """No gateway_state.json: adapter_connected is null with source 'missing', never guessed."""
    response = console.client.get("/status")
    payload = response.json()
    assert payload["platform_plugin_available"] is True
    assert payload["plugin_version"] == "0.2.2"
    assert payload["adapter_connected"] is None
    assert payload["adapter_state_source"] == "missing"
    assert payload["token_configured"] is True          # booleans only, never values
    assert payload["peer_token_count"] == 1
    assert payload["shared_token_configured"] is True
    assert payload["allow_all"] is False
    assert payload["bind_scope"] == "loopback"
    assert payload["platform_enabled"] is False
    assert payload["task_store"]["available"] is False
    assert LOCAL_REASON_KEY in payload["task_store"]["reason"]
    assert "inbound_total" in payload["metrics"]
    assert_no_tokens(response.text)


def test_status_connected_from_runtime_record(console, peer_config, inbound_tokens, isolated_hermes_home):
    _write_runtime_status(isolated_hermes_home, state="connected")
    payload = console.client.get("/status").json()
    assert payload["adapter_connected"] is True
    assert payload["adapter_state_source"] == "runtime_status"


def test_status_disconnected_from_runtime_record(console, peer_config, inbound_tokens, isolated_hermes_home):
    _write_runtime_status(isolated_hermes_home, state="retrying")
    payload = console.client.get("/status").json()
    assert payload["adapter_connected"] is False
    assert payload["adapter_state_source"] == "runtime_status"


def test_status_stale_runtime_record(console, peer_config, inbound_tokens, isolated_hermes_home, monkeypatch):
    """An expired record says 'stale', not connected/disconnected."""
    _write_runtime_status(isolated_hermes_home, state="connected",
                          updated_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat())
    payload = console.client.get("/status").json()
    assert payload["adapter_connected"] is None
    assert payload["adapter_state_source"] == "stale"


def test_status_multiplex_record_uses_profile_view(console, peer_config, inbound_tokens, isolated_hermes_home):
    """Under multiplexing the record carries <profile>:a2a keys; the profile projection
    (public gateway.status helpers) resolves this home's entry."""
    record = {
        "kind": "hermes-gateway", "pid": 1, "argv": [], "start_time": 1,
        "gateway_state": "running", "updated_at": datetime.now(UTC).isoformat(),
        "platforms": {f"{isolated_hermes_home.name}:a2a": {"state": "connected"}},
    }
    (isolated_hermes_home / "gateway_state.json").write_text(json.dumps(record), encoding="utf-8")
    payload = console.client.get("/status").json()
    # The tmp home is not <root>/profiles/<name>, so the projection reports missing
    # rather than guessing an entry from another profile's record.
    assert payload["adapter_state_source"] == "missing"
    assert payload["adapter_connected"] is None


def test_status_port_chain_has_no_adapter_rung(console, peer_config, inbound_tokens, monkeypatch):
    from hermes_a2a_ui import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True, "extra": {"port": 9124}}}})
    payload = console.client.get("/status").json()
    assert payload["port"] == 9124
    assert payload["port_source"] == "config"
    monkeypatch.setenv("A2A_PORT", "9123")
    payload = console.client.get("/status").json()
    assert payload["port"] == 9123
    assert payload["port_source"] == "env"
    sources = {source for _port, source in
               (localstate.inbound_port_with_source() for _ in [0])}
    assert "adapter" not in payload.get("port_source", "")
    assert payload["adapter_state_source"] in ("missing", "runtime_status", "stale")


def test_status_bind_host_and_card_name_from_env(console, peer_config, inbound_tokens, monkeypatch):
    from hermes_a2a_ui import localstate

    monkeypatch.setattr(localstate, "_config",
                        lambda: {"platforms": {"a2a": {"enabled": True}}})
    monkeypatch.setattr(localstate, "_scoped_secret",
                        lambda name, default="": {"A2A_AGENT_NAME": "test-agent"}.get(name, default))
    payload = console.client.get("/status").json()
    assert payload["bind_host"] == "127.0.0.1"  # resolve_bind_host default, no token widen
    assert payload["card_name"] == "test-agent"  # A2A_AGENT_NAME via the scoped reader
    assert_no_tokens(console.client.get("/status").text)


def test_status_bind_host_null_without_security_context(console, peer_config, monkeypatch):
    from hermes_a2a_ui import localstate

    def broken():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(localstate, "security_context", broken)
    monkeypatch.setattr(localstate, "_config", lambda: {"platforms": {"a2a": {"enabled": True}}})
    payload = console.client.get("/status").json()
    assert payload["bind_host"] is None
    assert payload["bind_scope"] == "unknown"


def test_local_card_platform_disabled(console):
    payload = console.client.get("/card").json()
    assert payload["available"] is False
    assert payload["platform_enabled"] is False


def test_local_card_over_loopback(console, peer_config, monkeypatch):
    from hermes_a2a_ui import localstate

    with FakePeer() as peer:
        port = int(peer.base_url.rsplit(":", 1)[1])
        monkeypatch.setattr(localstate, "platform_enabled", lambda: True)
        monkeypatch.setattr(localstate, "inbound_port", lambda: port)
        payload = console.client.get("/card").json()
        assert payload["available"] is True
        assert payload["reachable"] is True
        assert payload["card"]["name"] == "fake-agent"
        assert payload["url"] == f"http://127.0.0.1:{port}/.well-known/agent-card.json"
        assert not any(f["severity"] == "error" for f in payload["findings"])


def test_local_task_endpoints_degrade(console):
    """Without peer: list/detail/cancel all answer the structured degradation, whatever
    the gateway state is (no adapter resolution happens at all)."""
    for method, path in (("GET", "/tasks"), ("GET", "/tasks/task-abc"), ("POST", "/tasks/task-abc/cancel")):
        if method == "GET":
            response = console.client.get(path)
        else:
            response = console.client.post(path)
        assert response.status_code == 200, path
        payload = response.json()
        assert payload["available"] is False
        assert LOCAL_REASON_KEY in payload["reason"]
    cancel = console.client.post("/tasks/task-abc/cancel").json()
    assert cancel["canceled"] is False


def test_tasks_peer_form_via_card(console, peer_config):
    with FakePeer() as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        payload = console.client.get("/tasks?peer=alpha").json()
        assert payload["supported"] is True and payload["ok"] is True
        assert payload["result"]["totalSize"] == 1
        assert console.client.get("/tasks?peer=ghost").status_code == 404


def test_tasks_peer_form_no_jsonrpc_interface(console, peer_config):
    with FakePeer(card_kind="bad_json") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        payload = console.client.get("/tasks?peer=alpha").json()
        assert payload["reachable"] is False
        assert payload["error"]["kind"] == "bad_response"


def test_tasks_peer_error_masks_echoed_credentials(console, peer_config):
    """Red-team review F2: a peer answering ``ListTasks`` with a JSON-RPC error that
    echoes our Authorization header must not push the token verbatim into the
    ``/tasks?peer=`` response body — the ``peer_error`` rides through the same secret
    mask the ``/rpc`` and ``/call`` error paths already apply."""
    with FakePeer(token=TOKEN_ALPHA, rpc_body="echo_auth_error") as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        response = console.client.get("/tasks?peer=alpha")
        payload = response.json()
        assert payload["ok"] is False
        assert "[redacted]" in json.dumps(payload["peer_error"])
        assert TOKEN_ALPHA not in response.text


def test_inbound_token_values_never_surface(console, peer_config, inbound_tokens):
    text = console.client.get("/status").text
    assert TOKEN_INBOUND_ALICE not in text
