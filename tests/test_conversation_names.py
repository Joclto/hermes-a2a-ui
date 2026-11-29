"""Conversation titles and custom names: the auto-title rules, the rename
endpoints' validation, persistence across "restarts" (fresh store reads), the
2000-entry cap, atomic writes, and the corrupted-file degradation (the list keeps
serving with ``names.available: false``; PUT/DELETE answer 503 and never touch
the broken file)."""

from __future__ import annotations

import json
import re

from conftest import TOKEN_ALPHA, assert_no_tokens, call_and_wait
from fake_peer import FakePeer

NAMES_FILE = "a2a_ui_conversation_names.json"


def _run_one_call(client, peer_config, message="hello there"):
    with FakePeer(token=TOKEN_ALPHA) as peer:
        peer_config["a2a_agents"]["alpha"]["url"] = peer.base_url
        view, final = call_and_wait(client, {"peer": "alpha", "message": message})
        assert final["state"] == "completed"
    return view, final


def _list_row(client, context_id):
    payload = client.get("/conversations").json()
    return next(c for c in payload["conversations"] if c["context_id"] == context_id)


# --- Auto titles ---------------------------------------------------------------------------


def test_auto_title_from_first_message(console, peer_config):
    context_id = _run_one_call(console.client, peer_config, message="Plan the quarterly review")[0]["context_id"]
    row = _list_row(console.client, context_id)
    assert row["title"] == "Plan the quarterly review"
    assert row["title_source"] == "first_message"
    assert_no_tokens(console.client.get("/conversations").text)


def test_auto_title_collapses_whitespace_runs(console, peer_config):
    message = "first line\n   second\t\ttabbed\n\nthird"
    context_id = _run_one_call(console.client, peer_config, message=message)[0]["context_id"]
    row = _list_row(console.client, context_id)
    assert row["title"] == "first line second tabbed third"
    assert row["title_source"] == "first_message"


def test_auto_title_truncates_at_60_code_points(console, peer_config):
    message = "x" * 100
    context_id = _run_one_call(console.client, peer_config, message=message)[0]["context_id"]
    row = _list_row(console.client, context_id)
    assert row["title"] == "x" * 60 + "…"
    assert len(row["title"]) == 61


def test_auto_title_keeps_exactly_60_without_ellipsis(console, peer_config):
    message = "y" * 60
    context_id = _run_one_call(console.client, peer_config, message=message)[0]["context_id"]
    row = _list_row(console.client, context_id)
    assert row["title"] == "y" * 60
    assert row["title_source"] == "first_message"


def test_auto_title_null_when_first_text_blank(console, peer_config):
    """A first message of pure whitespace yields title=null, title_source=null."""
    context_id = _run_one_call(console.client, peer_config, message="   \n\t  ")[0]["context_id"]
    row = _list_row(console.client, context_id)
    assert row["title"] is None
    assert row["title_source"] is None


def test_auto_title_earliest_by_ts_any_role(console, peer_config, isolated_hermes_home):
    """The earliest entry by ts decides, whatever its role — an inbound agent
    message predating the first user message still titles the row."""
    from plugins.platforms.a2a import protocol as a2a_protocol

    context_id = _run_one_call(console.client, peer_config, message="the real question")[0]["context_id"]
    # Backdate the user entry, then add an older inbound agent entry.
    entries = a2a_protocol.load_conversation(context_id, limit=0)
    entries[0]["ts"] = entries[0]["ts"] - 100
    path = isolated_hermes_home / "a2a_conversations" / f"{context_id}.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"ts": entries[0]["ts"] - 200, "role": "agent",
                             "text": "earlier agent ping", "task_id": "task-early"}, ensure_ascii=False) + "\n")
    row = _list_row(console.client, context_id)
    assert row["title"] == "earlier agent ping"


def test_auto_title_masks_known_secret(console, peer_config):
    """A credential typed into the first message never survives into the title."""
    context_id = _run_one_call(console.client, peer_config, message=f"key is {TOKEN_ALPHA} ok")[0]["context_id"]
    row = _list_row(console.client, context_id)
    assert TOKEN_ALPHA not in row["title"]
    assert "[redacted]" in row["title"]


# --- Custom names --------------------------------------------------------------------------


def test_custom_name_overrides_auto_title(console, peer_config):
    context_id = _run_one_call(console.client, peer_config, message="question text")[0]["context_id"]
    response = console.client.put(f"/conversations/{context_id}/name", json={"name": "  Review plan  "})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "context_id": context_id, "name": "Review plan",
                               "title_source": "custom"}
    row = _list_row(console.client, context_id)
    assert row["title"] == "Review plan"
    assert row["title_source"] == "custom"


def test_delete_name_returns_to_auto_title(console, peer_config):
    context_id = _run_one_call(console.client, peer_config, message="question text")[0]["context_id"]
    assert console.client.put(f"/conversations/{context_id}/name", json={"name": "custom"}).status_code == 200
    assert _list_row(console.client, context_id)["title_source"] == "custom"
    cleared = console.client.delete(f"/conversations/{context_id}/name")
    assert cleared.status_code == 200
    assert cleared.json() == {"ok": True, "context_id": context_id, "cleared": True}
    row = _list_row(console.client, context_id)
    assert row["title"] == "question text"
    assert row["title_source"] == "first_message"
    again = console.client.delete(f"/conversations/{context_id}/name")
    assert again.json() == {"ok": True, "context_id": context_id, "cleared": False}


def test_set_name_for_unknown_context_persists_for_later(console, peer_config):
    """The conversation need not exist: the name is stored and applies when the
    conversation appears."""
    response = console.client.put("/conversations/ctx-future-name-test/name", json={"name": "early bird"})
    assert response.status_code == 200
    assert response.json()["name"] == "early bird"
    context_id = _run_one_call(console.client, peer_config, message="auto text")[0]["context_id"]
    # The future context has no conversation row; the existing one is unaffected.
    rows = console.client.get("/conversations").json()["conversations"]
    assert all(row["context_id"] != "ctx-future-name-test" for row in rows)
    # Simulate the future conversation appearing: write a log for that context.
    from plugins.platforms.a2a import protocol as a2a_protocol

    a2a_protocol.persist_message("ctx-future-name-test", "user", "hello")
    row = _list_row(console.client, "ctx-future-name-test")
    assert row["title"] == "early bird"
    assert row["title_source"] == "custom"


# --- Validation (400, file untouched) --------------------------------------------------------


def _names_file_bytes(isolated_hermes_home):
    path = isolated_hermes_home / NAMES_FILE
    return path.read_bytes() if path.exists() else None


def test_name_validation_400s_leave_file_unchanged(console, peer_config, isolated_hermes_home):
    context_id = _run_one_call(console.client, peer_config)[0]["context_id"]
    assert console.client.put(f"/conversations/{context_id}/name", json={"name": "keeper"}).status_code == 200
    before = _names_file_bytes(isolated_hermes_home)

    cases = [
        ("empty after trim", {"name": "   "}),
        ("too long", {"name": "n" * 81}),
        ("newline", {"name": "bad\nname"}),
        ("tab", {"name": "bad\tname"}),
        ("nul", {"name": "bad\x00name"}),
        ("delete", None),  # missing field -> 422 FastAPI validation
    ]
    for label, body in cases:
        if body is None:
            response = console.client.put(f"/conversations/{context_id}/name", json={})
            assert response.status_code == 422, label
        else:
            response = console.client.put(f"/conversations/{context_id}/name", json=body)
            assert response.status_code == 400, label
            assert response.json()["detail"], label
    # "bad id!" (space) stays 400 at the route; "..%2Fescape" is normalized away by
    # the HTTP layer (starlette redirects/normalizes dot segments) and 404s before
    # the route — either way it never reaches the names file.
    assert console.client.put("/conversations/bad id!/name", json={"name": "x"}).status_code in (400, 422)
    assert console.client.put(f"/conversations/{'x' * 129}/name", json={"name": "x"}).status_code == 400
    assert console.client.delete(f"/conversations/{'x' * 129}/name").status_code == 400
    # A control-character name on a VALID context id is still 400.
    assert console.client.put(f"/conversations/{context_id}/name", json={"name": "ok\x7f"}).status_code == 400
    assert _names_file_bytes(isolated_hermes_home) == before
    # Exactly 80 code points is fine.
    response = console.client.put(f"/conversations/{context_id}/name", json={"name": "z" * 80})
    assert response.status_code == 200


def test_boundary_context_ids_accepted(console, peer_config):
    for context_id in ("ctx-a", "A_b:1.2-3", "x" * 128):
        response = console.client.put(f"/conversations/{context_id}/name", json={"name": "n"})
        assert response.status_code == 200, context_id
        assert console.client.delete(f"/conversations/{context_id}/name").json()["ok"] is True


# --- Persistence (restart semantics) -----------------------------------------------------------


def test_name_survives_restart_and_set_at_is_iso_utc(console, peer_config, isolated_hermes_home):
    context_id = _run_one_call(console.client, peer_config)[0]["context_id"]
    response = console.client.put(f"/conversations/{context_id}/name", json={"name": "durable"})
    assert response.status_code == 200
    raw = (isolated_hermes_home / NAMES_FILE).read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["version"] == 1
    entry = data["names"][context_id]
    assert entry["name"] == "durable"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", entry["set_at"]), entry["set_at"]
    # "Restart": a fresh TestClient over the same temporary home still sees the name.
    console.state.reset_all()
    row = _list_row(console.client, context_id)
    assert row["title"] == "durable"
    assert row["title_source"] == "custom"


def test_entry_cap_2000_drops_oldest(console, isolated_hermes_home):
    from hermes_a2a_ui import names

    for index in range(names.MAX_ENTRIES + 5):
        response = console.client.put(f"/conversations/ctx-cap-{index:05d}/name", json={"name": f"n{index}"})
        assert response.status_code == 200
    data = json.loads((isolated_hermes_home / NAMES_FILE).read_text(encoding="utf-8"))
    assert len(data["names"]) == names.MAX_ENTRIES
    assert "ctx-cap-00000" not in data["names"]      # oldest dropped
    assert "ctx-cap-00004" not in data["names"]
    assert "ctx-cap-00005" in data["names"]          # first survivor
    assert f"ctx-cap-{names.MAX_ENTRIES + 4:05d}" in data["names"]  # newest kept


# --- Atomic writes ---------------------------------------------------------------------------


def test_atomic_write_leaves_no_temp_files(console, peer_config, isolated_hermes_home):
    context_id = _run_one_call(console.client, peer_config)[0]["context_id"]
    for index in range(5):
        assert console.client.put(
            f"/conversations/{context_id}/name", json={"name": f"v{index}"}).status_code == 200
    assert console.client.delete(f"/conversations/{context_id}/name").status_code == 200
    assert console.client.put(f"/conversations/{context_id}/name", json={"name": "final"}).status_code == 200
    leftovers = [p.name for p in isolated_hermes_home.iterdir()
                 if p.is_file() and p.name not in (NAMES_FILE, "a2a_audit.jsonl", "SOUL.md")]
    assert leftovers == [], f"temp files left behind: {leftovers}"
    # No stray temp file beside the names file either (atomic write's stage file).
    stray = [p.name for p in isolated_hermes_home.iterdir() if p.name.startswith(".a2a_ui_conversation_names")]
    assert stray == [], f"temp stage files left behind: {stray}"


# --- Corrupted file: explicit degradation, bytes untouched -------------------------------------


def _corrupt(isolated_hermes_home):
    (isolated_hermes_home / NAMES_FILE).write_bytes(b"{not json at all")
    return b"{not json at all"


def test_corrupted_file_list_still_serves(console, peer_config, isolated_hermes_home):
    context_id = _run_one_call(console.client, peer_config, message="still listed")[0]["context_id"]
    original = _corrupt(isolated_hermes_home)
    payload = console.client.get("/conversations").json()
    assert payload["available"] is True
    assert payload["names"]["available"] is False
    assert payload["names"]["reason"]
    row = _list_row(console.client, context_id)
    assert row["title"] == "still listed"       # auto title still works
    assert row["title_source"] == "first_message"
    assert (isolated_hermes_home / NAMES_FILE).read_bytes() == original


def test_corrupted_file_put_and_delete_503(console, peer_config, isolated_hermes_home):
    context_id = _run_one_call(console.client, peer_config)[0]["context_id"]
    original = _corrupt(isolated_hermes_home)
    put = console.client.put(f"/conversations/{context_id}/name", json={"name": "nope"})
    assert put.status_code == 503
    body = put.json()
    assert body["ok"] is False and body["available"] is False and body["reason"]
    delete = console.client.delete(f"/conversations/{context_id}/name")
    assert delete.status_code == 503
    assert delete.json()["ok"] is False
    assert (isolated_hermes_home / NAMES_FILE).read_bytes() == original


def test_corrupted_file_structure_reported(console, peer_config, isolated_hermes_home):
    context_id = _run_one_call(console.client, peer_config)[0]["context_id"]
    (isolated_hermes_home / NAMES_FILE).write_text(json.dumps({"version": 99, "names": []}), encoding="utf-8")
    payload = console.client.get("/conversations").json()
    assert payload["names"]["available"] is False
    assert "structure" in payload["names"]["reason"]
    put = console.client.put(f"/conversations/{context_id}/name", json={"name": "x"})
    assert put.status_code == 503
    delete = console.client.delete(f"/conversations/{context_id}/name")
    assert delete.status_code == 503


def test_unreadable_file_reported_not_replaced(console, monkeypatch, isolated_hermes_home):
    """A file that exists but cannot be opened is reported with available=false and
    left byte-for-byte alone."""
    from hermes_a2a_ui import names as names_module

    path = isolated_hermes_home / NAMES_FILE
    path.write_bytes(b'{"version": 1, "names": {}}')
    original = path.read_bytes()
    real_read_text = type(path).read_text

    def denied(self, *args, **kwargs):
        if self.name == NAMES_FILE:
            raise PermissionError("denied by test")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", denied)
    names_map, reason = names_module.lookup_map()
    assert names_map == {}
    assert reason and "could not be read" in reason
    assert path.read_bytes() == original


# --- Token hygiene ----------------------------------------------------------------------------


def test_name_endpoints_never_leak_tokens(console, peer_config, isolated_hermes_home):
    """A token typed into the rename box is masked before storage; responses and
    the on-disk file never carry the literal."""
    context_id = _run_one_call(console.client, peer_config)[0]["context_id"]
    response = console.client.put(f"/conversations/{context_id}/name", json={"name": f"leaky {TOKEN_ALPHA}"})
    assert response.status_code == 200
    assert TOKEN_ALPHA not in response.text
    row = _list_row(console.client, context_id)
    assert TOKEN_ALPHA not in json.dumps(row)
    assert "[redacted]" in row["title"]
    on_disk = (isolated_hermes_home / NAMES_FILE).read_text(encoding="utf-8")
    assert TOKEN_ALPHA not in on_disk
    assert_no_tokens(console.client.get("/conversations").text)
    deleted = console.client.delete(f"/conversations/{context_id}/name")
    assert TOKEN_ALPHA not in deleted.text


def test_names_file_untouched_by_message_thread_endpoints(console, peer_config, isolated_hermes_home):
    """GET /conversations/{context_id} keeps its response shape — no title fields —
    and the thread endpoint never creates or touches the names file."""
    context_id = _run_one_call(console.client, peer_config, message="thread shape")[0]["context_id"]
    assert not (isolated_hermes_home / NAMES_FILE).exists()
    payload = console.client.get(f"/conversations/{context_id}?limit=200").json()
    assert "title" not in payload
    assert "names" not in payload
    assert not (isolated_hermes_home / NAMES_FILE).exists()
