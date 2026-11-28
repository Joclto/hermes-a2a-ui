"""Test fixtures.

Isolation contract:

- ``HERMES_HOME`` (the env var ``hermes_constants.get_hermes_home()`` actually reads) is
  pointed at ``tmp_path`` by an autouse fixture BEFORE any Hermes module is imported, so
  no test can ever touch the real ``~/.hermes`` (config.yaml, a2a_conversations/,
  a2a_audit.jsonl).
- Peers and tokens are provided by monkeypatching the built-in readers
  (``tools._load_config`` / ``security._startup_env``) — no real config.yaml involved.
- The only network is the in-test fake peer on 127.0.0.1.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_DIR = REPO_ROOT / "dashboard"

# Tests always run against the real Hermes core. The checkout path comes from the
# environment (HERMES_AGENT_REPO, or an existing PYTHONPATH entry) — never hard-coded,
# so no machine-specific path is committed. PYTHONPATH is the canonical way (see
# scripts/test.ps1); insert it defensively too so a bare `pytest` still works.
HERMES_REPO = os.environ.get("HERMES_AGENT_REPO") or ""
if not HERMES_REPO:
    _candidate = next((p for p in sys.path if (Path(p) / "hermes_constants.py").is_file()), "")
    if not _candidate:
        raise RuntimeError(
            "Hermes checkout not found: set HERMES_AGENT_REPO (or put the hermes-agent "
            "checkout on PYTHONPATH, as scripts/test.ps1 does)")
    HERMES_REPO = _candidate
if HERMES_REPO not in sys.path:
    sys.path.insert(0, HERMES_REPO)

# Test-only credential literals. Every token-leak assertion searches response text for
# these; none of them is a real credential.
TOKEN_ALPHA = "tok-alpha-peer-a1b2c3d4e5f6"
TOKEN_BETA = "tok-beta-peer-9z8y7x6w5v"
TOKEN_INBOUND_ALICE = "tok-inbound-peer-ff11ee22dd33"
TOKEN_INBOUND_SHARED = "tok-inbound-shared-4455aa66bb77"
ALL_TEST_TOKENS = (TOKEN_ALPHA, TOKEN_BETA, TOKEN_INBOUND_ALICE, TOKEN_INBOUND_SHARED)

_console_module = None

# Frames captured from broadcast_plugin_event by the tui_gateway stub below.
BROADCAST_FRAMES: list[dict] = []


@pytest.fixture(autouse=True)
def stub_event_transport(monkeypatch):
    """Replace heavy Hermes entry modules with recording/no-op stubs.

    ``broadcast_plugin_event`` late-imports ``tui_gateway.server``, and
    ``localstate.running_adapter`` imports ``gateway.run`` — both pull module-level
    launch machinery (``hermes_bootstrap``) that prepares a fresh data root's runtime,
    spawning subprocesses: slow, noisy and invasive in a bare test process. The real
    transports stay production-only; tests capture broadcast frames and observe the
    honest "no gateway runner in this process" path instead.
    """
    import types

    tui = types.ModuleType("tui_gateway")
    server = types.ModuleType("tui_gateway.server")
    server._broadcast_global_event = lambda name, payload: BROADCAST_FRAMES.append(
        {"name": name, "payload": payload})
    tui.server = server
    monkeypatch.setitem(sys.modules, "tui_gateway", tui)
    monkeypatch.setitem(sys.modules, "tui_gateway.server", server)

    gateway_run = types.ModuleType("gateway.run")
    gateway_run._gateway_runner_ref = lambda: None  # no live runner in a test process
    monkeypatch.setitem(sys.modules, "gateway.run", gateway_run)

    BROADCAST_FRAMES.clear()
    yield
    BROADCAST_FRAMES.clear()


def console_module():
    """Import dashboard/plugin_api.py exactly like the dashboard does (by file path)."""
    global _console_module
    if _console_module is None:
        spec = importlib.util.spec_from_file_location("hermes_a2a_ui_plugin_api", DASHBOARD_DIR / "plugin_api.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _console_module = module
    return _console_module


def a2a(name):
    import importlib

    return importlib.import_module(f"plugins.platforms.a2a.{name}")


@pytest.fixture(autouse=True)
def isolated_hermes_home(tmp_path, monkeypatch):
    """Point HERMES_HOME (and the home derivations) at tmp_path before anything imports,
    and strip every A2A_* variable so the operator's real environment cannot leak into a
    test (a real A2A_PORT would flip platform_enabled, for example)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in list(os.environ):
        if name.startswith("A2A_") or name in ("HERMES_PROFILE", "HERMES_DATA_DIR_SUFFIX"):
            monkeypatch.delenv(name, raising=False)
    yield tmp_path
    import hermes_constants

    assert Path(hermes_constants.get_hermes_home()).resolve() == tmp_path.resolve(), \
        "a test tried to escape the temporary HERMES_HOME"


@pytest.fixture
def console(isolated_hermes_home):
    """Fresh TestClient over the plugin router with cleared in-process state.

    The router is included into a real FastAPI app — exactly how the dashboard mounts
    plugin routers — so app-level middleware the routes expect is present."""
    module = console_module()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_a2a_ui import state

    app = FastAPI()
    app.include_router(module.router)
    state.reset_all()
    client = TestClient(app)
    yield SimpleNamespace(client=client, module=module, state=state)
    state.reset_all()


@pytest.fixture
def peer_config(monkeypatch):
    """Two configured peers: alpha (bearer token) and beta (no auth). Returns the dict.

    Patches both readers of the config: the built-in tools' private reader (parity tests
    still compare against it) and this plugin's own ``peerwire.load_config`` (the public
    surface the backend actually reads through)."""
    config = {
        "a2a_agents": {
            "alpha": {"url": "http://alpha.example.com:9001", "auth": {"type": "bearer", "token": TOKEN_ALPHA},
                      "timeout": 5, "capabilities": ["research"]},
            "beta": {"url": "http://beta.example.com:9002", "timeout": 4, "capabilities": []},
        }
    }
    tools = a2a("tools")
    monkeypatch.setattr(tools, "_load_config", lambda: config)
    from hermes_a2a_ui import peerwire

    monkeypatch.setattr(peerwire, "load_config", lambda: config)
    return config


@pytest.fixture
def inbound_tokens(monkeypatch):
    """Inbound token state via the built-in security reader: alice's peer token + shared."""
    security = a2a("security")

    def fake_startup_env(name: str) -> str:
        values = {
            "A2A_PEER_TOKENS": f"alice:{TOKEN_INBOUND_ALICE}",
            "A2A_BEARER_TOKEN": TOKEN_INBOUND_SHARED,
            "A2A_HOST": "",
            "A2A_AGENT_NAME": "test-agent",
            "A2A_TRUSTED_PEERS": "",
            "A2A_ALLOW_ALL_USERS": "",
            "A2A_PUBLIC_URL": "",
            "A2A_PUSH_SECRET": "",
        }
        return values.get(name, "")

    monkeypatch.setattr(security, "_startup_env", fake_startup_env)


def wait_terminal(client, exchange_id: str, timeout: float = 20.0) -> dict:
    """Poll GET /exchanges/{id} until a terminal state; returns the final view."""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        response = client.get(f"/exchanges/{exchange_id}")
        assert response.status_code == 200
        last = response.json()
        if last.get("state") in ("completed", "failed", "input-required", "canceled"):
            return last
        time.sleep(0.05)
    raise AssertionError(f"exchange {exchange_id} never reached a terminal state: {last}")


def call_and_wait(client, body: dict, attempts: int = 3) -> tuple[dict, dict]:
    """POST /call and wait for the terminal state, retrying while the exchange fails with
    kind "network" — a loopback connect can transiently fail under load. Peer-level
    failures (auth, rate_limited, peer_error, bad_response, timeout, http) are returned
    as-is; those are the behaviors under test."""
    view = final = {}
    for _attempt in range(attempts):
        view = client.post("/call", json=body).json()
        final = wait_terminal(client, view["exchange_id"])
        error_kind = (final.get("error") or {}).get("kind")
        if final["state"] != "failed" or error_kind != "network":
            return view, final
    return view, final


def assert_no_tokens(text: str) -> None:
    """Zero hits for every test-token literal (the top-priority regression)."""
    for token in ALL_TEST_TOKENS:
        assert token not in text, f"token literal leaked into a response: {token}"


def write_audit_line(tmp_path: Path, record: dict) -> None:
    audit_dir = tmp_path / "a2a_audit.jsonl"
    with audit_dir.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
