"""Peerwire parity: every function this plugin re-implemented from the built-in A2A
platform's private client helpers must behave identically to the built-in original.

The test directory is exempt from the public-names rule, so the built-in functions are
imported directly for the diff. Skips (with the reason) when the built-in plugin is not
importable in the test environment.

One intentional deviation (0.2.2, official catalog review point 1): redirect handling.
The built-in helpers dial through the default opener, which follows 3xx responses and
keeps the Authorization header — handing the configured token to whatever host the 3xx
names. This plugin's ``peerwire.http_json`` (and everything built on it) routes through
``hermes_a2a_ui.peerhttp``'s no-redirect opener instead, so a redirect surfaces as the
structured ``PeerRedirected`` error and no second request is ever issued. The request
shape (method, headers incl. A2A-Version, JSON body) is unchanged and remains covered by
``test_http_post_json_wire_shape_matches``; redirect behavior itself is covered by the
hostile-peer tests in ``test_token_scope.py`` / ``test_peers_cards.py``.
"""

from __future__ import annotations

import pytest

from conftest import a2a


@pytest.fixture(scope="module")
def builtin_tools():
    try:
        return a2a("tools")
    except Exception as exc:  # pragma: no cover - environment without the built-in plugin
        pytest.skip(f"built-in A2A platform plugin is not importable: {exc.__class__.__name__}")


@pytest.fixture(scope="module")
def peerwire():
    from hermes_a2a_ui import peerwire

    return peerwire


def test_load_config_matches(builtin_tools, peerwire):
    assert peerwire.load_config() == builtin_tools._load_config()


def test_configured_peers_matches(peer_config, builtin_tools, peerwire):
    assert peerwire.configured_peers() == builtin_tools._configured_peers()


def test_peer_from_entry_matches(builtin_tools, peerwire):
    entry = {"url": "http://peer.example.net:9100", "auth": {"type": "bearer", "token": "tok"},
             "timeout": 7, "capabilities": ["research"], "tenant": "acme"}
    assert peerwire.peer_from_entry(entry) == builtin_tools._peer_from_entry(entry)
    assert peerwire.peer_from_entry(entry, capabilities=["x"], extra=1) == \
        builtin_tools._peer_from_entry(entry, capabilities=["x"], extra=1)
    minimal = {}
    assert peerwire.peer_from_entry(minimal) == builtin_tools._peer_from_entry(minimal)


def test_resolve_peer_matches(peer_config, builtin_tools, peerwire):
    for ref in ("alpha", "beta", "ghost"):
        assert peerwire.resolve_peer(ref) == builtin_tools._resolve_peer(ref)
    for url in ("http://peer.example.net:9100", "https://secure.example.net"):
        assert peerwire.resolve_peer(url) == builtin_tools._resolve_peer(url)


def test_auth_header_matches(builtin_tools, peerwire):
    cases = [
        {},
        {"type": "bearer"},
        {"type": "bearer", "token": ""},
        {"type": "bearer", "token": "tok-alpha-peer-a1b2c3d4e5f6"},
        {"type": "none", "token": "tok"},
        {"token": "tok"},
    ]
    for auth in cases:
        assert peerwire.auth_header(auth) == builtin_tools._auth_header(auth)


def test_fetch_card_matches(builtin_tools, peerwire):
    from fake_peer import FakePeer

    with FakePeer() as peer:
        assert peerwire.fetch_card(peer.base_url, {}, 15) == builtin_tools._fetch_card(peer.base_url, {}, 15)


def test_fetch_card_v02_alias_fallback_matches(builtin_tools, peerwire):
    from fake_peer import FakePeer

    # The fake only serves agent-card.json; a peer answering 404 there exercises the
    # built-in's v0.2 alias fallback. Compare both fetchers against the fake's handler
    # behavior by asserting identical error behavior on an unknown path shape.
    with FakePeer(card_kind="bad_json") as peer:
        with pytest.raises(Exception) as mine:
            peerwire.fetch_card(peer.base_url, {}, 15)
        with pytest.raises(Exception) as theirs:
            builtin_tools._fetch_card(peer.base_url, {}, 15)
        assert type(mine.value) is type(theirs.value)


def test_select_jsonrpc_interface_matches(builtin_tools, peerwire):
    from fake_peer import observed_v10_card

    cases = [
        None,
        "not a card",
        {},
        observed_v10_card("http://peer.example.net"),
        {"supportedInterfaces": [{"protocolBinding": "GRPC", "url": "http://x/"}]},
        {"supportedInterfaces": [
            {"protocolBinding": "GRPC", "url": "http://x/"},
            {"protocolBinding": "JSONRPC", "url": "http://x/rpc"}]},
        {"supportedInterfaces": [{"protocolBinding": "JSONRPC"}]},
        {"supportedInterfaces": "junk"},
    ]
    for card in cases:
        assert peerwire.select_jsonrpc_interface(card) == builtin_tools._select_jsonrpc_interface(card)


def test_rpc_url_matches(builtin_tools, peerwire):
    from fake_peer import observed_v10_card

    base = "http://peer.example.net:9100/"
    cases = [
        None,
        {},
        observed_v10_card(base),
        {"url": "http://legacy.example.net/agent"},
        {"url": 123},
        {"supportedInterfaces": [{"protocolBinding": "JSONRPC", "url": "http://x/rpc"}],
         "url": "http://legacy/"},
    ]
    for card in cases:
        assert peerwire.rpc_url(base, card) == builtin_tools._rpc_url(base, card)
    assert peerwire.rpc_url(base.rstrip("/"), None) == base.rstrip("/")


def test_http_post_json_wire_shape_matches(peer_config, builtin_tools, peerwire):
    """The blocking POST this plugin issues for configured peers must be byte-equivalent
    in shape to the built-in one (headers, A2A-Version, JSON body)."""
    from fake_peer import FakePeer

    body = {"jsonrpc": "2.0", "id": "task-1", "method": "GetTask", "params": {"id": "task-1"}}
    with FakePeer(token="tok-alpha-peer-a1b2c3d4e5f6") as peer:
        peerwire.http_post_json(peer.base_url, body, {"Authorization": "Bearer tok-alpha-peer-a1b2c3d4e5f6"}, 15)
        builtin_tools._http_post_json(peer.base_url, body, {"Authorization": "Bearer tok-alpha-peer-a1b2c3d4e5f6"}, 15)
        posts = [r for r in peer.requests if r["path"] == "/" and r.get("body")]
        assert len(posts) == 2
        header_sets = {tuple(sorted(r["headers"].keys())) for r in posts}
        assert len(header_sets) == 1, "the two POSTs must carry identical header names"
        assert posts[0]["body"] == posts[1]["body"], "the two POSTs must carry identical bodies"
