"""URL-safety and secret-masking helpers — the token boundary lives here.

Two jobs:

1. ``guard_temporary_url``: every operator-entered URL (``/discover``, ``/rpc`` with
   ``url``, ``/call`` with a URL) must be http(s); loopback targets are always allowed;
   everything else must pass the shared Hermes SSRF policy
   (``tools.url_safety.is_safe_url``, which honors ``security.allow_private_urls``).
   Fail closed.
2. ``mask_json``/``known_secrets``: every string that leaves this plugin is scrubbed of
   any *known* credential value (configured peer tokens, inbound A2A tokens). Responses
   otherwise carry booleans/counts only, and no Authorization header value is ever
   logged, returned, or emitted.
"""

from __future__ import annotations

import ipaddress
import logging
import urllib.parse
from typing import Any

log = logging.getLogger(__name__)

# Values shorter than this are never treated as secrets to mask (masking "1" would
# corrupt unrelated response text).
_MIN_SECRET_LENGTH = 6


class UrlPolicyError(Exception):
    """An operator-entered URL violates the temporary-URL policy (rendered as HTTP 4xx)."""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _is_loopback_host(host: str) -> bool:
    """Loopback classification for a URL hostname; falls back to a strict literal check
    (fewer hosts count as loopback -> more hosts get the SSRF check) if Hermes' helper
    is unavailable."""
    try:
        from agent.proxy_bypass import is_loopback_host

        return bool(is_loopback_host(host))
    except Exception:
        candidate = (host or "").strip().lower().rstrip(".").strip("[]")
        if candidate == "localhost":
            return True
        try:
            return ipaddress.ip_address(candidate).is_loopback
        except ValueError:
            return False


def guard_temporary_url(url: str) -> None:
    """Raise :class:`UrlPolicyError` when *url* may not be dialed as a one-off target."""
    try:
        parsed = urllib.parse.urlsplit(url or "")
    except ValueError as exc:
        raise UrlPolicyError(f"url is not parseable: {exc.__class__.__name__}") from exc
    scheme = (parsed.scheme or "").strip().lower()
    if scheme not in ("http", "https"):
        raise UrlPolicyError(
            f"only http(s) URLs are allowed for ad-hoc targets (got scheme {scheme or '<empty>'!r})"
        )
    host = parsed.hostname or ""
    if not host:
        raise UrlPolicyError("url has no host")
    if _is_loopback_host(host):
        return
    ok = False
    try:
        from tools.url_safety import is_safe_url

        ok = bool(is_safe_url(url))
    except Exception:
        ok = False  # fail closed if the shared guard itself is broken
    if not ok:
        raise UrlPolicyError(
            "url failed the shared SSRF safety check (non-loopback address); loopback targets "
            "are always allowed, and security.allow_private_urls lifts the private-range block "
            "for trusted networks"
        )


def known_secrets() -> list[str]:
    """Credential values that must never appear in a response, log, or event.

    Sources: peer tokens from the configured ``a2a_agents`` (read through the built-in
    tools' config reader) and the inbound A2A tokens (``A2A_BEARER_TOKEN`` /
    ``A2A_PEER_TOKENS`` values via the built-in security context). Values are held in
    memory for masking only.
    """
    secrets: set[str] = set()
    try:
        from . import a2a_attr, a2a_module

        tools = a2a_module("tools")
        peers = a2a_attr(tools, "_configured_peers")() or {}
        for entry in peers.values():
            if not isinstance(entry, dict):
                continue
            token = (entry.get("auth") or {}).get("token")
            if isinstance(token, str) and len(token) >= _MIN_SECRET_LENGTH:
                secrets.add(token)
    except Exception:
        log.debug("hermes-a2a-ui: no configured peer secrets collectable", exc_info=True)
    try:
        from . import a2a_attr, a2a_module

        security = a2a_module("security")
        context = a2a_attr(security, "A2ASecurityContext").capture()
        for token in (context.bearer_token, *(name_token[0] for name_token in context.peer_tokens)):
            if isinstance(token, str) and len(token) >= _MIN_SECRET_LENGTH:
                secrets.add(token)
    except Exception:
        log.debug("hermes-a2a-ui: no inbound A2A secrets collectable", exc_info=True)
    return [value for value in secrets if value]


def mask_text(text: str, secrets: list[str]) -> str:
    for value in secrets:
        if value in text:
            text = text.replace(value, "[redacted]")
    return text


def mask_json(value: Any, secrets: list[str] | None = None) -> Any:
    """Recursively scrub known credential values out of strings in *value* (defense in
    depth: credentials travel in headers, but a peer may echo them into a body)."""
    if value is None or not secrets:
        return value
    if isinstance(value, str):
        return mask_text(value, secrets)
    if isinstance(value, dict):
        return {key: mask_json(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_json(item, secrets) for item in value]
    return value
