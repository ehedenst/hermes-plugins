# a2a-switchboard — project plan

## Goal

Make a Hermes agent a reliable member of an a2a-switchboard fleet:

- **Reachable:** it registers with every configured board and keeps a reverse
  channel to each one, so it works behind NAT with no inbound port.
- **Able to reach others:** every accepted directory peer appears as a
  `gw/<board-host>-<board-port>/<name>` peer in Hermes' built-in a2a tools.
- **Observable:** `/switchboard` shows what is happening without anyone
  reading logs.

## Done

- Registration ladder (POST mint → PATCH heartbeat), with caller tokens
  persisted in a 0600 file.
- A reverse SSE channel per board, with backoff and self-healing.
- `gw/*` peers patched into `a2a_list` / `a2a_call` / `a2a_orchestrate`.
  Redirects are refused, off-origin peers ignored, and explicit `a2a_agents`
  entries win.
- `/switchboard`, `/switchboard refresh`, `/switchboard register`.
- Card skills as A2A skill objects (id, name, description, category tag).
- Registration halts on 403/409; `/switchboard register` clears the halt.
- `tools.override` declared in `plugin.yaml`; the plugin passes Hermes'
  install scan as SAFE.

## Phase 1 — correctness and security (done)

Fix TODO.md B1–B6, each with a unit test:

| # | Area | Summary |
|---|------|---------|
| B1 | registration | always send `url`; log the board's plain-text errors |
| B2 | card | advertise skills, not categories |
| B3 | card | refresh the card on each heartbeat; name it `peer_name` |
| B4 | token store | key by alias + board origin + peer name |
| B5 | token store | 0600 from creation, unique temp file, locked |
| B6 | channel | reject envelope paths that could change the host |

New tests cover the registration ladder, the token store and envelope path
validation, alongside the existing `gw_peers` tests.

## Phase 2 — health and status features (done)

Also fixed: a fresh gateway skipped registration with `gateway_only: true`
(TODO.md B14).

| Feature | Details |
|---------|---------|
| Health in the directory | Read `healthy` from `/.well-known/agent.json`; show it in `/switchboard`; optional `hide_unhealthy: true` to drop unhealthy peers from `gw/*` |
| Channel status | Per board in `/switchboard`: connected since, last ping, requests served/failed, last error |
| `/switchboard peers` | Each `gw/*` peer with health and capabilities |

## Phase 3 — robustness (done; TODO.md B7–B13, B15)

Body cap returns 502, bounded delivery pool, `chan_secret` from `hello`,
smarter backoff reset, a stoppable heartbeat, fewer retries against
unreachable boards, clean-ups, and no duplicate channels after an in-process
plugin reload.

## Phase 4 — small features (done)

| Feature | Details |
|---------|---------|
| Per-board peer filters | `gateways[].peers_allow` (globs) and `gateways[].expose_peers: false` |
| `/switchboard deregister [board]` | `DELETE /register`, channel closed, heartbeats stop until `/switchboard register` or a restart |
| Board check and hints | Startup GET of the board's card (no token) names a wrong URL or a non-switchboard; failed or pending registrations leave a `hint:` in `/switchboard`; a PATCH 413/422/429/5xx no longer falls back to re-minting via POST |

## Phase 5 — reload settings (done)

`/switchboard reload` re-reads settings and tokens and diffs each board's
spec (URL, tokens, peer name, public URL, local port, channel mode):
unchanged boards are left alone, changed ones rebuilt, added ones joined,
removed ones dropped. Global settings and gw/\* filters apply at once.

## Phase 6 — opt-in metrics (done)

`metrics: true` + `/switchboard metrics`: outgoing calls per gw/\* peer and
incoming requests per board, with outcomes and p50/p95/max latency, kept in
memory and written to the log on plugin stop and process exit. Incoming has
no per-caller split: the board (v0.8.1) strips `X-Gateway-Caller` and its
channel envelope carries no caller.

## Backlog — feature ideas

| Idea | Value | Effort |
|------|-------|--------|
| Metrics: periodic summary log line | Trends without running the command | S |
| Metrics: export (Prometheus text file or the Langfuse plugin) | Dashboards and alerts | M |
| Incoming per-caller metrics | Needs the board to send the caller (`src`) in the channel envelope; v0.8.1 doesn't | — |

## Non-goals

- No changes to Hermes core: integration goes only through the plugin API and
  the declared `tools.override`.
- No third-party dependencies (stdlib plus `hermes_cli` helpers).
- No secrets in `config.yaml` or the repo.
