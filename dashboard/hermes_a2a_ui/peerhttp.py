"""No-redirect HTTP helpers — every request that may carry a token goes through here.

urllib's default opener follows 3xx responses and keeps the Authorization header, so a
redirect would hand the configured token to whatever host the 3xx names. Since 0.2.2 the
no-redirect rule is universal in this plugin (configured peers included): every card
fetch, JSON-RPC POST, SSE stream, and remote cancel runs through the module-local opener
below, which refuses to follow redirects and surfaces the 3xx as a structured
:class:`PeerRedirected` result (status + Location host) — no second request is ever
issued to the new address.

The opener is built once here and used explicitly; ``install_opener`` is never called
(this backend shares the gateway process with Hermes, whose own requests must keep the
global default opener). All callers use the public :func:`open_no_redirect` (and the
request-level helpers); the refusal behavior itself is not configurable.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

log = logging.getLogger(__name__)

# 3xx statuses a peer may answer with to bounce us elsewhere.
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Wire header parity with the built-in tools' _http_post_json (protocol.PROTOCOL_VERSION).
PROTOCOL_VERSION = "1.0"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: returning None makes urllib raise the 3xx as an HTTPError
    instead of opening a second request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _masked(text: str) -> str:
    """Scrub known credential values (a hostile peer may echo our token into Location)."""
    try:
        from .safety import known_secrets, mask_text

        return mask_text(text, known_secrets())
    except Exception:
        return text


def _location_host(location: str) -> str:
    try:
        host = urllib.parse.urlsplit(location).hostname or ""
    except ValueError:
        host = ""
    return _masked(host)


class PeerRedirected(Exception):
    """A peer answered 3xx. Carries the structured result; never followed — regardless
    of whether the peer is a temporary address or a configured one."""

    def __init__(self, status: int, location: str):
        super().__init__(f"HTTP {status} redirect (not followed)")
        self.status = int(status)
        self.location = _masked(str(location or ""))
        self.location_host = _location_host(self.location)

    def message(self) -> str:
        host = self.location_host or "<unspecified>"
        return (f"peer answered HTTP {self.status} with a redirect; redirects are never "
                f"followed (Location host: {host})")

    def payload(self) -> dict:
        """Structured result for API responses: status code + Location host only."""
        return {"status": self.status, "location_host": self.location_host}


def open_no_redirect(request: urllib.request.Request, timeout: float):
    """Open *request* on the shared no-redirect opener: a 3xx answer raises
    :class:`PeerRedirected` (structured), anything else behaves like ``urlopen``.
    This is the only outbound path in this plugin — token-carrying requests must never
    follow redirects."""
    try:
        return _NO_REDIRECT_OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in REDIRECT_STATUSES:
            location = exc.headers.get("Location") or ""
            try:
                exc.close()
            except Exception:
                pass
            raise PeerRedirected(exc.code, location) from exc
        raise


def get_json(url: str, headers: Optional[dict] = None, timeout: int = 30) -> Any:
    """GET + JSON decode, redirects refused (same decode as the built-in ``_http_get_json``)."""
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    with open_no_redirect(request, timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def post_json(url: str, body: dict, headers: Optional[dict] = None, timeout: int = 30) -> Any:
    """JSON-RPC POST, redirects refused (same wire shape as the built-in ``_http_post_json``)."""
    hdrs = {"Content-Type": "application/json", "A2A-Version": PROTOCOL_VERSION, **(headers or {})}
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
    with open_no_redirect(request, timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def open_stream(request: urllib.request.Request, timeout: float):
    """Open an SSE stream, redirects refused; the caller owns the response context."""
    return open_no_redirect(request, timeout)


def fetch_card(url: str, headers: Optional[dict] = None, timeout: int = 30) -> dict:
    """Local twin of the built-in ``_fetch_card`` (v1.0 path, v0.2 alias fallback on 404),
    with redirects refused."""
    base = (url or "").rstrip("/")
    try:
        return get_json(base + "/.well-known/agent-card.json", headers, timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    return get_json(base + "/.well-known/agent.json", headers, timeout)
