# a2a-switchboard

Connects a Hermes agent to one or more
[a2a-switchboard](https://github.com/bacnh85/a2a-switchboard) boards, so the
fleet can reach it — even behind NAT with no inbound port — and it can reach
the fleet.

```
board A (remote)    ──< SSE reverse channel >──┐
board B (local dev) ──< SSE reverse channel >──┴── this Hermes (zero inbound ports)
```

## What it does

- **Registers** this agent with every configured board (`POST /register`,
  then a `PATCH` heartbeat). The board mints a per-peer caller token, which
  the plugin keeps in a 0600 file. The heartbeat re-announces your skills:
  one A2A skill (name, description, category tag) per installed `SKILL.md`.
- **Holds a reverse channel** (outbound SSE) to each board. Requests the board
  delivers down the channel are forwarded to your local A2A server and the
  reply is posted back. A live channel is the board's health signal.
- **Adds the fleet to your a2a tools**: every accepted directory peer appears
  as `gw/<board-host>-<board-port>/<name>` in `a2a_list`, `a2a_call` and
  `a2a_orchestrate`, e.g. `gw/192.168.7.50-9920/vscode-9910`. Calls go
  through the board under your own name.
- **Is operable from chat**: `/switchboard` shows status with hints, and
  subcommands re-register, leave a board, reload settings and show metrics.

Pure stdlib, no Hermes core patches, secrets only in `.env`.

## Requirements

- Hermes Agent with the plugin manager (2026-08 or newer), plugins running
  in-process (`plugins.isolation: in_process`, the default).
- An inbound A2A server on this agent (Hermes' a2a platform, port 9900 by
  default) — the plugin delivers board requests to it.
- Outbound network access to each board.
- A token per board from its operator: a **bootstrap** token (accepted at
  once) or a **gateway** token (pending until an admin accepts you).

## Install and update

```bash
hermes plugins install ehedenst/hermes-plugins/a2a-switchboard
hermes gateway restart        # first install: load the plugin in the gateway

hermes plugins update a2a-switchboard   # later: applies in the running gateway
```

## Configure

Two places, strictly split: wiring in `$HERMES_HOME/config.yaml`, secrets in
`$HERMES_HOME/.env`. Changes to either apply with `/switchboard reload`.

### Settings (`config.yaml`)

```yaml
plugins:
  enabled:
    - a2a-switchboard
  entries:
    a2a-switchboard:
      settings:
        peer_name: macbook                 # your name on every board
        gateways:
          - name: fleet                    # alias, matches name= in A2A_SWITCHBOARD_TOKENS
            url: http://board.lan:9920
            peers_allow: [vscode-*, gateway]   # optional
          - name: dev
            url: http://localhost:9920
            public_url: http://localhost:9900  # optional
            expose_peers: false                # optional
        metrics: true                      # optional
```

| Setting | Default | Meaning |
|---------|---------|---------|
| `gateways[]` | — | Boards to join: `name` (alias), `url` |
| `gateways[].public_url` | global `public_url` | Address this board can reach you at directly (see below) |
| `gateways[].peers_allow` | all | Globs: only these directory peers become gw/* entries |
| `gateways[].expose_peers` | `true` | `false`: register and keep a channel, but list none of its peers |
| `peer_name` | short hostname | Your name on every board, `[a-zA-Z0-9._-]`, 1–64 chars |
| `public_url` | empty | Fallback for `gateways[].public_url` |
| `heartbeat_sec` | `60` | Heartbeat interval, minimum 60 |
| `local_port` | `A2A_PORT`, else `9900` | Port of your local A2A server, where delivered requests go (`A2A_PORT` wins when set) |
| `gateway_only` | `true` | Register and hold channels only in the gateway/web process (CLI one-shots stay fast) |
| `ensure_channel_on` | `true` | Keep the reverse channel even when the board could reach you directly; `false` = direct only |
| `hide_unhealthy` | `false` | Leave peers the board reports unhealthy out of gw/* |
| `metrics` | `false` | Count a2a traffic for `/switchboard metrics` |

**`public_url`:** leave it empty unless a board can really reach this host.
Empty means the reverse channel carries everything (the plugin registers its
loopback address, which the board requires but never uses). For a remote
board on your LAN, use this host's LAN address; for a board on the same host,
`http://localhost:9900`. A wrong value is worse than none.

### Secrets (`.env`)

```bash
# The board's secret that lets you register — one entry per alias
A2A_SWITCHBOARD_TOKENS=name=fleet:token=agw_XXXX;name=dev:token=agw_YYYY

# What boards present AS YOU to your A2A server: must be accepted by this
# agent's A2A_PEER_TOKENS (e.g. a2a-switchboard:w10YUE...) or A2A_BEARER_TOKEN
A2A_SWITCHBOARD_UPSTREAM_TOKEN=w10YUE...

# Optional: pre-seed caller tokens when migrating an already-registered peer.
# Normally unset — boards mint them and the plugin stores them.
# A2A_SWITCHBOARD_CALLER_TOKENS=name=fleet:token=agw_ZZZZ
```

`.env.example` has the same template with more detail.

## Verify

1. `/switchboard` in a gateway chat — each board `registered · channel on`,
   a `board: a2a-switchboard <version>` line and no `hint:`.
2. `/switchboard peers` — the board's peers as gw/* entries with health.
3. Optional round trip through a board (proves board → channel → your A2A
   server → back):

   ```bash
   CT=$(python3 -c "import json;d=json.load(open('${HERMES_HOME:-$HOME/.hermes}/a2a-switchboard/caller_tokens.json'));print(next(v for k,v in d.items() if k.startswith('fleet ')))")
   curl -s -m 120 -X POST http://board.lan:9920/peer/macbook/ \
     -H "Authorization: Bearer $CT" -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":"t1","method":"message/send","params":{"message":{"role":"user","parts":[{"kind":"text","text":"Reply with exactly one word: PONG"}]}}}'
   ```

## Slash commands

| Command | Does |
|---------|------|
| `/switchboard` | Status (below) |
| `/switchboard peers` | Every gw/* peer with health, route (channel/direct) and capabilities |
| `/switchboard refresh` | Refetch the peer directory now (it is cached for 60 s) |
| `/switchboard register [board]` | Register again now — one board or all — and reopen the channel; clears a halt or a deregister |
| `/switchboard deregister [board]` | Leave one board or all: entry removed, channel closed, heartbeats stopped until `register` or a restart |
| `/switchboard reload` | Apply changed settings and tokens without a restart (below) |
| `/switchboard metrics` | Traffic counts and latency, with `metrics: true` (below) |

`register`, `deregister` and `reload` act on the process that holds the
registrations — the gateway with `gateway_only: true`; elsewhere they say so
(`reload` then only re-applies the gw/* settings).

### Status

Per board: `registered`, `not registered`, `UNREACHABLE`, `HALTED (…)` or
`DEREGISTERED`, the channel state and whether a caller token is stored, then:

- `board:` — what the startup check found at the URL (version, wrong service,
  unreachable);
- `channel:` — connected since, last ping, requests ok/failed, last error;
- `hint:` — what to do about a failed or pending registration (token
  rejected, revoked, name taken, pending admin approval, …).

Below that, the cached gw/* peers (unhealthy ones marked) and directory
errors.

### Reload

Re-reads the settings and the `A2A_SWITCHBOARD_*` tokens (`.env` first) and
compares each board's URL, tokens, peer name, public URL, local port and
channel mode:

- unchanged boards keep their registration and channel;
- changed boards are re-registered with a new channel;
- added boards join;
- removed boards are dropped, but their entry stays on the board —
  `deregister` first to leave it.

`heartbeat_sec`, `hide_unhealthy`, `metrics` and the gw/* filters apply at
once. Changing `peer_name` re-registers everywhere under the new name; the
old entries stay until removed on the boards. `gateway_only` and plugin code
changes still need a restart or `hermes plugins update`.

### Metrics

With `metrics: true`, per gw/* peer this agent called (outgoing) and per board
for requests delivered to this agent (incoming): calls, ok, failures by kind
(HTTP status, timeout, unreachable, JSON-RPC error), p50/p95/max latency over
the last 200, last call. Counts and timings only, kept in memory; the summary
is written to the log when the plugin stops or the process exits. The board
does not tell the receiver who called, so incoming has no per-caller split.

## How gw/* peers work

On session start and before each `a2a_*` tool call, the plugin swaps three
functions in Hermes' a2a tools module:

- `_configured_peers()` — your `a2a_agents` merged over the directory entries
  (explicit entries win). Each gw/* entry uses the board's caller token, so
  the board attributes calls to you.
- `_rpc_url()` — calls to `<board>/peer/<name>/` stay on the board instead of
  following the peer card to its direct address.
- `_http_json()` — those calls never follow redirects (urllib would replay
  the token to the redirect target).

Directory entries pointing off the board are ignored, as are boards without a
stored caller token. A failed directory fetch keeps the last listing. The a2a
tools themselves only appear when Hermes' own gate is met (`a2a_agents`,
`A2A_PORT` or `platforms.a2a.enabled`).

## Operation notes

- **Caller-token store:** `$HERMES_HOME/a2a-switchboard/caller_tokens.json`
  (0600), keyed `<alias> <board origin> <peer_name>`. Delete an entry to force
  a fresh registration.
- **Token rotation on a board:** put the new token in
  `A2A_SWITCHBOARD_TOKENS`, remove the stale caller token (store entry or
  `A2A_SWITCHBOARD_CALLER_TOKENS`), then `/switchboard reload`.
- **Pending:** registering with a gateway token leaves you pending until an
  admin accepts you on the board; `/switchboard` shows a hint meanwhile.
- **Halt:** `403` (revoked) or `409` (name owned by another identity) stops
  heartbeats to that board until you fix the cause and run
  `/switchboard register`.
- **Unreachable board:** one attempt per heartbeat, logged once, recovery
  logged; the channel reconnects with backoff (1 s → 30 s).

## Troubleshooting

| Symptom | Cause → fix |
|---------|-------------|
| `/switchboard`: "registration not running in this process" | You are in a CLI session; with `gateway_only: true` only the gateway registers. Use a gateway (Desktop/messaging) chat |
| `hint: token rejected (401)` | The board rotated its tokens. Update `A2A_SWITCHBOARD_TOKENS`, then `/switchboard reload` |
| `HALTED (… 409 …)` | Another identity owns your name on that board. Ask the admin to delete the entry (or change `peer_name`), then `/switchboard register` |
| `HALTED (… 403 …)` | Revoked on that board. Ask the admin to restore you, then `/switchboard register` |
| `board:` says unreachable or "not an a2a-switchboard" | Wrong `gateways[].url` or network; fix it and `/switchboard reload` |
| Log: `no token (add name=<alias>:token=…)` | `gateways[].name` must match `name=<alias>` in `A2A_SWITCHBOARD_TOKENS` exactly |
| Board lists you `healthy: false` | No channel and the board can't reach `public_url`. Empty `public_url` (or fix it) so the channel carries delivery |
| Channel on, but delivered requests fail | Is the local A2A server up (`curl http://localhost:9900/health`)? Does it accept `A2A_SWITCHBOARD_UPSTREAM_TOKEN`? |
| A gw/* peer marked `UNHEALTHY` | The board can't reach that peer; check the peer's host. `hide_unhealthy: true` hides such peers |

## Files

| File | Role |
|------|------|
| `__init__.py` | `register(ctx)`: settings, runtime (registration, channels, heartbeat, reload), `/switchboard` |
| `switchboard_client.py` | `GatewayClient`: board check, POST/PATCH/DELETE ladder, hints, caller-token store |
| `channel_client.py` | `ChannelClient`: SSE reverse channel, delivery to the local A2A server, channel stats |
| `gw_peers.py` | `GwPeers`: directory fetch, patching of the a2a tools module |
| `metrics.py` | Opt-in in-memory metrics |
| `settings.yaml` / `.env.example` | Documented settings and secret templates |
| `tests/` | Unit tests against a fake board (stdlib only) |

Contributor notes (tests, install-scan rules, conventions) are in the
AGENTS notes file next to this README; direction in `PLAN.md`; known issues
in `TODO.md`. Tested against board v0.8.1.
