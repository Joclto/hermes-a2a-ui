"""Local inbound status/card and the live adapter task-store endpoints."""

from __future__ import annotations

from types import SimpleNamespace

from conftest import TOKEN_INBOUND_ALICE, assert_no_tokens
from fake_peer import FakePeer


def test_status_without_adapter(console, peer_config, inbound_tokens):
    response = console.client.get("/status")
    payload = response.json()
    assert payload["platform_plugin_available"] is True
    assert payload["plugin_version"] == "0.1.2"
    assert payload["adapter_connected"] is False
    assert payload["token_configured"] is True          # booleans only, never values
    assert payload["peer_token_count"] == 1
    assert payload["shared_token_configured"] is True
    assert payload["allow_all"] is False
    assert payload["bind_scope"] == "loopback"
    assert payload["platform_enabled"] is False
    assert payload["task_store"]["available"] is False
    assert "inbound_total" in payload["metrics"]
    assert_no_tokens(response.text)


def test_local_card_platform_disabled(console):
    payload = console.client.get("/card").json()
    assert payload["available"] is False
    assert payload["platform_enabled"] is False


def test_local_card_over_loopback(console, peer_config, monkeypatch):
    from hermes_a2a_ui import localstate

    with FakePeer() as peer:
        port = int(peer.base_url.rsplit(":", 1)[1])
        monkeypatch.setattr(localstate, "platform_enabled", lambda adapter=None: True)
        monkeypatch.setattr(localstate, "inbound_port", lambda adapter=None: port)
        payload = console.client.get("/card").json()
        assert payload["available"] is True
        assert payload["reachable"] is True
        assert payload["card"]["name"] == "fake-agent"
        assert payload["url"] == f"http://127.0.0.1:{port}/.well-known/agent-card.json"
        assert not any(f["severity"] == "error" for f in payload["findings"])


def test_tasks_unavailable_without_adapter(console):
    for method, path in (("GET", "/tasks"), ("GET", "/tasks/task-abc"), ("POST", "/tasks/task-abc/cancel")):
        if method == "GET":
            response = console.client.get(path)
        else:
            response = console.client.post(path)
        assert response.status_code == 200, path
        payload = response.json()
        assert payload["available"] is False
        assert "reason" in payload and payload["reason"]


def _stub_adapter(monkeypatch):
    from hermes_a2a_ui import localstate
    from plugins.platforms.a2a import protocol as a2a_protocol

    store = a2a_protocol.TaskStore()
    turns = a2a_protocol.TurnTracker()
    resolved = []
    store.create("task-live-1", "ctx-live-1", "alice")
    store.set_state("task-live-1", a2a_protocol.STATE_WORKING)
    store.create("task-done-1", "ctx-live-1", "bob")
    store.complete("task-done-1", a2a_protocol.STATE_COMPLETED, "done already")
    stub = SimpleNamespace(
        tasks=store, is_connected=True, port=9911, host="127.0.0.1", agent_name="test-agent",
        _turns=turns,
        _resolve_task=lambda task_id, state, reply="": resolved.append((task_id, state)),
    )
    monkeypatch.setattr(localstate, "running_adapter", lambda: stub)
    return store, resolved


def test_tasks_from_running_adapter(console, monkeypatch):
    store, resolved = _stub_adapter(monkeypatch)
    payload = console.client.get("/tasks").json()
    assert payload["available"] is True
    assert payload["total"] == 2
    ids = {t["id"] for t in payload["tasks"]}
    assert {"task-live-1", "task-done-1"} <= ids
    rendered = {t["id"]: t for t in payload["tasks"]}
    assert rendered["task-done-1"]["status"]["state"] == "TASK_STATE_COMPLETED"

    detail = console.client.get("/tasks/task-done-1").json()
    assert detail["available"] is True and detail["task"]["id"] == "task-done-1"
    assert console.client.get("/tasks/task-missing").status_code == 404

    # completed task: not cancelable
    result = console.client.post("/tasks/task-done-1/cancel").json()
    assert result["canceled"] is False and "already" in result["reason"]

    # live task: cancels locally, resolves the waiter, resets the turn counter
    result = console.client.post("/tasks/task-live-1/cancel").json()
    assert result["canceled"] is True
    assert result["task"]["status"]["state"] == "TASK_STATE_CANCELED"
    assert resolved == [("task-live-1", "TASK_STATE_CANCELED")]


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
