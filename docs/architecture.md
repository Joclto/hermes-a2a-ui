# hermes-a2a-ui — Architecture

`hermes-a2a-ui` is a third-party Hermes plugin that adds a human-facing console for the
built-in A2A platform plugin (`plugins/platforms/a2a/`). This document describes the
deliverable as of 0.2.0: the repository skeleton, the Python backend mounted at
`/api/plugins/hermes-a2a-ui/`, the desktop half (`desktop/plugin.js` — a native Hermes
Desktop page at `/a2a`), their test suites, and the design decisions behind them.

## What it is

The built-in A2A plugin gives the *agent* five outbound tools and an inbound adapter, but
no human-facing surface. hermes-a2a-ui gives the operator a backend API (and later a panel)
to: inspect configured peers and their Agent Cards, start conversations with peers from a
panel, list a peer's own tasks, and browse persisted conversations and the audit log.
The live inbound task store was removed in 0.2.0 (see "Public interfaces only" below):
its listing, detail, and cancel require the running adapter object, and the public plugin
surface has no path to it.

The backend is the plugin's only peer-facing entry point. Peer tokens are used inside the
backend only and never appear in any response, log line, event, or exception text; the
test suite asserts this for the serialized text of every endpoint.

**Public interfaces only (catalog rule 9).** The plugin extends Hermes through the
interfaces on the official public plugin API list only (`hermes_cli/data/plugin_api.json`,
published as `website/docs/developer-guide/plugins/public-api.md`). What this plugin
touches: `hermes_cli.config.load_config_readonly`, `hermes_cli.plugin_events`,
`hermes_constants` (incl. `get_hermes_home`), `gateway.config`,
`gateway.platforms._shared.get_scoped_secret`, `gateway.status`
(`read_runtime_status`, `runtime_status_is_stale`, `profile_platforms_from_multiplexer`,
`profile_name_for_home`), `tools.url_safety.is_safe_url`, and the built-in A2A platform
plugin's public names (`plugins.platforms.a2a.protocol.*` / `security.*` / `tools.*`
without a leading underscore). The judgment is enforced by `hermes plugins validate`,
whose *private core imports* check scans every Python source against the public list —
the acceptance bar is an empty `warnings` array. The built-in platform's private
peer-wire helpers are re-implemented locally in `peerwire.py` (below); the local
task-store decision above exists because no public surface reaches the running adapter.

## Layout

```
hermes-a2a-ui/
  plugin.yaml               manifest (no tools/hooks/commands declared; requires_hermes >= 0.23.2)
  __init__.py               no-op register(ctx)
  pyproject.toml            metadata only; zero runtime deps (fastapi comes from Hermes); dev extra: pytest; no [build-system] — the plugin is loaded in place (a build backend would make `hermes plugins enable` build it and fail on the flat layout)
  desktop/
    plugin.js               the desktop half: /a2a page, sidebar row, palette entry, en/zh bundles
  dashboard/
    manifest.json           {"name": "hermes-a2a-ui", "api": "plugin_api.py"}
    plugin_api.py           path-loads below, exports router
    hermes_a2a_ui/
      __init__.py           lazy-import helpers + PluginUnavailable
      state.py              exchange registry, traffic ring, event hub (all bounded, thread-safe)
      safety.py             temporary-URL guard (SSRF), loopback classification (stdlib), known-secret collection + masking
      peerwire.py           local copies of the built-in platform's private peer-wire helpers (public names only elsewhere)
      peerhttp.py           no-redirect opener for every request that may carry a token (all peers); structured 3xx results
      peers.py              peer listing/probing, card fetching, summaries, v1.0 findings
      exchange.py           /call engine: blocking send + SSE streaming, cancel
      localstate.py         /status (runtime-status connection truth), local card, conversations, audit tail
      names.py              custom conversation names: one JSON file under HERMES_HOME (atomic write, 2000-entry cap, explicit degradation)
      routes.py             the APIRouter
  tests/                    pytest suite + stdlib fake peer + desktop smoke harness
  scripts/test.ps1          the test commands, parameterized by env vars
  docs/architecture.md      this file
```

`plugin_api.py` is loaded by the dashboard's `import_user_code` **by file path** (no
package context), so the implementation lives in the sibling `hermes_a2a_ui` package and
`plugin_api.py` inserts its own directory on `sys.path` before importing the router.

## Reuse, not re-implementation

Everything peer-related goes through the built-in plugin's modules, imported lazily
inside functions (`hermes_a2a_ui/__init__.py:a2a_module`) — **public names only**
(catalog rule 9):

| Concern | Reused from `plugins.platforms.a2a` |
|---|---|
| Reply/artifact extraction | `protocol.extract_text`, `protocol.unwrap_send_message_response` |
| Outbound redaction | `security.redact_outbound` |
| Audit | `security.audit` |
| Security context (token booleans, bind host) | `security.A2ASecurityContext.capture()` |
| Conversation persistence | `protocol.persist_message`, `protocol.load_conversation`, `protocol.list_conversations` |
| Metrics | `protocol.metrics` (read-only: `snapshot()` only; the panel never writes the counters) |
| Task ids / context ids / wire shapes | `protocol.new_task_id`, `protocol.new_context_id`, `protocol.text_message`, `protocol.PROTOCOL_VERSION` |
| SSRF policy | `tools.url_safety.is_safe_url` (via `safety.guard_temporary_url`) |

The built-in platform's peer-wire helpers are private (leading underscore) and therefore
not reusable under rule 9; `dashboard/hermes_a2a_ui/peerwire.py` carries this plugin's
own copies, semantics mirrored step for step from the built-in source:

| Concern | Local copy in `hermes_a2a_ui.peerwire` |
|---|---|
| Config read (`a2a_agents`, read-only) | `load_config` over the public `hermes_cli.config.load_config_readonly` |
| Peer/config resolution | `configured_peers`, `peer_from_entry`, `resolve_peer` (name or ad-hoc URL) |
| Auth headers | `auth_header` |
| Card fetch (v1.0 path + v0.2 alias) | `fetch_card` (no redirects, for every peer — the built-in default follows them; see the redirect rules below) |
| JSONRPC interface selection / RPC URL | `select_jsonrpc_interface`, `rpc_url` |
| Outbound HTTP | `http_json` / `http_get_json` / `http_post_json` (blocking path, every peer — redirects refused, see below); SSE stream implemented here over stdlib urllib with the same timeout conventions |

`tests/test_peerwire_parity.py` diffs every local copy against the built-in original
when that import is possible (the test tree is exempt from the public-names rule) and
skips with the reason when it is not. Connection truth for `GET /status` comes from the
public `gateway.status` runtime record instead of any adapter object (below).

If any import fails (`ImportError`/`AttributeError`, e.g. the platform plugin is absent
or a public function moved), the affected endpoint answers `{"available": false, "reason": ...}`
instead of a 500. `GET /status` reports `platform_plugin_available` accordingly.

## REST interface

Paths are relative to `/api/plugins/hermes-a2a-ui/` (mounted by the dashboard's plugin API
loader, behind the dashboard's normal auth gate). All handlers that touch the network are
plain `def` (FastAPI worker-threadpool; the event loop never blocks). Malformed input
gets FastAPI's 422; policy violations get 400 with a reason; unknown resources get 404.
A missing built-in plugin gets **200** with `available: false` — never a 500.

| Method & path | Purpose / notes |
|---|---|
| `GET /status` | Inbound state: `platform_enabled`, `port` + `port_source`, `bind_scope` (`loopback`/`widened`), `bind_host`, `card_name`, `token_configured` + `peer_token_count` + `shared_token_configured` (**booleans/counts only**, from `A2ASecurityContext.capture()`), `trusted_peer_count`, `allow_all`, `task_store` (fixed degradation: `{"available": false, "reason": ...}` — no public access path to the adapter store), `metrics` snapshot, `platform_plugin_available`, `plugin_version`, `adapter_connected`, `adapter_state_source`. **Connection truth**: `adapter_connected` is `true` only when a live record from the public `gateway.status.read_runtime_status()` says the `a2a` platform entry is `state == "connected"`; `adapter_state_source` records what answered — `runtime_status` (fresh record), `stale` (record present but expired per `gateway.status`'s own staleness check), or `missing` (no record / no `a2a` entry / `gateway.status` unavailable — under multiplexing the record's `<profile>:a2a` keys are projected with `profile_platforms_from_multiplexer(runtime, profile)` for this home). It never guesses. `port` resolves exactly like the built-in adapter binds its listener: `A2A_PORT` (scoped env), else `platforms.a2a.extra.port` (config), else the adapter default 9900; `port_source` records which rung answered (`env`/`config`/`default` — the `adapter` rung was removed with the adapter object); when the platform is not enabled both are `null` |
| `GET /peers?probe=0\|1` | Configured peers from `a2a_agents`: `name`, `url`, `auth_type`, `auth_configured` (bool), `timeout`, `capabilities`. `probe=1` fetches each card serially with the peer's own credentials; adds `reachable`, `latency_ms`, `protocol`, `agent_name`, `findings`, or `error {kind, message}`. `protocol` reads the card's top-level `protocolVersion`, falling back to its JSONRPC interfaces' `protocolVersion` (see `/peers/{name}/card`). Total budget 15 s (`HERMES_A2A_UI_PROBE_BUDGET` env); exhausted peers get `kind: budget_exhausted` |
| `GET /peers/{name}/card` | Peer card verbatim + human-readable `summary` + `findings`. `summary.protocol_version` follows the v1.0 card layout: top-level `protocolVersion` when present, else the JSONRPC interfaces' `protocolVersion` (all distinct values as a list when they disagree), else `null` — the same rule the conformance check uses (see "Card conformance check") |
| `POST /discover` | body `{url}`: card + summary + findings for any policy-allowed URL. Sends **no credentials**, writes no config, and never follows redirects: a 3xx comes back structured (`reachable: false`, `redirect: {status, location_host}`, `error.kind: "redirected"`). URL policy: http(s) only; loopback always allowed; otherwise the shared SSRF check (`tools.url_safety.is_safe_url`, honors `security.allow_private_urls`) must pass or the endpoint returns 400 |
| `GET /card` | Our own inbound card, fetched over `http://127.0.0.1:<port>/.well-known/agent-card.json` (`<port>` resolves through the same chain as `GET /status`, so an enabled platform without a connected adapter still answers); reports honestly (`available: false`, `platform_enabled: false`) when the platform is off |
| `POST /call` | body `{peer, message, context_id?}`. `peer` is a configured name or an http(s) URL (URL form is SSRF-guarded, no credentials). Returns immediately `{exchange_id, context_id, task_id}`; the call proceeds on a worker thread |
| `GET /exchanges/{id}` | Progress: `state` (`queued`/`working`/`completed`/`failed`/`input-required`/`canceled`), `reply`, `artifacts`, `error`, `redirect` (set when any peer answered 3xx: `status` + `location_host`), `warning` (set when the configured token was withheld because the card named its JSON-RPC interface on another origin: `code: "token_withheld"`, `configured_origin`, `rpc_origin`, `rpc_url`, `message`), `progress` (streaming events, one entry per peer event — duplicates included), `duration_ms`, `remote_task_id`. `artifacts` semantics: artifact texts that differ from `reply`, listed once each in first-arrival order. Real streaming peers deliver the final answer as an `artifactUpdate` that the engine also promotes to `reply`, so an artifact identical to `reply` is **not** repeated and the typical completed view is `artifacts: []`; when `reply` is empty (failure, cancel) the distinct artifacts are served as-is. Both the streaming and the blocking path share this view contract (`ExchangeRecord._served_artifacts`), and the conversation file still records only the single `reply` |
| `POST /exchanges/{id}/cancel` | Cancels: attempts the peer's `CancelTask` **only when** the exchange knows a JSONRPC interface from the peer's card *and* the remote task id (the console's reading of "the card declares support" — v1.0 cards carry no cancel capability flag). Regardless of the peer's answer the local terminal state becomes `canceled`; a late reply cannot overwrite it |
| `POST /rpc` | body `{peer\|url, method, params, timeout?}`: raw JSON-RPC console. No target follows redirects (configured peers and `url` targets alike; 3xx → structured `ok: false` + `redirect: {status, location_host}`, also recorded in the traffic ring). Only configured peers carry credentials, and only when the target is same-origin with the configured address. Only whitelisted A2A JSON-RPC methods are allowed (SendMessage/message/send, GetTask, ListTasks, CancelTask, push-config CRUD); streaming methods are refused with a pointer to `/call`. Request+response land in the traffic ring (masked). Peer HTTP statuses are returned as structured `ok: false` + `http_status` payloads — never as 401/429 responses (the dashboard auth layer owns those codes on this mount) |
| `GET /traffic?limit=` | Panel-initiated traffic ring (default cap 200, `HERMES_A2A_UI_TRAFFIC_LIMIT`): `ts`, `target`, `method`, `http_status`, `latency_ms`, `request`, `response`, `findings` |
| `DELETE /traffic` | Clears the ring |
| `GET /conversations` | Persisted conversations: `context_id`, `message_count`, `first_ts`/`last_ts`, `direction` (from the audit record matching the first message's task id; null when unknown), `peer` (same inference; null when unknown), `origin` (`"panel"` when the first user entry carries the console marker, else null), `active_exchange_id` (the newest non-terminal console exchange on this conversation's context, `""` when none — the field a remounting panel reads to re-adopt an in-flight call; it is an id only, never message content), `title` (the row's display title: the operator's custom name when one is stored, else the automatic title — the earliest message's text with whitespace runs collapsed, cut to 60 code points with a trailing `…`; null when nothing title-worthy remains), `title_source` (`"custom"`, `"first_message"` or null); top-level `names` is `{"available": true}`, or `{"available": false, "reason": ...}` when the names file cannot be read or does not match its format — the list itself still answers |
| `GET /conversations/{context_id}?limit=` | One conversation, chronological, default last 200 |
| `PUT /conversations/{context_id}/name` | body `{name}`: stores an operator-chosen display name for the conversation, which need not exist yet. `context_id` must match `^[A-Za-z0-9_.:-]{1,128}$` (400 otherwise); the name is trimmed and must be 1–80 code points without control characters (400; 422 when the field is missing); it is credential-masked before it is stored and the response's `name` is the stored value. 503 `{ok: false, available: false, reason}` when the names file cannot be read or written |
| `DELETE /conversations/{context_id}/name` | Drops the custom name (`cleared: false` when none was stored); 503 as above |
| `GET /tasks?peer=` | Without `peer`: a fixed structured degradation `{"available": false, "reason": ...}` — the live inbound task store was removed (catalog rule 9: listing needs the running adapter object, and the public plugin surface has no path to it; over the A2A protocol tasks are isolated per caller identity, so a shared token would see only its own tasks — not an equivalent view, and never fabricated). With `peer`: the peer's `ListTasks` when its card advertises a JSONRPC interface. Token scope follows the exchange rule: the configured token rides only to the configured origin; a card naming its JSONRPC interface on another origin gets the request without credentials (after the temporary-URL guard) and the result carries the exchange's structured `warning` (`code: "token_withheld"` with both origins and the masked `rpc_url`) — and a peer JSON-RPC error comes back as `peer_error`, masked like every other peer-supplied payload |
| `GET /tasks/{task_id}` | Same fixed degradation (the route stays so old clients get the structured answer instead of a 404) |
| `POST /tasks/{task_id}/cancel` | Same fixed degradation, with `canceled: false` |
| `GET /audit?limit=&direction=&peer=` | Tail of `a2a_audit.jsonl` (default 200, max 1000), corrupt lines skipped, exact-match filters on `direction`/`peer` |
| `WS /events` (optional) | Pushes `task.update` / `traffic.new` frames + a `hello` frame. Primary channel is `hermes_cli.plugin_events.broadcast_plugin_event('hermes-a2a-ui', ...)`; this socket is the dashboard-side accelerator. REST polling is always the fallback |

### Card conformance check (shared by probe / peer card / discover / local card)

`peers.card_findings` is a lightweight v1.0 conformance pass, not a full validator.
Findings carry `code`, `severity` (`error` / `warning` / `info`) and `message`:

- **Protocol version.** A top-level `protocolVersion` outside `1.0`/`1.0.0` is a
  `warning` (`protocol-version`). When the top level names no version but the
  `supportedInterfaces` entries do — the layout real v1.0 peers ship — that is *legal*
  and yields at most one `info` note (`protocol-version-interface-only`), never a
  warning. Only a card with no version at the top level **and** on no interface gets
  the `protocol-version-missing` warning.
- **Protocol version read-back.** The same fallback (`peers.protocol_version_of`) feeds
  `summary.protocol_version` and the probe's `protocol`: top level first, else the
  JSONRPC interfaces' versions (all distinct values as a list when they disagree), else
  `null`.
- **Structure.** Missing `name` is an `error`; missing `description`, a missing/empty
  `supportedInterfaces` array, no JSONRPC binding, non-http(s) interface/card URLs, and
  mistyped `skills` / `capabilities` are `warnings`.

## Message-send semantics (parity with the built-in tools)

`POST /call` mirrors the built-in send step for step (the wire plumbing from this
plugin's own `peerwire.py` copies — see the parity tests — and the shared steps through
the built-in public names): fetch card (best-effort, to pick the RPC URL) → pick JSONRPC
interface (card `supportedInterfaces` → card `url` → base) →
`security.redact_outbound(message)` → `security.audit("outbound", peer, rpc_id, summary)`
→ `protocol.persist_message(ctx, "user", ...)` → send. On the reply: persist the agent
message into the peer's returned `contextId`. The platform's shared metrics counters are
deliberately **not** written — panel calls never inflate `inbound_total`/`outbound_total`;
the panel reads the counters through `snapshot()` only (see "Metrics" in the reuse table).
Streaming peers (card `capabilities.streaming`) use
`SendStreamingMessage` over SSE (v1.0 PascalCase, same convention as the built-in
`SendMessage`); every `statusUpdate`/`artifactUpdate` becomes a progress event on the
hub; stream closure decides the terminal state. Non-streaming peers get a blocking
`SendMessage`. Both paths reuse the same `security.*` / `protocol.*` primitives.

### Marking panel-initiated records (no built-in signature changed)

Two compatibility-safe markers distinguish console-initiated records; neither changes a
built-in function signature:

1. **Audit**: console-written audit records prefix the summary with `"[hermes-a2a-ui] "`
   (the `security.audit(direction, peer, task_id, summary)` signature is unchanged; the
   marker is data, visible to any audit reader, filterable by string prefix).
2. **Conversations**: the persisted user entry carries
   `input_id="hermes-a2a-ui:<exchange_id>"` — the existing free-form `input_id` field of
   `protocol.persist_message`. The inbound adapter only ever writes
   `"a2a-msg:<hash>"` input ids, and `logged_input` matches them exactly, so a panel
   marker can never collide with adapter retry logic. `GET /conversations` reads this
   prefix into `origin: "panel"`.

## Token boundary (top priority)

- Peer credentials are read through the public surfaces only (`peerwire.auth_header` for
  configured peers, `security.A2ASecurityContext.capture()` for inbound tokens); they
  live in memory inside `ExchangeRecord` internals (`_headers`) that
  `ExchangeRecord.view()` never serializes.
- Status/peer endpoints expose booleans and counts (`token_configured`,
  `auth_configured`, `peer_token_count`, `shared_token_configured`) — never values.
- `safety.known_secrets()` collects the values that must never leak: configured peer
  auth tokens plus the inbound `A2A_BEARER_TOKEN` / `A2A_PEER_TOKENS` values.
  `safety.mask_json` recursively scrubs every string field of the `/rpc` and `/traffic`
  payloads and the `/tasks?peer=` payloads (result and peer JSON-RPC error alike),
  exchange replies/artifacts/errors/progress, the peer card, discover, and probe
  responses (a hostile card may echo the Authorization header it received into any
  card field), and (defense in depth) the
  served `/audit` records and `/conversations` messages, with `[redacted]`.
- Text typed into the panel is additionally masked against known secret values *after*
  `security.redact_outbound`, before it reaches the peer, the audit file, or the
  conversation log.
- Conversation titles follow the same rule (`names.py`): a custom name is masked with
  `safety.mask_text` before it is stored — the rename box accepts pasted text — and
  every title, custom or automatic, is masked before it is served (the earliest message
  of an inbound-started conversation may echo a credential).
- **Everything flowing to disk, audit, or logs is the masked shape** — identical to what
  `view()` returns over the API. This includes the peer's reply text (persisted through
  `protocol.persist_message` only after `safety.mask_text`), artifacts, streaming
  progress, and error texts (an exchange failing on a JSON-RPC error that echoes our
  Authorization header lands masked on the record, so no response or event carries the
  value either).
- No handler logs request headers; exception messages rendered to clients carry only
  status codes, error kinds, or exception class names.
- `tests/test_token_leak.py` asserts, for every endpoint's serialized response text
  (including 404 bodies and WebSocket frames), zero hits for four test token literals —
  including the case where the operator deliberately sends a credential as the message.
  It also runs the acceptance probe: a fake peer that echoes its received Authorization
  header into the reply (blocking and streaming) must leave zero token hits across
  **every file under `HERMES_HOME`**.

On-disk artifacts written by the *built-in* functions keep built-in semantics (the
conversation log and audit file are the agent's own records); the console additionally
masks what it *writes through those functions* (see the previous bullet) and what it
*serves back*.

## Temporary-URL safety

User-entered URLs (`/discover`; `/rpc` and `/call` with a `url`) are validated by
`safety.guard_temporary_url`: http(s) schemes only; loopback hosts are always allowed —
classified by this plugin's own standard-library check (`safety.is_loopback_host`:
`localhost` or any `ipaddress` loopback literal, brackets and one trailing dot
stripped, deliberately strict so unrecognized names still get the SSRF check); anything
else must pass the shared Hermes SSRF guard
(`tools.url_safety.is_safe_url`, which resolves every address and honors
`security.allow_private_urls` while never lifting the cloud-metadata block). Failures
return 400 with the reason.

Since 0.2.2 the redirect and credential rules are the same for every peer — configured
or temporary alike:

1. **Redirects are never followed, for any peer.** Every request that may carry a token
   (card fetch, JSON-RPC POST, SSE stream, remote cancel) runs through
   `hermes_a2a_ui.peerhttp`'s module-local opener (a subclass of
   `urllib.request.HTTPRedirectHandler` whose `redirect_request` returns `None`;
   `build_opener` only, **never** `install_opener` — the gateway process shares the
   global default opener with Hermes itself). A 3xx answer ends as a structured result —
   `redirect: {status, location_host}` plus a token-free `error.kind: "redirected"`
   message — and no second request is issued to the new address (`/discover`, `/rpc`,
   `/peers/{url}/card`, `/tasks?peer=<url>`, and the whole `/call` exchange lifecycle
   incl. the remote `CancelTask`; the exchange fails with `error.kind: "redirected"` and
   carries the same `redirect` payload in its view). This is a deliberate deviation from
   the built-in platform tools (whose `a2a_call` still follows redirects): the built-in
   default opener forwards the `Authorization` header to whatever host the 3xx names.
2. **Credentials are scoped to the configured origin.** The configured token is only
   ever sent to an `rpc_url` that is same-origin with the configured peer address —
   same scheme, host, and port (default ports normalized, http=80/https=443; userinfo on
   either side disqualifies). The comparison is structural, never string-spliced:
   IPv4/IPv6 literal hosts are compressed via `ipaddress` first (`[::1]` and
   `[0:0:0:0:0:0:0:1]` are one origin; a bracketed literal and a following port can
   never splice into each other), and a malformed port (non-numeric or outside 0-65535)
   means "no origin" — the address is treated as cross-origin (token withheld), never
   as a wildcard.
3. **A card-chosen address passes the temporary-URL guard.** When the card names an
   `rpc_url` on a different origin, the request passes `safety.guard_temporary_url`
   before anything is dialed; a refusal ends the exchange with `policy_refused` and no
   request is sent (loopback targets always pass, per the shared policy). Hand-typed
   addresses — which never carry credentials anyway — go through the same guard.
4. **Withheld token is a notice, not a failure.** On a cross-origin `rpc_url` the request
   still goes out, without the token, and the result carries a structured `warning`
   (`code: "token_withheld"`, the two origins, the `rpc_url`, and a `message`). The
   message explains why the token was withheld, the likely consequence (the peer will
   probably answer 401), and two ways to proceed: configure that address as its own peer
   in `a2a_agents` (its token is then only ever sent there), or call it from the Debug
   tab's raw JSON-RPC console with that address typed by hand. A hand-typed address
   never gains token-carrying ability.

## Bounded memory

- Names store: at most 2000 custom conversation names; beyond the cap the oldest by
  `set_at` is dropped.
- Traffic ring: 200 records by default (`HERMES_A2A_UI_TRAFFIC_LIMIT`), oldest evicted.
- Exchange registry: terminal exchanges capped at 200 (`HERMES_A2A_UI_EXCHANGE_LIMIT`);
  in-flight exchanges are never evicted. Streaming progress per exchange: 100 events.
- Probe budget: 15 s total across all peers, serial execution.

## Conversation names

A row's title has two sources, in this order: a custom name the operator set from the
page, else the automatic title — the text of the conversation's earliest message (by
`ts`, whatever its role) with whitespace runs collapsed, cut to 60 code points with a
trailing `…`, or null when nothing title-worthy remains. The peer's own session title is
not available over A2A (a reply carries only the task id, the context id, the state and
the reply text), so titles are derived locally.

Custom names live only in `<HERMES_HOME>/a2a_ui_conversation_names.json`
(`{"version": 1, "names": {"<context_id>": {"name": ..., "set_at": ...}}}`) and are
read and written by `names.py` alone — never by the platform's conversation log or
audit trail, never on the wire, never in a log line. The file is read on every list
request (not cached in memory), rewritten atomically through the public
`utils.atomic_json_write`, and guarded by one process-wide lock. A missing file is an
empty store. A file that cannot be read or does not match the format is reported as-is:
the list answers with automatic titles and `names: {available: false, reason}`, the
rename endpoints answer 503, and the broken file is never overwritten, moved or
recreated.

## Untrusted content

Card bodies, peer replies, artifacts, peer JSON-RPC errors, audit rows, and conversation
titles (which may carry peer text) are placed verbatim into JSON fields — never rendered, HTML-spliced, or reinterpreted. The exact
transformation set applied to peer-derived strings, and nothing else:
`safety.mask_json(..., safety.known_secrets())` over the `/rpc` and `/tasks?peer=`
payloads, exchange replies/artifacts/errors/progress, the peer card, discover, and
probe responses (a hostile card may echo the Authorization header into any of its
fields), the served `/audit` records and `/conversations` messages, plus a 2000-char
clamp on streaming progress text.

## Degradation

All imports of the built-in plugin are lazy and centralized. `ImportError`/missing
attribute → `PluginUnavailable`, rendered per endpoint as `{"available": false,
"reason": "<token-free detail>"}`. `GET /status` additionally reports
`platform_plugin_available: false`. The plugin-own surfaces — the `/audit` and
conversation-file readers (only `hermes_constants` + stdlib), the config-backed peer
listing (public `hermes_cli.config`), and the removed local task-store degradation —
keep answering without the platform plugin; only the shared protocol/security surfaces
need it.

## Events

`state.EventHub.publish(event, payload)` fans out to (1)
`broadcast_plugin_event('hermes-a2a-ui', event, payload)` — the sanctioned desktop channel,
a no-op where no client is attached — and (2) the plugin's `/events` WebSocket
subscribers (bounded queues; a slow client drops live frames). Payloads contain ids,
states, and targets only — never peer text, never credentials. `task.update` fires on
exchange state changes and streaming progress; `traffic.new` on each `/rpc` record.

## The desktop half (`desktop/plugin.js`)

A single disk-plugin ESM file (loaded uncompiled by the Hermes desktop app, so the UI is
built with `jsx()`/`jsxs()` calls, not JSX syntax). Imports resolve to exactly
`@hermes/plugin-sdk`, `react`, and `react/jsx-runtime`; styling uses the app's UI kit
and theme variables only (no hardcoded colors, so light and dark themes both work).

**Surfaces.** Default export: `{ id: 'hermes-a2a-ui', name: 'Hermes A2A UI', version }`.
Three names, three distinct roles: the **plugin id** `hermes-a2a-ui` is the stable
identifier everywhere (plugin.yaml `name`, package name, the `/a2a` route and API
prefixes, env-var prefixes, the plugin-switch record) and never changes; the **display
name** "Hermes A2A UI" is what the plugin list/search and the palette entry show; the
**page title** ("A2A Console" / "A2A 控制台", `titleFull`) is the big heading on the page
itself, with the sidebar row carrying just "A2A".

`register(ctx)` contributes:

- the full page at `/a2a` (`ROUTES_AREA`),
- the sidebar row (`SIDEBAR_NAV_AREA`) — sidebar labels are static strings captured at
  registration, so the nav row and the palette entry re-register inside
  `ctx.i18n.onLocaleChange` and follow a locale switch; they also re-register when the
  plugin-level running state flips (see "Plugin-level running state" below), wearing the
  `navRunning` label ("A2A · running" / "A2A · 进行中") and the `sync` codicon while any
  exchange is in flight,
- the command palette entry `hermes-a2a-ui.open` ("Open Hermes A2A UI" / "打开 Hermes A2A UI"),
- the running-state engine's event subscriptions (below) plus the query-refresh
  subscriptions.

At every moment exactly one nav row and one palette entry are live: each
re-registration first disposes the previous pair, and the running-state subscription
(`hasRunningExchange.subscribe`) also fires immediately on subscribe, which performs the
initial contribution. Flips of individual exchange ids within the set never change the
boolean, so they never re-register.

Strings live in one `en`/`zh` bundle (`ctx.i18n.register` + `usePluginI18n`); the key
sets are asserted equal by the test suite, and every `t('…')` literal in the source must
exist in the bundle.

**Page structure.** A title, a local-status strip (inbound platform, port, bind scope,
token configured, shared metrics — booleans/counts only), then six tabs. When the
backend is not mounted (plugin not in `plugins.enabled`, gateway not restarted, or a
404 from `ctx.rest`), the strip is replaced by a guidance banner naming the two
remediation steps with a Retry button.

| Tab | Contents |
|---|---|
| Overview | one card per configured peer (status dot, latency, protocol version, card name, token state, capability tags, findings) + re-probe; selecting a peer drives the other tabs; local inbound detail (adapter state + its source, metrics, console counters); empty state explains `a2a_agents` |
| Conversations | persisted conversation list (each row leads with its title — the custom name when one is stored, else the automatic title from the earliest message, else a placeholder — then peer, message count, last time and the short context id, with an origin badge panel/agent/inbound plus a `custom` badge on named rows; the selected row paints the native active band, a row with an unfinished exchange wears the running arc — see below) beside the thread and composer; a title bar above the thread (only while a conversation is selected) repeats the title, shows the full context id with a copy button and offers Rename — a dialog whose Save sends `PUT /conversations/{id}/name` and whose "Restore auto title" sends `DELETE …/name`, keeping the dialog open with the backend's reason on failure and disabled only when the backend reports the names store unavailable; the role-labeled thread renders whenever a conversation is selected — also while an exchange runs and after it ends; Enter sends (IME-safe via `isSubmitEnter`), Shift+Enter breaks; a running exchange shows live progress with cancel — visible only while the exchange's own conversation is selected (see below); `input-required` prompts to continue; starting a new conversation clears the selection and suppresses auto-adoption for the rest of the mount; continuing an inbound-originated conversation shows a warning first |
| Tasks | the selected peer's own task list (`ListTasks`) when its card advertises a JSONRPC interface; the local inbound area is a fixed explanation of why it is unavailable (the public plugin surface has no access path to the running adapter's store) — no local task table and no cancel button |
| Agent card | the selected peer's card summary (name, description, address, protocol version and interfaces, capabilities, auth requirement, skills), the v1.0 findings list, copyable raw JSON, and a discover-by-URL dialog (fetch + findings, nothing saved) |
| Debug | the raw-request form (configured peer or manual URL target, method dropdown limited to the backend whitelist, params JSON) and the request log it feeds: one record per request sent from that form (time, target, method, HTTP status, latency) with expandable, copyable request/response JSON, and a clear button; conversation calls are not logged here |
| Audit | audit-log tail (time, direction, peer, task id, summary) with direction/peer filters and refresh |

**Conversations tab: thread + exchange view.** With a conversation selected, the
persisted thread (role-labeled messages) is **always** rendered — while an exchange is
running, and after it ends. The exchange panel (progress, notices, payload, working
hint, cancel) belongs to the exchange's own conversation: it renders only while the
selected conversation is the exchange's `context_id` — or the initiating conversation
while the exchange view has not loaded yet. On any other row nothing of the exchange
shows; the list's running arc keeps marking its row, and clicking back to the
exchange's conversation brings the panel back (the exchange is still held and
polling). Within the exchange's own conversation the view is split in two halves:

- *The rest* — failure detail, the canceled / input-required notices, and the progress
  collapsible — stays visible while the exchange remains selected.
- *The payload* — the reply box and artifact boxes — hides only once the exchange is
  terminal **and** the thread already contains an `agent` message whose text equals
  `view.reply` (the backend serves that artifact only once, so the panel would otherwise
  draw the same answer twice). While the exchange runs, when it failed, or when the reply
  could not be persisted, the payload stays. The comparison is always against the
  selected conversation's thread, which is the exchange's conversation whenever the
  panel is visible.

**Selection belongs to the user.** No effect moves `activeId` except the user's own
clicks and one deliberate exception — the single follow. The tab remembers the
*initiating conversation* of the held exchange: it is recorded when a send succeeds
(`context_id` of the `POST /call` response) and when an exchange is adopted (auto or by
clicking the row — that row's context), and it is cleared together with the exchange
(a 404 cleanup or "New conversation"). When the held exchange **first** reaches a
terminal state and the peer answered into a different conversation (`view.context_id`
differs from the initiating one — the backend rewrites the record's `context_id` when
the reply lands under the peer's returned `contextId`), and the user is still waiting
on the initiating conversation, the selection moves to the final conversation once, and
the recorded initiating conversation is retagged to the final one so the same exchange
can never follow a second time. If the user has already moved to another conversation,
the selection stays there; the panel still shows on the final conversation's row.

Query invalidation follows the two persistence moments: after a send starts successfully
the thread query is refetched (the worker persists the question right after the `POST
/call` response), and when the exchange reaches a terminal state the conversation list
and the exchange's thread are refetched (the agent reply lands there). Both terminal
refetches and the follow are keyed to a handled `exchangeId:state` signature: they fire
once per (exchange, terminal state) and never rerun when the selection changes, so
clicking conversation rows while a finished exchange is held triggers no further list
or thread invalidation.

**Adopting in-flight exchanges on remount.** The page component unmounts on navigation
(only title-bar slots stay mounted), so `exchangeId`/`activeId` are component memory and
an in-flight call would otherwise be forgotten: the exchange keeps running in the
gateway, but a remounted tab would neither draw the arc nor poll it. The backend closes
the gap: every `GET /conversations` row carries `active_exchange_id` (the newest
non-terminal console exchange on that context). On mount, and on every subsequent list
refresh, the conversations tab adopts the newest row that carries a live id when nothing
is held locally — the exchange view, the working hint, the cancel button and the
progress polling all resume. Clicking a row that carries a live id adopts it too, as
long as no exchange is running locally. Two guards keep this honest: pressing "New
conversation" suppresses auto-adoption for the rest of the mount (a row click still
adopts), and a `404` from `GET /exchanges/{id}` (record gone, e.g. after a gateway
restart) is not a user-facing error — the dead id is dropped silently, remembered for
the mount, and never re-adopted from a stale list. The field carries the exchange id
only; no message content rides with it.

**Session-list row styling (app-global classes).** The selected row paints the theme band
`bg-(--ui-row-active-background)` — the same token the native session list uses — instead
of an outline. A row wears the running arc when either (a) the backend marked it with a
non-empty `active_exchange_id` (truth that survives a page remount and a backend restart
window), or (b) the locally held exchange is unfinished and belongs to that row —
condition (b) keeps the arc working against a backend that does not send the field yet.
The row (a `relative` rounded container) renders
`<span aria-hidden="true" className="arc-border arc-row" />`, reusing
the application's own global stylesheet classes verbatim (`.arc-border`,
`.arc-border.arc-row`, `@keyframes arc-border`). Those classes are app internals, **not**
SDK exports: if a future app release renames or removes them, the arc simply stops
rendering and nothing else in the plugin is affected — the plugin deliberately writes no
keyframes or colors of its own (reduced-motion handling and theme colors are inherited
from the same rules). The list keeps inner padding (≥3px) so an outset ring is never
clipped by the scroll area. The Conversations tab's `TabsTrigger` reuses the same two
classes for its own arc (see "Conversations tab arc" above) with the same dependency on
the application's globals.

**List scroll width (inline-size containment).** The conversation list renders its rows
inside the SDK's `ScrollArea`, whose Radix viewport wraps the content in a
`display: table` element with `min-width: 100%` — its width is the larger of the
viewport width and the content's min-content width. Row titles are `truncate` (single
line), and `min-w-0` on a flex item does not change its contribution to an ancestor's
min-content width, so the longest title would stretch the wrapper past the viewport and
clip every row's right end (origin badge, message count, short id). The scroll content
therefore carries `style={{ contain: 'inline-size' }}`, which takes its own min-content
width out of the wrapper's calculation; rows then lay out at the column width and
truncate their titles as intended.

**Compiled utility classes only.** The desktop plugin shares the application's compiled
stylesheet, which contains Tailwind utilities for exactly the classes the app's own
source uses. A class the plugin invents (or an arbitrary value like `min-w-[10rem]`)
has no rule in that stylesheet and is silently inert. The stylesheet is not part of this
repository, so this is a release-time check rather than a test here: before a release,
every class in `desktop/plugin.js` is scanned against the packaged app's compiled CSS and
must have a rule (0.2.1 replaced the three that had none). Dimensions the app does not
express as a utility go inline as `style` values instead.

**Data flow.** All data goes through `ctx.rest('<relative path>')` against the plugin's
own namespace — the page never addresses a peer directly, never spells the
`/api/plugins/` mount, and contains no absolute URLs. Peer-supplied text (cards, replies,
audit rows, progress) is rendered verbatim as text nodes — no HTML splicing, no
automatic link opening. React Query (`useQuery`/`useMutation`) owns fetching:

- Overview/status strip: one probe query and the status query refresh every 30 s while
  the page is open; probe calls pass a 20 s `timeoutMs` (backend budget is 15 s).
- Everything else fetches on tab entry and refreshes on user action (mutations
  invalidate/refetch) or on events.
- A running exchange is primarily driven by the push event; REST polling is the fallback
  and runs **only** while the exchange is unfinished (`refetchInterval` 1 s, stops at a
  terminal state). Re-adopting an in-flight exchange after a remount rides the existing
  `GET /conversations` refreshes (`active_exchange_id`) — no extra polling is added.
  Actions (send, cancel, raw request, clear, discover) use
  `useMutation`; failures surface through the app's notification mechanism
  (`host.notifyError`) with token-free text (the backend masks before responding).
  Rename and restore are the one exception: their failure keeps the dialog open and
  shows the backend's reason (`detail` / `reason`) inline, because the user is mid-edit
  there. A conversation selected before the list holds its row renders the title bar
  from the selected id alone (placeholder title until the list answers).
- Peer data from the shared card query (Card tab + Tasks tab peer toggle) dedupes
  through the same query key.

**Plugin-level running state.** A module-level nanostores pair —
`runningExchangeIds` (an `atom` holding the id array) and `hasRunningExchange` (a
`computed` boolean) — lives outside React, so the indicators work while the page is
never mounted. Data sources and reconciliation moments:

1. `plugin.hermes-a2a-ui.task.update` (payload `{exchange_id, state}`): a terminal
   state removes the id, any other state adds it; the set publishes immediately.
2. `GET /conversations` reconciliation, with the list's `active_exchange_id` as the
   authority, at four moments: (a) right after registration, retried every 2 s until the
   first success (the gateway may not be up yet; failures keep the current set and never
   clear it); (b) on `gateway.ready` (a real backend gateway event that reaches plugins
   through the SDK's event tap — `ctx.onEvent('gateway.ready', …)`); (c) ~1.5 s after
   each `task.update` burst (debounced, so consecutive events coalesce into one fetch);
   (d) every 10 s while the set is non-empty — a safety net for a missed terminal event
   (e.g. a gateway restart mid-exchange) — stopping once the set drains.
3. Publishing is membership-based: `hasRunningExchange` only flips when the set goes
   empty↔non-empty, so id-level churn never re-registers the chrome. A failed
   reconciliation request keeps the previous set untouched.

All engine timers come from `ctx.setTimeout`/`ctx.setInterval` (scoped to the plugin)
and the event subscriptions and the store subscription are disposed with the plugin;
when nothing is running and the first sync has succeeded, no timers are armed and no
scheduled requests exist.

**Why the sidebar row is only a static marker.** The application renders contributed
sidebar rows itself from a `SidebarNavContribution` payload of `{path, label, codicon}`
(no animation slot, badge, or runtime field), so the running state can only be expressed
by re-registering the row with a different label and codicon (`navRunning` + `sync`),
never by animating it.

**Conversations tab arc.** While `hasRunningExchange` is true, the Conversations
`TabsTrigger` gains `relative` and renders the same app-global arc element as the
session rows — `<span aria-hidden="true" className="arc-border arc-row" />` ahead of the
label — reusing the application's global stylesheet classes verbatim; the tab arc
depends on the store only (not on the tab being selected, nor on the page having been
mounted) and disappears when the set drains. The `TabsList`'s own padding keeps the
outset ring unclipped.

**Events.** `register` subscribes with `ctx.onEvent` (retired with the plugin):

- `plugin.hermes-a2a-ui.task.update` → two handlers: the running-state engine (tracks
  the exchange id against the terminal-state list, publishes the store, schedules the
  debounced reconciliation) and the query refresher — invalidate the exchange views, the
  conversation list, and the conversation thread queries (the wire name of the backend's
  `broadcast_plugin_event('hermes-a2a-ui', 'task.update', …)`). The thread invalidation
  closes the gap between the mutation-driven refetches and the worker's own persistence
  moments: the question lands on disk shortly after `/call` returns, the agent reply at
  the terminal state.
- `gateway.ready` → the engine's reconciliation trigger (see above).
- `plugin.hermes-a2a-ui.traffic.new` → invalidate the traffic list.

**Layout.** The master/detail areas collapse to a single column on narrow windows
(`host.state.viewport.narrow`); the peer grid is `auto-fill` responsive. Long text and
JSON bodies collapse into `details` elements with copy buttons; timestamps render
through the app's `fmtDateTime`.

## Testing

`scripts/test.ps1` runs the suite against a real Hermes checkout (the official
contribution workflow): `PYTHONPATH=<hermes-agent checkout>;<repo>/.test-deps`, the
Hermes venv interpreter (has fastapi/pydantic/httpx), pytest installed into the
repo-local `.test-deps/` (gitignored). Both paths come from environment variables
(`HERMES_AGENT_REPO`, `HERMES_VENV_PYTHON`) so no machine-specific path is committed.

The suite uses `fastapi.testclient` against the router included into a real `FastAPI`
app — the same shape as the dashboard mount. Isolation:

- `HERMES_HOME` (the env var `hermes_constants.get_hermes_home()` actually reads) is set
  to the per-test `tmp_path` by an autouse fixture before any Hermes module is imported;
  the fixture also strips every `A2A_*` environment variable so an operator's real A2A
  settings cannot leak into a test, and a teardown assertion double-checks the resolved
  home stayed inside the temporary directory.
- Peers and tokens are injected by monkeypatching the readers
  (`peerwire.load_config` — this plugin's own public-surface reader — plus
  `tools._load_config` and `security._startup_env` for the parity tests) — no real
  `config.yaml` involved.
- The only network is an in-process fake A2A peer (`tests/fake_peer.py`, stdlib
  `http.server` on 127.0.0.1) with configurable auth, 401/429, delays (per-request and
  per-frame), bad JSON, malformed cards, SSE streaming, and cancel behavior.
- `tui_gateway.server` is replaced by a recording stub so the broadcast transport is
  captured without pulling Hermes' module-level launch machinery. Production behavior
  is unchanged.
- `tests/test_public_surface.py` scans every Python source under `dashboard/`: the
  validator-flagged private names (`gateway.run`, `_gateway_runner_ref`,
  `hermes_cli.profiles`, `agent.proxy_bypass`, `_security_context`,
  `_authorization_adapter`) must not appear, `a2a_attr(` must never request a
  leading-underscore name, and attribute reads on foreign (built-in module) objects
  must be public — the check the validator cannot do. It also asserts `peerwire`
  covers every re-implemented helper.
- `tests/test_peerwire_parity.py` diffs every `peerwire` copy against the built-in
  platform's original functions (imported directly — the test tree is exempt from the
  public-names rule); skipped with the reason when the built-in plugin is not
  importable.
- `tests/test_local_tasks.py` covers `/status` connection truth from the runtime
  status record (no record / connected / stale / multiplexed-profile projection), the
  bind host and card name sources, and the removed local task endpoints' structured
  degradation.
- The desktop half is covered by `tests/test_desktop_plugin.py`:
  static constraints on the source (the three allowed import specifiers, no dashboard
  globals, no `/api/plugins/` or `http(s)://` literals, no hardcoded colors, no HTML
  splicing, no JSX syntax), a Node `vm` registration + render smoke
  (`tests/desktop_plugin_smoke.mjs` runs the uncompiled plugin against a stub SDK and
  asserts the registrations, the locale-switch re-registration, the en/zh vocabulary
  parity, the REST surface, and the rendered page states: loading, backend-down, empty,
  populated, the exchange lifecycle, remount adoption of in-flight exchanges, and the
  degraded local-tasks area — with untrusted text staying text), and a
  version-consistency check (plugin.yaml version + requires_hermes, manifest.json,
  package `PLUGIN_VERSION`, desktop `VERSION`). The smoke's stub SDK
  carries minimal `atom`/`computed` implementations and the stub `ctx` provides
  `onDispose` plus manually-triggerable fake `setTimeout`/`setInterval`; the
  running-state scenarios (R17–R22) drive them by hand: the nav row's running flip and
  single-live-chrome invariant (R17), the Conversations tab arc independent of tab
  selection (R18), list reconciliation seeding and clearing the set (R19), the 10 s
  safety poll draining the set and stopping (R20), the locale switch while running
  (R21), and the quiet first-sync retry against a not-yet-ready gateway (R22). The
  title scenarios (R25–R34) cover list-row titles, short ids and the custom badge, the
  title bar's presence rule, the rename dialog's PUT/DELETE wire shape and refetch, the
  degraded-names state, inline failures (400/503), a conversation selected before
  the list holds its row, and a row from a gateway whose imported backend does not send
  the title field yet (it keeps the context id as its label); R35 asserts the list's
  scroll content carries inline-size containment (see "List scroll width" above).
  `scripts/test.ps1` runs
  pytest (which includes these) and then re-runs the Node harness directly; Node must be
  on PATH.

## Known limitations

- The console is read-mostly by design; it writes only through the built-in functions
  (`persist_message`, `audit`) — the shared metrics counters are read-only
  (`snapshot()`), never written.
- `/events` WebSocket auth in production is the dashboard's plugin-route gate on
  `/api/plugins/<name>/`; the desktop half consumes `broadcast_plugin_event` events
  first and this socket second (REST polling remains the fallback either way).
- The live inbound task store is not reachable through the public plugin surface; the
  removed endpoints' degradation is permanent by design, not a transient failure.
- The desktop render smoke runs the page against a stub SDK in Node's `vm` — it proves
  the registration contract, the vocabulary, and the render logic, not the real
  Electron paint; on-device verification in both themes is left to the operator.

## Catalog admission notes

`hermes plugins validate` passes (`ok: true`) with an **empty `warnings` array** —
catalog rule 9 (public surfaces only) is satisfied by construction:

- The private core imports the validator used to flag (`gateway.run._gateway_runner_ref`,
  `hermes_cli.profiles.get_active_profile_name`, `agent.proxy_bypass.is_loopback_host`)
  are gone: connection truth now comes from the public `gateway.status` runtime record,
  the profile helpers from the same public module, and loopback classification is a
  standard-library re-implementation in `safety.py` (deliberately strict — more
  addresses get the SSRF check, never fewer).
- The built-in platform's private peer-wire helpers are re-implemented in
  `peerwire.py` with behavior parity tests against the originals; all other reuse is
  limited to public (non-underscore) names.
- `tests/test_public_surface.py` keeps the constraint green between releases: it scans
  the shipped `dashboard/` tree for the forbidden names and for private attribute
  access on foreign module objects.
- `requires_hermes: ">=0.23.2"` is the lowest floor that is true for every release it
  admits, and it rests on signatures and fields, not on names alone. The plugin
  passes the `input_id` keyword of `protocol.persist_message` (the panel marker,
  above) and reads `A2ASecurityContext.unusable_peer_tokens` for the status view.
  The keyword is absent on v0.21.6, v0.21.7, v0.22.0 and v0.22.2 (sending from the
  panel raises `TypeError` there); the field exists only from v0.23.2 (the status
  read raises `AttributeError` on v0.22.3 to v0.23.1). From v0.23.2 to v0.23.5,
  every stable release ships each name the plugin uses with the same parameter list
  (read at each release tag; the Desktop SDK exports at v0.23.2 and v0.23.5).

