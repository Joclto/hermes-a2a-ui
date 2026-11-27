# a2a-console

A Hermes plugin that adds a human-facing console for the built-in
[A2A platform](https://a2a-protocol.org) (`a2a-platform`): inspect configured peers and
their Agent Cards, call peers from a dashboard panel with the same redaction, audit and
persistence semantics as the agent's own `a2a_call`, watch your inbound task store, and
browse persisted conversations and the audit log.

Phase 1 of this repository ships the **backend API** (mounted at
`/api/plugins/a2a-console/` inside the gateway), its test suite, and the architecture
documentation. The desktop frontend (panel UI, language packs) arrives in Phase 2.

## Features

- **Peers** — list configured peers (`a2a_agents`), probe their Agent Cards (bounded
  serial sweep), read any card with a lightweight A2A v1.0 conformance check.
- **Discovery** — fetch the Agent Card of any policy-allowed URL, with **no credentials
  attached** and no configuration writes.
- **Calls** — start a conversation with a configured peer (or an ad-hoc URL) from the
  panel. Streaming peers get SSE progress events; blocking peers get `message/send`.
  Replies are redacted, audited, and persisted exactly like agent-initiated calls, and
  panel-initiated records are marked so the agent's `a2a_history` still sees them.
- **Raw RPC console** — send whitelisted A2A JSON-RPC methods to a configured peer
  (credentials injected) or any allowed URL (no credentials), with a masked traffic log.
- **Inbound visibility** — your Agent Card, platform status (booleans only), the live
  task store of the running A2A adapter, task cancellation, persisted conversations,
  and the audit log tail.
- **Events** — `task.update` / `traffic.new` frames via
  `broadcast_plugin_event` plus an optional `/events` WebSocket; REST polling is always
  a working fallback.

## Install & enable

Two steps, like any Hermes plugin:

1. Install the plugin package (clone or copy this repository into your plugins root, or
   install it from the catalog once listed):
   ```
   <your plugins root>/a2a-console/
   ```
2. Enable it and restart the dashboard/gateway:
   ```
   hermes plugins enable a2a-console
   ```
   The Python backend is imported only when the plugin is in `plugins.enabled`
   (and not in `plugins.disabled`).

The plugin requires the built-in A2A platform plugin (bundled with Hermes) for peer
features; without it, affected endpoints degrade to `{"available": false}` instead of
erroring. There are **no Python dependencies to install** — the backend uses FastAPI
(provided by Hermes) and the standard library.

## Security notes

- **Token boundary.** Peer tokens live inside the backend only. Status and peer
  endpoints expose booleans/counts (`token_configured`, `auth_configured`, …), never
  values. Known credential values are scrubbed (`[redacted]`) from RPC/traffic records,
  served audit rows and conversations, exchange replies, and from text typed into the
  panel before it is sent, audited, or persisted. The test suite greps every endpoint's
  serialized response for test-token literals and asserts zero hits.
- **Ad-hoc URL policy.** URLs you type (`/discover`, `/rpc`, `/call` with a URL) must be
  http(s); loopback targets are always allowed; anything else must pass Hermes' shared
  SSRF guard (`tools.url_safety.is_safe_url`, honoring `security.allow_private_urls`).
  Configured peers (by name) are not additionally restricted — same as the built-in
  tools.
- **Dashboard auth.** Plugin API routes sit behind the dashboard's normal auth gate;
  do not expose the dashboard on a public interface.
- **Bounded memory.** Traffic ring (200 entries) and terminal-exchange registry (200)
  are capped; probe sweeps are serial with a 15 s total budget.
- **Untrusted content.** Peer cards, replies, and error strings are placed verbatim into
  JSON fields, never rendered.

See `docs/architecture.md` for the full interface table, the reuse map onto the built-in
plugin, and the design decisions (including how panel-initiated records are marked
without changing any built-in signature).

## API

Full interface table: [docs/architecture.md](docs/architecture.md). Summary:

| Method & path | Purpose |
|---|---|
| `GET /status` | Inbound platform state (booleans/counts, metrics, task-store stats) |
| `GET /peers?probe=0\|1` | Configured peers; optional bounded card probe |
| `GET /peers/{name}/card` | Peer card + summary + v1.0 findings |
| `POST /discover` | `{url}` → card + summary + findings (no credentials, no config writes) |
| `GET /card` | Our inbound Agent Card over loopback |
| `POST /call` | `{peer, message, context_id?}` → `{exchange_id, context_id, task_id}` |
| `GET /exchanges/{id}` | Exchange progress/state |
| `POST /exchanges/{id}/cancel` | Cancel (peer `CancelTask` when known; local cancel always wins) |
| `POST /rpc` | `{peer\|url, method, params}` raw JSON-RPC console (whitelisted methods) |
| `GET /traffic?limit=` / `DELETE /traffic` | Masked traffic ring / clear it |
| `GET /conversations`, `GET /conversations/{context_id}?limit=` | Persisted conversations |
| `GET /tasks?peer=`, `GET /tasks/{task_id}`, `POST /tasks/{task_id}/cancel` | Live inbound task store; peer `ListTasks` |
| `GET /audit?limit=&direction=&peer=` | Audit log tail with filters |
| `WS /events` | Optional push channel (`task.update`, `traffic.new`) |

## Development

Run the tests against a real Hermes checkout (the official contribution workflow — the
suite imports the actual core code). Two environment variables name your machine's
paths; nothing machine-specific is committed:

```powershell
$env:HERMES_AGENT_REPO  = "<path to your hermes-agent checkout>"
$env:HERMES_VENV_PYTHON = "<path to the Hermes venv python.exe>"
powershell -ExecutionPolicy Bypass -File scripts\test.ps1
```

The script installs pytest into `.test-deps/` (repo-local, gitignored) and runs:

```
PYTHONPATH=<HERMES_AGENT_REPO>;<repo>/.test-deps  <venv python> -m pytest -q
```

Equivalent manual command:

```powershell
$env:PYTHONPATH = "$env:HERMES_AGENT_REPO$( [System.IO.Path]::PathSeparator )$PWD\.test-deps"
$env:PYTHONDONTWRITEBYTECODE = "1"
& $env:HERMES_VENV_PYTHON -m pytest -q
```

- `HERMES_HOME` is pointed at a per-test temporary directory before any Hermes module is
  imported; tests never read or write a real `~/.hermes` (config, conversations, audit).
- The only network traffic is the in-test fake A2A peer on 127.0.0.1.
- Validate the manifest with: `hermes plugins validate <path to this repository> --json`

## Disclosure

What you should know before installing (catalog rule 13):

- **Network calls.** The backend dials A2A peers over HTTP(S): the peers configured in
  your `a2a_agents` (with their configured credentials), URLs you explicitly enter in
  the console (`/discover`, `/rpc`, `/call` URL form — never with credentials), and your
  own loopback listener for `GET /card`. It never calls any other third-party service
  and never sends telemetry.
- **Reads outside its own folder.** It reads, through the built-in platform plugin's own
  readers, your Hermes `a2a_agents` configuration, the inbound A2A token configuration
  (booleans/counts only leave the backend), the `a2a_conversations/` logs and the
  `a2a_audit.jsonl` audit file under your Hermes home. It writes only what the built-in
  functions write (conversation entries, audit rows, metrics) plus the panel markers
  documented in `docs/architecture.md`.
- **Credentials.** Peer tokens and inbound A2A tokens are held in memory only to make
  calls and to be masked out of every response, log, event, and record. They are never
  written to plugin files, never returned by any endpoint, and never logged. The test
  suite greps every serialized response for token literals and asserts zero hits.
- **Background work.** Each panel-initiated call runs on a short-lived worker thread
  until the peer answers or the configured timeout fires; there are no long-running
  background processes, no shell commands, and no auto-approval of anything.
- **Dependency.** Peer-facing features reuse the bundled A2A platform plugin; without
  it the console degrades to explicit `{"available": false}` responses rather than
  guessing.

## License

[MIT](LICENSE) © 2026 Joclto
