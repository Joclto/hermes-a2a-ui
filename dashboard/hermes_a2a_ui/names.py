"""Conversation display names: the only module that reads and writes
``<HERMES_HOME>/a2a_ui_conversation_names.json``.

A conversation row's title has two sources, in this order:

- a custom name the operator set through ``PUT /conversations/{context_id}/name``
  (stored in this module's file, keyed by context id; survives restarts; the
  conversation need not exist yet when the name is set);
- otherwise an automatic title derived from the conversation's earliest message
  text (``first_message``), or ``null`` when nothing title-worthy remains.

Custom names live only in this plugin's own file — never in the platform's
conversation logs or audit trail, never on the wire, never in a log line.
Credentials are scrubbed from a name before it is stored (the operator may paste
a token into the rename box) and from a title before it is served. The store
degrades explicitly (``NameStoreUnavailable`` -> HTTP 503, ``names.available:
false`` on the list) when the file cannot be read or parsed — the broken file is
reported as-is, never silently overwritten, moved, or recreated.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Optional

log = logging.getLogger(__name__)

NAMES_FILE = "a2a_ui_conversation_names.json"
FORMAT_VERSION = 1
MAX_ENTRIES = 2000
MAX_NAME_LENGTH = 80
TITLE_MAX_LENGTH = 60
TITLE_ELLIPSIS = "…"
CONTEXT_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

# One process-wide gate: the list endpoint and the rename endpoints may be called
# concurrently; every read-modify-write of the names file happens under this lock.
_LOCK = threading.Lock()


class NameValidationError(ValueError):
    """A name or context id failed validation (rendered as HTTP 400)."""


class NameStoreUnavailable(Exception):
    """The names file could not be read, parsed, or written (rendered as HTTP 503
    and ``names.available: false``). Carries a token-free reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _names_path():
    from .localstate import _hermes_home

    return _hermes_home() / NAMES_FILE


def context_id_is_valid(context_id: str) -> bool:
    return bool(CONTEXT_ID_PATTERN.fullmatch(context_id or ""))


def sanitize_name(raw: Any) -> str:
    """The stored form of an operator-entered name: surrounding whitespace trimmed;
    empty, over-long (> MAX_NAME_LENGTH code points), or control-character-bearing
    values raise :class:`NameValidationError`."""
    name = str(raw or "").strip()
    if not name:
        raise NameValidationError("name is empty after trimming surrounding whitespace")
    if len(name) > MAX_NAME_LENGTH:
        raise NameValidationError(f"name is longer than {MAX_NAME_LENGTH} characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise NameValidationError("name contains control characters (U+0000-U+001F, U+007F)")
    return name


def _now() -> str:
    from .state import iso_now

    return iso_now()


def _mask_for_storage(name: str) -> str:
    from . import safety

    return safety.mask_text(name, safety.known_secrets())


def _validate_shape(data: Any) -> Optional[dict[str, dict]]:
    """The names map when *data* matches the on-disk format exactly, else ``None``."""
    if not isinstance(data, dict) or data.get("version") != FORMAT_VERSION \
            or not isinstance(data.get("names"), dict):
        return None
    for context_id, entry in data["names"].items():
        if not isinstance(context_id, str) or not isinstance(entry, dict) \
                or not isinstance(entry.get("name"), str) \
                or not isinstance(entry.get("set_at"), str):
            return None
    return data["names"]


def _read_map() -> tuple[dict[str, dict], Optional[str]]:
    """(names map, corruption reason). A missing file is an empty store, not an
    error; a present but unreadable or invalid file yields an empty map plus a
    reason so callers degrade explicitly — and never touch the broken file."""
    path = _names_path()
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"conversation names file could not be read ({exc.__class__.__name__})"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {}, f"conversation names file is not valid JSON ({exc.__class__.__name__})"
    names_map = _validate_shape(data)
    if names_map is None:
        return {}, "conversation names file has an unexpected structure"
    return names_map, None


def _write_map(names_map: dict[str, dict]) -> None:
    try:
        # Public plugin API: temp file staged beside the target + fsync + os.replace;
        # the temp file is removed on any failure and the previous file survives.
        from utils import atomic_json_write

        atomic_json_write(_names_path(), {"version": FORMAT_VERSION, "names": names_map})
    except Exception as exc:
        raise NameStoreUnavailable(
            f"conversation names file could not be written ({exc.__class__.__name__})") from exc


def _pruned(names_map: dict[str, dict]) -> dict[str, dict]:
    """Cap the store: beyond MAX_ENTRIES the oldest entries (by set_at) are dropped."""
    if len(names_map) <= MAX_ENTRIES:
        return names_map
    ordered = sorted(names_map.items(), key=lambda item: (item[1].get("set_at") or "", item[0]))
    return dict(ordered[-MAX_ENTRIES:])


def lookup_map() -> tuple[dict[str, dict], Optional[str]]:
    """(custom names keyed by context id, corruption reason or None) for the
    conversation list. The caller must not mutate the map."""
    with _LOCK:
        return _read_map()


def set_name(context_id: str, raw_name: Any) -> str:
    """Store *raw_name* for *context_id* (trimmed, credential-masked) and return
    the stored value. The conversation need not exist yet — the name takes effect
    when it appears. Raises :class:`NameValidationError` (HTTP 400) or
    :class:`NameStoreUnavailable` (HTTP 503)."""
    name = sanitize_name(raw_name)
    with _LOCK:
        current, error = _read_map()
        if error:
            raise NameStoreUnavailable(error)
        entry = {"name": _mask_for_storage(name), "set_at": _now()}
        updated = dict(current)
        updated[context_id] = entry
        _write_map(_pruned(updated))
        return entry["name"]


def clear_name(context_id: str) -> bool:
    """Drop the custom name for *context_id*; ``True`` when one existed.
    Raises :class:`NameStoreUnavailable` (HTTP 503)."""
    with _LOCK:
        current, error = _read_map()
        if error:
            raise NameStoreUnavailable(error)
        if context_id not in current:
            return False
        updated = dict(current)
        del updated[context_id]
        _write_map(updated)
        return True


def auto_title(entries: list) -> tuple[Optional[str], Optional[str]]:
    """(title, "first_message") from the earliest-by-ts entry's text, whatever its
    role: whitespace runs collapsed to single spaces, ends trimmed, truncated to
    TITLE_MAX_LENGTH code points with a trailing ellipsis only when actually cut.
    (None, None) when no entry carries title-worthy text."""
    if not entries:
        return None, None
    first = min(entries, key=lambda entry: entry.get("ts")
                if isinstance(entry.get("ts"), (int, float)) else 0)
    collapsed = " ".join(str(first.get("text") or "").split())
    if not collapsed:
        return None, None
    if len(collapsed) > TITLE_MAX_LENGTH:
        return collapsed[:TITLE_MAX_LENGTH] + TITLE_ELLIPSIS, "first_message"
    return collapsed, "first_message"


def resolve_title(entries: list, custom_entry: Optional[dict],
                  secrets: Optional[list[str]] = None) -> tuple[Optional[str], Optional[str]]:
    """(title, title_source) for one list row: the custom name when one is stored,
    else the auto title. Titles are credential-masked with *secrets* (collected
    once per list request by the caller) before they are served."""
    if isinstance(custom_entry, dict) and custom_entry.get("name"):
        title, source = str(custom_entry["name"]), "custom"
    else:
        title, source = auto_title(entries)
    if title and secrets:
        from . import safety

        title = safety.mask_text(title, secrets)
    return title, source
