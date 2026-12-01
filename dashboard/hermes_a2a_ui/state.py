"""In-process state for the hermes-a2a-ui backend.

Three bounded, thread-safe pieces:

- ``exchanges``: panel-initiated peer calls (the ``/call`` -> ``/exchanges/{id}`` lifecycle).
  Exchanges run on their own daemon threads; records carry the peer auth headers but
  those are internal-only and never serialized (``ExchangeRecord.view`` is exhaustive).
- ``traffic``: the ring buffer behind ``GET /traffic`` (default 200 entries).
- ``hub``: event fan-out — the sanctioned ``hermes_cli.plugin_events.broadcast_plugin_event``
  channel for the desktop half, plus the optional ``/events`` WebSocket for the dashboard.

Everything is reset-able for tests via ``reset_all()``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict, deque
from datetime import UTC, datetime
from typing import Any, Optional

log = logging.getLogger(__name__)

# Exchange states, mirroring the A2A task lifecycle as the panel sees it.
EXCHANGE_QUEUED = "queued"
EXCHANGE_WORKING = "working"
EXCHANGE_COMPLETED = "completed"
EXCHANGE_FAILED = "failed"
EXCHANGE_INPUT_REQUIRED = "input-required"
EXCHANGE_CANCELED = "canceled"
TERMINAL_EXCHANGE_STATES = frozenset({EXCHANGE_COMPLETED, EXCHANGE_FAILED, EXCHANGE_INPUT_REQUIRED, EXCHANGE_CANCELED})

# Bounds (env-overridable so operators can trade memory for history; tests use small caps).
def _env_limit(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


TRAFFIC_LIMIT_DEFAULT = 200
EXCHANGE_LIMIT_DEFAULT = 200
PROGRESS_LIMIT = 100  # per-exchange streaming progress events kept in memory


def iso_now() -> str:
    """ISO 8601 UTC timestamp with millisecond precision (same shape as A2A v1.0 timestamps)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class ExchangeRecord:
    """One panel-initiated call to a peer. ``view()`` is the ONLY serialized shape.

    Internal-only fields (``_headers`` holding bearer tokens, the raw peer card,
    the remote task id) must never appear on the view: the token boundary is that
    peer credentials exist outside this class solely as booleans/counts elsewhere.
    """

    def __init__(self, peer_label: str, message: str, context_id: str, task_id: str):
        self.exchange_id = "xchg-" + uuid.uuid4().hex[:16]
        self.state = EXCHANGE_QUEUED
        self.peer = peer_label
        self.message_length = len(message)
        self.context_id = context_id
        self.task_id = task_id
        self.reply = ""
        self.artifacts: list[str] = []
        self.error: dict[str, str] = {}
        self.warning: dict[str, Any] = {}  # non-fatal notice, e.g. token_withheld (cross-origin rpc_url)
        self.redirect: dict[str, Any] = {}  # set when a peer answered 3xx (never followed)
        self.http_status: Optional[int] = None
        self.progress: deque[dict] = deque(maxlen=PROGRESS_LIMIT)
        self.created_ts = time.time()
        self.created_iso = iso_now()
        self.updated_iso = self.created_iso
        self.finished_iso = ""
        self.duration_ms: Optional[float] = None
        self.cancel_requested = False
        # Internal-only (never serialized, never logged):
        self._headers: dict[str, str] = {}
        self._rpc_url = ""
        self._remote_task_id = ""
        self._card: Optional[dict] = None
        self._started = self.created_ts

    def touch(self) -> None:
        self.updated_iso = iso_now()

    def _served_artifacts(self) -> list[str]:
        """Artifact texts as the view lists them. Real streaming peers deliver the final
        answer as an ``artifactUpdate`` that the engine also promotes to ``reply`` — an
        artifact identical to the reply must not surface a second time, and repeated
        frames (same text) list once, in first-occurrence order. When ``reply`` is empty
        (failure, cancel) every distinct artifact is served as-is."""
        served: list[str] = []
        for artifact in self.artifacts:
            if artifact and artifact != self.reply and artifact not in served:
                served.append(artifact)
        return served

    def view(self) -> dict[str, Any]:
        duration = None
        if self.state in TERMINAL_EXCHANGE_STATES and self.duration_ms is None:
            duration = round((time.time() - self._started) * 1000, 1)
        return {
            "exchange_id": self.exchange_id,
            "state": self.state,
            "peer": self.peer,
            "context_id": self.context_id,
            "task_id": self.task_id,
            "remote_task_id": self._remote_task_id,
            "message_length": self.message_length,
            "reply": self.reply,
            "artifacts": self._served_artifacts(),
            "error": dict(self.error),
            "warning": dict(self.warning),
            "redirect": dict(self.redirect),
            "http_status": self.http_status,
            "progress": list(self.progress),
            "created": self.created_iso,
            "updated": self.updated_iso,
            "finished": self.finished_iso,
            "duration_ms": self.duration_ms if self.duration_ms is not None else duration,
            "cancel_requested": self.cancel_requested,
        }


class ExchangeRegistry:
    """Exchange records, newest last. Terminal records are trimmed to ``cap``; in-flight
    exchanges are never evicted."""

    def __init__(self, cap: int):
        self.cap = cap
        self._items: OrderedDict[str, ExchangeRecord] = OrderedDict()
        self._lock = threading.Lock()

    def add(self, rec: ExchangeRecord) -> None:
        with self._lock:
            self._items[rec.exchange_id] = rec
            self._trim_locked()

    def get(self, exchange_id: str) -> Optional[ExchangeRecord]:
        with self._lock:
            return self._items.get(exchange_id)

    def _trim_locked(self) -> None:
        terminal = [eid for eid, rec in self._items.items() if rec.state in TERMINAL_EXCHANGE_STATES]
        excess = max(0, len(terminal) - self.cap)
        for eid in terminal[:excess]:
            self._items.pop(eid, None)

    def active_for_context(self, context_id: str) -> str:
        """Exchange id of the newest non-terminal record on this context, or "" — served
        as the conversation list's ``active_exchange_id`` so a remounting panel can
        re-adopt an in-flight call it lost with its component state."""
        with self._lock:
            found = ""
            for rec in self._items.values():  # insertion order = creation order: keep the newest
                if rec.context_id == context_id and rec.state not in TERMINAL_EXCHANGE_STATES:
                    found = rec.exchange_id
            return found

    def terminal_count(self) -> int:
        with self._lock:
            return sum(1 for rec in self._items.values() if rec.state in TERMINAL_EXCHANGE_STATES)

    def reset(self) -> None:
        with self._lock:
            self._items.clear()


class TrafficRing:
    """Bounded ring of panel-initiated traffic records (``GET /traffic``)."""

    def __init__(self, limit: int):
        self.maxlen = max(1, int(limit))
        self._items: deque[dict] = deque()
        self._lock = threading.Lock()

    def add(self, record: dict) -> None:
        with self._lock:
            self._items.append(record)
            while len(self._items) > self.maxlen:
                self._items.popleft()

    def tail(self, limit: int) -> list[dict]:
        with self._lock:
            items = list(self._items)
        return items[-max(1, limit):] if limit < len(items) else items

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


class EventHub:
    """``task.update`` / ``traffic.new`` fan-out.

    Primary channel: ``broadcast_plugin_event('hermes-a2a-ui', ...)`` (reaches the desktop
    half; a no-op where no client is attached). Secondary: the plugin's own ``/events``
    WebSocket subscribers. REST polling always remains the fallback.
    """

    def __init__(self, plugin_id: str):
        self._plugin_id = plugin_id
        self._subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._lock = threading.Lock()

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subs.add((loop, queue))
        return loop, queue

    def unsubscribe(self, handle: tuple[asyncio.AbstractEventLoop, asyncio.Queue]) -> None:
        with self._lock:
            self._subs.discard(handle)

    def publish(self, event: str, payload: dict) -> None:
        """Fire-and-forget; never raises, never logs payload content (payloads are token-free
        by construction: ids, states, targets — never peer text or credentials)."""
        try:
            from hermes_cli.plugin_events import broadcast_plugin_event

            broadcast_plugin_event(self._plugin_id, event, payload)
        except Exception:
            log.debug("hermes-a2a-ui: plugin event broadcast unavailable", exc_info=True)
        frame = {"type": event, **payload, "ts": iso_now()}
        with self._lock:
            subs = list(self._subs)
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(self._offer, queue, frame)
            except RuntimeError:
                pass  # that subscriber's loop is already closed; it will unsubscribe

    @staticmethod
    def _offer(queue: asyncio.Queue, frame: dict) -> None:
        try:
            queue.put_nowait(frame)
        except asyncio.QueueFull:
            pass  # a slow dashboard client drops live frames; REST polling is the fallback

    def reset(self) -> None:
        with self._lock:
            self._subs.clear()


exchanges = ExchangeRegistry(_env_limit("HERMES_A2A_UI_EXCHANGE_LIMIT", EXCHANGE_LIMIT_DEFAULT))
traffic = TrafficRing(_env_limit("HERMES_A2A_UI_TRAFFIC_LIMIT", TRAFFIC_LIMIT_DEFAULT))
hub = EventHub("hermes-a2a-ui")


def reset_all() -> None:
    """Clear all in-process state (used between tests)."""
    exchanges.reset()
    traffic.clear()
    hub.reset()
