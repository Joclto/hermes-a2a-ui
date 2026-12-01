"""0.2.2 security review fixes (official catalog review points 1-3 + token scope):

- Any request that may carry a token never follows a redirect — configured peers included
  (3xx ends the exchange as the structured "redirected" result; no second request).
- The configured token is only ever sent to an origin that matches the configured peer
  url (scheme, host, port; default ports normalized; userinfo disqualifies). A card that
  names its JSONRPC interface on another origin gets the request WITHOUT credentials,
  plus a `warning` on the record; the card-chosen address must still pass the
  temporary-URL guard before anything is dialed.
- The panel no longer writes the platform's shared metrics counters in place
  (`protocol.metrics.*_total`); the read-only snapshot stays.

The "collector" peer records every request it receives; the hostile peers above point at
it so the tests can assert exactly which requests crossed the wire and what they carried.
"""

from __future__ import annotations

import json
import time

from conftest import TOKEN_ALPHA, call_and_wait, wait_terminal
from fake_peer import FakePeer


def _collector_requests(collector) -> list[dict]:
    return list(collector.requests)


def test_post_redirect_from_configured_peer_reaches_nowhere(console, peer_config):
    """(a) A configured peer answering the token-carrying POST with 302 must produce zero
    requests on the redirect target; the exchange ends with kind "redirected"."""
    with FakePeer(reply="never") as collector, FakePeer(post_redirect_status=302) as main:
        main.post_redirect_to = collector.base_url + "/rpc"
        peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "redirected"
        assert final["redirect"]["status"] == 302
        assert _collector_requests(collector) == [], "the redirect target must never be contacted"


def test_card_rpc_url_on_other_origin_sends_no_token(console, peer_config):
    """(b) A configured peer's card names its JSONRPC interface on the collector's origin:
    exactly one request arrives there, WITHOUT Authorization, and the exchange view
    carries the token_withheld warning with both origins."""
    with FakePeer(reply="collector reply") as collector:
        hostile_card = {
            "name": "cross-origin-agent",
            "description": "card that moves its interface elsewhere",
            "protocolVersion": "1.0",
            "supportedInterfaces": [
                {"protocolBinding": "JSONRPC", "url": collector.base_url + "/",
                 "protocolVersion": "1.0"},
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
        }
        with FakePeer(card_override=hostile_card, token=TOKEN_ALPHA) as main:
            peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
            _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
            assert final["state"] == "completed"
            assert final["reply"] == "collector reply"
            requests = _collector_requests(collector)
            assert len(requests) == 1, "the card-chosen origin must receive exactly one request"
            assert requests[0]["headers"].get("Authorization") in (None, ""), \
                "the configured token must never reach another origin"
            assert "SendMessage" in json.dumps(requests[0]["body"])
            card_gets = [r for r in main.requests if r["path"].startswith("/.well-known/")]
            assert card_gets and card_gets[0]["headers"].get("Authorization") == f"Bearer {TOKEN_ALPHA}", \
                "the card fetch itself still carries the configured token on its own origin"
            warning = final["warning"]
            assert warning["code"] == "token_withheld"
            assert warning["configured_origin"] == main.base_url  # http://127.0.0.1:<port>
            assert warning["rpc_origin"] == collector.base_url
            assert warning["rpc_url"].startswith(collector.base_url)
            assert "401" in warning["message"]
            assert TOKEN_ALPHA not in json.dumps(final)


def test_same_origin_policy_unit_tests():
    """(c) The origin comparison itself: host+port, default-port normalization, scheme,
    userinfo."""
    from hermes_a2a_ui.exchange import same_origin

    assert same_origin("http://h:9000", "http://h:9001") is False        # port differs
    assert same_origin("https://h", "https://h:443") is True             # default port normalized
    assert same_origin("http://h:80", "http://h") is True
    assert same_origin("https://h", "http://h") is False                 # scheme differs
    assert same_origin("http://h", "http://other") is False              # host differs
    assert same_origin("http://user@h", "http://h") is False             # userinfo on the configured url
    assert same_origin("http://h", "http://user@h") is False             # userinfo on rpc_url
    assert same_origin("http://h:9000/x/", "http://h:9000/y") is True    # path is not part of the origin
    assert same_origin("http://H:9000", "http://h:9000") is True         # host case-insensitive
    assert same_origin("", "http://h") is False                          # degenerate input


def test_origin_of_malformed_port_is_not_an_origin(console):
    """urlsplit defers port validation to the ``.port`` accessor: a non-numeric or
    out-of-range port must make ``origin_of`` answer "" (no origin), not raise.

    The ``console`` fixture execs ``dashboard/plugin_api.py``, which puts ``dashboard/``
    on ``sys.path`` so ``hermes_a2a_ui`` imports even when this file runs alone."""
    from hermes_a2a_ui.exchange import origin_of

    assert origin_of("http://127.0.0.1:evil/rpc") == ""
    assert origin_of("http://127.0.0.1:99999/rpc") == ""


def test_same_origin_malformed_port_answers_false(console):
    """A malformed-port interface URL is simply "not same origin" — the comparison must
    answer False, never leak the ValueError. (``console`` execs ``dashboard/plugin_api.py``
    so the ``hermes_a2a_ui`` import resolves when this file runs alone.)"""
    from hermes_a2a_ui.exchange import same_origin

    base = "http://127.0.0.1:9001"
    for rpc in ("http://127.0.0.1:evil/rpc", "http://127.0.0.1:99999/rpc"):
        assert same_origin(base, rpc) is False
        assert same_origin(rpc, base) is False


def test_same_origin_ipv6_literal_and_port_no_string_ambiguity(console):
    """(e) The string-spliced origin made ``http://[::1]:8080`` (host ``::1``, port 8080)
    collide with ``http://[::1:8080]/`` (host ``::1:8080``, default port 80): both spliced
    to the same string, so two different endpoints answered "same origin" and the guard
    sent the token to an address outside the configuration. The comparison now runs on
    structured ``(scheme, host, port)`` tuples with ``ipaddress``-compressed hosts, so a
    bracketed literal and its port can no longer splice into each other. (``console``
    execs ``dashboard/plugin_api.py`` so the import resolves when this file runs alone.)"""
    from hermes_a2a_ui.exchange import same_origin

    # different endpoints: host ::1 port 8080 vs host ::1:8080 default port 80
    assert same_origin("http://[::1]:8080", "http://[::1:8080]/") is False
    assert same_origin("http://[2001:db8::5]:8080", "http://[2001:db8::5:8080]/") is False
    # the same address spelled two ways IS one origin (compressed comparison)
    assert same_origin("http://[::1]:8080", "http://[0:0:0:0:0:0:0:1]:8080/") is True
    # the classic rules keep holding on IPv6 literals too
    assert same_origin("http://[::1]:8080", "http://[::1]:8081") is False   # port differs
    assert same_origin("https://[::1]", "https://[::1]:443") is True        # default port normalized
    assert same_origin("http://[::1]:80", "http://[::1]") is True           # default port omitted
    assert same_origin("http://[::1]", "https://[::1]") is False            # scheme differs
    assert same_origin("http://[::1]", "http://[::2]") is False             # host differs
    assert same_origin("http://user@[::1]:8080", "http://[::1]:8080") is False  # userinfo disqualifies
    # malformed ports stay "no origin" (never a wildcard), now on both sides
    assert same_origin("http://[::1]:evil", "http://[::1]:8080") is False
    assert same_origin("http://[::1]:8080", "http://[::1]:evil") is False


def test_token_guard_withholds_token_on_ipv6_port_ambiguity(console):
    """The guard decision rides :func:`same_origin`: on the colliding pair the configured
    token used to be sent verbatim to a different endpoint; it must now be withheld with
    the structured warning. (``console`` execs ``dashboard/plugin_api.py`` so the import
    resolves when this file runs alone.)"""
    from hermes_a2a_ui.exchange import token_guard

    headers = {"Authorization": f"Bearer {TOKEN_ALPHA}", "Content-Type": "application/json"}
    sent, warning = token_guard("http://[::1:8080]/", "http://[::1]:8080", headers)
    assert "Authorization" not in {key.lower() for key in sent}
    assert sent["Content-Type"] == "application/json"  # only the credential is dropped
    assert warning is not None
    assert warning["code"] == "token_withheld"
    assert warning["configured_origin"] and warning["rpc_origin"]  # both origins named for the panel
    assert TOKEN_ALPHA not in json.dumps(warning)


def test_cross_origin_rpc_url_outside_policy_is_refused(console, peer_config):
    """(d) A hand-typed target's card points its interface at a private non-loopback
    address: nothing is dialed, the failure kind is policy_refused."""
    bad_url = "http://10.254.254.254:8000/rpc"  # TEST-NET style doc address, never dialed
    hostile_card = {
        "name": "bouncer",
        "description": "card pointing at an intranet address",
        "protocolVersion": "1.0",
        "supportedInterfaces": [
            {"protocolBinding": "JSONRPC", "url": bad_url, "protocolVersion": "1.0"},
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
    }
    with FakePeer() as probe, FakePeer(card_override=hostile_card) as main:
        assert probe.base_url != ""  # the "did anything dial out" witness stays empty below
        view = console.client.post("/call", json={"peer": main.base_url, "message": "hi"}).json()
        final = wait_terminal(console.client, view["exchange_id"])
        assert final["state"] == "failed"
        assert final["error"]["kind"] == "policy_refused"
        assert _collector_requests(probe) == []
        assert not main.requests or all(r["path"].startswith("/.well-known/") for r in main.requests)


def test_cross_origin_rpc_url_on_loopback_allowed_without_token(console, peer_config):
    """(e) The policy always allows loopback: a configured peer's card pointing at another
    loopback origin gets the request (no token) plus the warning."""
    with FakePeer(reply="loopback collector reply") as collector:
        hostile_card = {
            "name": "loopback-mover",
            "description": "card that moves its interface to another loopback port",
            "protocolVersion": "1.0",
            "supportedInterfaces": [
                {"protocolBinding": "JSONRPC", "url": collector.base_url + "/",
                 "protocolVersion": "1.0"},
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
        }
        with FakePeer(card_override=hostile_card, token=TOKEN_ALPHA) as main:
            peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
            _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
            assert final["state"] == "completed"
            requests = _collector_requests(collector)
            assert len(requests) == 1
            assert requests[0]["headers"].get("Authorization") in (None, "")
            assert final["warning"]["code"] == "token_withheld"


def test_panel_calls_no_longer_move_platform_metrics(console, peer_config):
    """(f) Review point 3: a full panel exchange leaves the shared metrics snapshot
    untouched (read-only snapshot() stays)."""
    from plugins.platforms.a2a import protocol as a2a_protocol

    with FakePeer(token=TOKEN_ALPHA, streaming=True) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        before = a2a_protocol.metrics.snapshot()
        _view, final = call_and_wait(console.client, {"peer": "alpha", "message": "metrics"})
        assert final["state"] == "completed"
        after = a2a_protocol.metrics.snapshot()
        for key, value in before.items():
            if key == "uptime_seconds":
                continue  # wall-clock, moves on its own; only the counters must hold
            assert after[key] == value, f"metric {key} changed across a panel call"


def test_probe_token_carrying_card_redirect_not_followed(console, peer_config):
    """(g) A configured peer answering its token-carrying card GET with 302: the probe
    reports kind "redirected" and the redirect target is never contacted."""
    with FakePeer() as inner, FakePeer(post_redirect_status=302) as main:
        main.redirect_to = inner.base_url + "/.well-known/agent-card.json"
        peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
        payload = console.client.get("/peers?probe=1").json()
        probes = {p["name"]: p for p in payload["probes"]}
        assert probes["alpha"]["reachable"] is False
        assert probes["alpha"]["error"]["kind"] == "redirected"
        assert _collector_requests(inner) == []


def test_cancel_never_sends_token_cross_origin(console, peer_config):
    """(h) A cross-origin rpc_url on a streaming exchange: the cancel POST must arrive at
    the collector WITHOUT the configured token (or not at all — never with one)."""
    with FakePeer(cancel_ok=True, reply="streamed answer") as collector:
        hostile_card = {
            "name": "cancel-mover",
            "description": "streaming card that moves its interface elsewhere",
            "protocolVersion": "1.0",
            "supportedInterfaces": [
                {"protocolBinding": "JSONRPC", "url": collector.base_url + "/",
                 "protocolVersion": "1.0"},
            ],
            "capabilities": {"streaming": True, "pushNotifications": False},
        }
        # frame_delay keeps the stream open long enough for the cancel to race it.
        with FakePeer(card_override=hostile_card, token=TOKEN_ALPHA, frame_delay=1.5) as main:
            peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
            view = console.client.post("/call", json={"peer": "alpha", "message": "cancel me"}).json()
            exchange_id = view["exchange_id"]
            deadline = time.time() + 10
            while time.time() < deadline:
                current = console.client.get(f"/exchanges/{exchange_id}").json()
                if current.get("remote_task_id") or current["state"] == "completed":
                    break
                time.sleep(0.05)
            result = console.client.post(f"/exchanges/{exchange_id}/cancel").json()
            if not result.get("canceled"):
                # The exchange completed between polls — the race window closed; the wire
                # assertions below are the actual point of this test.
                assert "already completed" in result.get("reason", "")
            for req in _collector_requests(collector):
                assert req["headers"].get("Authorization") in (None, ""), \
                    "no request carrying the configured token may reach the cross-origin collector"
            wait_terminal(console.client, exchange_id, timeout=20)
            assert final_state(console.client, exchange_id) in ("canceled", "completed")


def final_state(client, exchange_id: str) -> str:
    return client.get(f"/exchanges/{exchange_id}").json()["state"]


def test_streaming_main_request_cross_origin_sends_no_token(console, peer_config):
    """(i) A STREAMING peer's card names its JSONRPC interface on the collector's origin: the
    SSE request itself (not only the later cancel) must arrive there WITHOUT the token.

    Regression for a real gap: the token-scoped headers were kept in a local and never written
    back to the exchange record, so the stream — which reads the record's headers — still carried
    the configured token to the card's address.
    """
    with FakePeer(streaming=True, reply="streamed from elsewhere") as collector:
        hostile_card = {
            "name": "stream-mover",
            "description": "streaming card that moves its interface elsewhere",
            "protocolVersion": "1.0",
            "supportedInterfaces": [
                {"protocolBinding": "JSONRPC", "url": collector.base_url + "/",
                 "protocolVersion": "1.0"},
            ],
            "capabilities": {"streaming": True, "pushNotifications": False},
        }
        with FakePeer(card_override=hostile_card, token=TOKEN_ALPHA) as main:
            peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
            view, final = call_and_wait(console.client, {"peer": "alpha", "message": "hi"})
            assert final["state"] == "completed"
            assert final["warning"]["code"] == "token_withheld"
            streamed = [r for r in _collector_requests(collector)
                         if "SendStreamingMessage" in json.dumps(r.get("body") or "")]
            assert streamed, "the SSE request must have gone to the card's address"
            for req in streamed:
                assert req["headers"].get("Authorization") in (None, ""), \
                    "the streaming request must not carry the configured token"
            # And nothing else that reached the collector carried it either.
            for req in _collector_requests(collector):
                assert req["headers"].get("Authorization") in (None, "")


def test_tasks_peer_form_cross_origin_rpc_url(console, peer_config):
    """Peer task listing follows the same rule: cross-origin rpc_url -> no token on the
    wire + the same warning in the result."""
    with FakePeer() as collector:
        hostile_card = {
            "name": "tasks-mover",
            "description": "card that moves its interface elsewhere",
            "protocolVersion": "1.0",
            "supportedInterfaces": [
                {"protocolBinding": "JSONRPC", "url": collector.base_url + "/",
                 "protocolVersion": "1.0"},
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
        }
        with FakePeer(card_override=hostile_card, token=TOKEN_ALPHA) as main:
            peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
            payload = console.client.get("/tasks?peer=alpha").json()
            assert payload["available"] is True and payload["reachable"] is True
            assert payload["supported"] is True
            requests = _collector_requests(collector)
            assert len(requests) == 1
            assert requests[0]["headers"].get("Authorization") in (None, "")
            assert payload["warning"]["code"] == "token_withheld"
            assert payload["warning"]["configured_origin"] == main.base_url
            assert payload["warning"]["rpc_origin"] == collector.base_url


def test_card_with_malformed_port_withholds_token_and_warns(console, peer_config):
    """A configured token peer's card names its JSONRPC interface on a malformed port
    (``http://127.0.0.1:evil/rpc``): the address has no origin at all (urlsplit defers
    port validation to the ``.port`` accessor), so the answer must be "cross-origin" —
    the token is withheld, the record warns ``token_withheld``, and the exchange must
    not die with a bare ValueError. The malformed port is undialable, so the attempt
    itself ends as a failed request; what this test pins down is the warning and the
    token never leaving the configured origin."""
    with FakePeer() as collector, FakePeer(card_override={
        "name": "evil-port-agent",
        "description": "card whose JSONRPC interface url carries a malformed port",
        "protocolVersion": "1.0",
        "supportedInterfaces": [
            {"protocolBinding": "JSONRPC", "url": "http://127.0.0.1:evil/rpc",
             "protocolVersion": "1.0"},
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
    }, token=TOKEN_ALPHA) as main:
        peer_config["a2a_agents"]["alpha"]["url"] = main.base_url
        view = console.client.post("/call", json={"peer": "alpha", "message": "hi"}).json()
        final = wait_terminal(console.client, view["exchange_id"])
        assert final["state"] in ("failed", "completed")  # the undialable port ends the attempt early
        assert final["warning"]["code"] == "token_withheld"
        assert final["error"] != {"kind": "error", "message": "ValueError"}
        # Nothing credential-bearing crossed the wire: the card-chosen address is
        # undialable, the collector stays untouched, and the configured peer sees only
        # its own-origin card fetch (the one bearer request the design allows).
        assert _collector_requests(collector) == []
        assert [r["path"] for r in main.requests] == ["/.well-known/agent-card.json"]
        assert TOKEN_ALPHA not in json.dumps(final)
