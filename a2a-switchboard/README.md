# a2a-switchboard

Fleet [a2a-switchboard](https://github.com/bacnh85/a2a-switchboard) integration
for Hermes Agent: **registration + reverse channel** against one or many
boards.

```
board A (remote) ──< SSE reverse channel >──┐
board B (local dev) ──< SSE reverse channel >──┤── this Hermes (zero inbound ports)
                                            ┘
```

Two jobs, one plugin:

1. **Registration** — `POST /register` with each board's gateway/bootstrap
   token. The board mints a per-peer `caller_token` (disclosed once); the
   plugin persists it to `~/.hermes/a2a-switchboard/caller_tokens.json`
   (mode 0600). Steady state is a `PATCH /register` heartbeat every
   `heartbeat_sec` that re-announces skills/public URL, with the full
   status-code ladder:
   `200` keep going · `401/404` caller token dead or entry gone → clear +
   POST re-mint · `405` pre-PATCH board → POST-only for the process ·
   `403` revoked / `409` foreign identity → **FAIL, no fallback**.
2. **Reverse channel** — an outbound SSE connection per board
   (`GET /channel?name=<peer>`, auto-reconnect 1s → 30s capped backoff).
   The board delivers inbound A2A requests down the channel; the plugin
   forwards each to your local inbound A2A server
   (`127.0.0.1:<A2A_PORT>`, default 9900) authenticated with your
   `upstream_token`, then posts the response back. A live channel **is**
   the health signal on the board — no probe port needed.

Result: any firewalled/NAT'd Hermes is reachable by the fleet through the
board, and its outbound calls are attributed (`src=<peer_name>`) instead of
logging as a bootstrap class.

> **This replaces the old core patches.** The previous approach patched
> `plugins/platforms/a2a/tools.py` / `adapter.py` inside the hermes-agent
> install — wiped by every `hermes update` and a maintenance trap. This
> plugin uses only the public `register(ctx)` plugin surface: no core files
> are touched, and updates can never sweep it away. If your hermes-agent
> still carries those patches, delete them (this plugin supersedes them;
> running both causes double registration).

---

## Requirements

- Hermes Agent (any recent build with the plugin manager, 2026-08+)
- An inbound A2A server on this agent (`hermes` a2a platform, port 9900 by
  default) — the plugin delivers board requests to it
- Network access from this agent **to** each board (outbound only — that is
  the whole point)
- Your token on each board: ask the board operator, or take a
  gateway/bootstrap token from the board's `data/state.json` / first-run log
  (gateway token → peer lands in *pending* until an admin accepts you;
  bootstrap token → auto-accepted)

---

## Install

```bash
# from any machine with Hermes (native CLI — recommended)
hermes plugins install ehedenst/hermes-plugins/a2a-switchboard

# then restart the gateway so the plugin loads and opens channels
hermes gateway restart
```

Manual equivalent (what the native installer does): copy this directory to
`~/.hermes/plugins/a2a-switchboard/` and restart the gateway.

---

## Configure — two files, strict split

### 1. `$HERMES_HOME/config.yaml` — non-secret wiring

Edit `plugins.entries.a2a-switchboard.settings` (the installed
`settings.yaml` documents every field):

```yaml
plugins:
  enabled:
    - a2a-switchboard          # add to the existing list if present
  entries:
    a2a-switchboard:
      settings:
        gateways:                          # LIST — register with as many boards as you like
          - name: fleet                    # alias (referenced by the .env token map)
            url: http://board.lan:9920
            public_url: http://hermes.lan:9900   # optional per-board override
            peers_allow: [vscode-*, gateway]   # optional: only these directory peers become gw/* (globs)
          - name: dev
            url: http://localhost:9920
            public_url: http://localhost:9900
            expose_peers: false                # optional: register here, but list none of its peers
        peer_name: macbook                 # your name on every board [a-zA-Z0-9._-]
        public_url: ""                     # global fallback (see below)
        heartbeat_sec: 60                  # PATCH heartbeat interval (min 60)
        gateway_only: true                 # channels only in gateway/web processes
        ensure_channel_on: true            # keep the reverse channel open (default)
        hide_unhealthy: false              # true = leave unhealthy peers out of gw/*
        metrics: false                     # true = count a2a calls for /switchboard metrics
```

**`ensure_channel_on` — keep the reverse channel pinned on.** `true` (the
default) holds the SSE channel to every board even when the board *could*
reach this agent directly via `public_url`, and the heartbeat revives a
channel thread that died (host sleep, long network loss). `false` reverts
to direct-only delivery for boards with a pinned URL.

**`public_url` — when to set it.** It is the URL a board would use to reach
this agent *directly* (delivery falls back to direct when the channel is
down). Rules of thumb:

- Firewalled/NAT'd agent → leave empty. The reverse channel carries
  everything (the plugin registers its loopback address, which the board
  requires but never needs to reach).
- Remote board that CAN reach this host on the LAN → set
  `gateways[].public_url` to this host's LAN address
  (`http://<lan-ip>:9900`).
- Board running on this same host → `http://localhost:9900`.
- A wrong value here is worse than empty: the board would pin an address it
  can never reach. When in doubt, leave it empty.

### 2. `$HERMES_HOME/.env` — ALL secrets (never in config.yaml)

```bash
# Board tokens — one entry per gateway alias, semicolon-separated.
# gateway token → pending queue (admin accepts); bootstrap → auto-accept.
A2A_SWITCHBOARD_TOKENS=name=fleet:token=agw_XXXX;name=dev:token=agw_YYYY

# Your upstream token — the bearer YOUR inbound A2A server accepts from
# boards (must match an entry in this agent's A2A_PEER_TOKENS, e.g.
# 'a2a-switchboard:w10YUE...' or the shared A2A_BEARER_TOKEN).
A2A_SWITCHBOARD_UPSTREAM_TOKEN=w10YUE...

# OPTIONAL — pre-seed caller tokens when migrating an already-registered
# peer. Normally you leave this unset: boards mint caller tokens on first
# registration and the plugin stores them automatically.
# A2A_SWITCHBOARD_CALLER_TOKENS=name=fleet:token=agw_ZZZZ
```

Token classes, in one breath:
`A2A_SWITCHBOARD_TOKENS` = the **board's** secret that lets you register ·
`A2A_SWITCHBOARD_CALLER_TOKENS` = **your per-board identity** the board
mints for you (never share) · `A2A_SWITCHBOARD_UPSTREAM_TOKEN` = the secret
**others present as you** when calling your A2A server.

If your A2A server uses per-peer tokens, add the upstream token under a
stable name so boards can call you:

```bash
# in $HERMES_HOME/.env of THIS agent
A2A_PEER_TOKENS=existing...,a2a-switchboard:w10YUE...
```

---

## Verify (do not skip)

Restart, then confirm each step:

```bash
hermes gateway restart
```

1. **Gateway log** (`~/.hermes/logs/gateway.log`) — expect:

   ```
   a2a-switchboard[fleet]: registered as 'macbook' (state=accepted, caller_token minted)
   a2a-switchboard[macbook]: reverse channel → http://board.lan:9920 (local :9900)
   a2a-switchboard[macbook]: channel connected (HTTP 200)
   a2a-switchboard[macbook]: hello, chan_secret=4b81…
   ```

2. **Sockets** — the gateway holds one SSE per board:

   ```bash
   lsof -a -p $(pgrep -f "hermes.*gateway run" | head -1) -iTCP -n -P | grep 9920
   # one ESTABLISHED line per board
   ```

3. **Directory** — each board lists you healthy:

   ```bash
   curl -s -H "Authorization: Bearer <your-token-for-the-board>" \
     http://board.lan:9920/.well-known/agent.json | python3 -m json.tool | grep -A4 macbook
   # "healthy": true  (a live channel IS the health signal)
   ```

4. **Round trip** — call yourself THROUGH a board; the reply proves
   board → channel → your A2A server → back:

   ```bash
   CT=$(python3 -c "import json;d=json.load(open('$HOME/.hermes/a2a-switchboard/caller_tokens.json'));print(next(v for k,v in d.items() if k.startswith('fleet ')))")
   curl -s -m 120 -X POST http://board.lan:9920/peer/macbook/ \
     -H "Authorization: Bearer $CT" -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":"t1","method":"message/send","params":{"message":{"role":"user","parts":[{"kind":"text","text":"Reply with exactly one word: PONG"}]}}}'
   # → TASK_STATE_COMPLETED ... "PONG"
   ```

5. **Board routing log** (operator-side, `data/routing.jsonl`) — your calls
   show `src: macbook`, not a bootstrap class.

6. **gw/\* peers** — in a chat, `a2a_list` shows every accepted directory
   peer as `gw/<board-host>-<board-port>/<name>` (yourself excluded), e.g.
   `gw/192.168.7.50-9920/vscode-9910`; `a2a_call` with that name and
   `a2a_orchestrate` (matched on the peer's skills) route through the board.

## gw/\* peers in the a2a toolset

On session start or the first `a2a_*` tool call, the plugin swaps three
functions in Hermes' a2a tools module (`gw_peers.py`):

- `_configured_peers()` — your `a2a_agents` merged over the gw/\* directory
  entries (explicit entries win). Each gw/\* entry authenticates with the
  board's stored caller token, so the routing log shows your name. Directory
  is refetched at most every 60 s; a failed fetch keeps the last listing.
- `_rpc_url()` — URLs under `<board>/peer/` stay pinned there, trailing slash
  included, instead of following the peer card to its direct LAN URL.
- `_http_json()` — requests under `<board>/peer/` never follow redirects
  (stock urllib would replay the bearer token to the redirect target).

Directory entries whose URL is off the board origin are ignored, as are
boards without a stored caller token. The board host and port in the name
keep same-named peers on different boards apart. Per board, `peers_allow`
(glob list) limits which directory peers appear and `expose_peers: false`
hides the board's directory entirely; registration and the reverse channel are
unaffected. The a2a tools still only appear when Hermes' own gate
is met (`a2a_agents`, `A2A_PORT`, or `platforms.a2a.enabled`). Needs
`plugins.isolation: in_process` (the default).

Self-check: `PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests`

---

## Operation notes

- **Files the plugin owns**: `~/.hermes/a2a-switchboard/caller_tokens.json`
  (0600, caller tokens keyed `<alias> <board origin> <peer_name>`, so
  re-pointing an alias at another board never reuses the old board's token;
  auto-managed; delete an entry to force a re-mint on the next POST).
- **Token rotation on a board** (board reset, new bootstrap token): put the
  new token in `A2A_SWITCHBOARD_TOKENS`, drop the stale alias from
  `A2A_SWITCHBOARD_CALLER_TOKENS` (or delete it from the store file), and
  run `/switchboard reload` (or restart). The plugin re-registers and re-mints
  automatically.
- **Peer lands in *pending***: a gateway-class token was used. An admin
  accepts you on the board's UI; everything else is automatic.
- **`gateway_only: true`** (default) keeps CLI one-shots fast — registration
  and channels run only in the long-lived gateway/web process.
- **Heartbeats** re-announce your skill list (one A2A skill per `SKILL.md`
  under `$HERMES_HOME/skills/`: id/name and description from its frontmatter,
  clipped to 300 chars, category folder as tag; rebuilt every beat) so the
  board directory stays current.
- **Halt**: a `403` (revoked) or `409` (name owned by another identity) on
  `/register` halts that board: heartbeats stop until you fix the cause and
  run `/switchboard register`.
- **Upgrading**: `hermes plugins update a2a-switchboard` (or re-run
  `install_plugins.py a2a-switchboard --refresh`), then
  `hermes gateway restart`.

## Slash commands

| Command | Does |
|---|---|
| `/switchboard` | Status: per board registered / not registered / UNREACHABLE / HALTED / DEREGISTERED, reverse channel on/off, caller token stored; `board:` what the startup check found at the URL; `hint:` what to do about a failed or pending registration; per channel: connected since, last ping, requests ok/failed, last error; cached gw/\* peers (unhealthy ones marked) and directory errors |
| `/switchboard refresh` | Refetch the peer directory now (ignores the 60 s cache) |
| `/switchboard register [board]` | Re-run registration now on one board (every board when none is named) and reopen its channel; clears a halt or a deregister |
| `/switchboard peers` | Every gw/\* peer with health, route (channel/direct) and capabilities; refetches when the cache is stale |
| `/switchboard reload` | Re-read the plugin settings and the `A2A_SWITCHBOARD_*` tokens (`$HERMES_HOME/.env` first) and apply them without a restart: unchanged boards keep their registration and channel; changed boards are re-registered with a fresh channel; added boards join; removed boards are dropped (their entry stays on the board — deregister first to leave); `heartbeat_sec`, `hide_unhealthy`, `peers_allow` / `expose_peers` take effect at once |
| `/switchboard metrics` | With `metrics: true`: per gw/\* peer this agent called (outgoing SendMessage) and per board for requests delivered to this agent (incoming): calls, ok, failures by kind (HTTP status, timeout, JSON-RPC error, …), p50/p95/max latency, last call. Counts and timings only, in memory; the summary is written to the log when the plugin stops or the process exits. The board does not tell the receiver who called, so incoming has no per-caller split |
| `/switchboard deregister [board]` | Leave one board (or all): `DELETE /register`, channel closed, heartbeats stop. `/switchboard register` or a gateway restart rejoins; remove the board from `gateways` to leave for good |

Registration state lives in the gateway process, so with `gateway_only: true`
run `register` / `deregister` / `reload` from a gateway chat; a CLI session says so instead
(`reload` there only re-applies the gw/\* peer settings). Changing `gateway_only`
or the plugin code still needs `hermes gateway restart` / `hermes plugins update`.

## Troubleshooting

| Symptom | Cause → fix |
|---|---|
| `POST /register → 401 invalid or missing gateway token` | Board rotated/re-set its tokens. Take the new gateway/bootstrap token from the board, update `A2A_SWITCHBOARD_TOKENS`, then `/switchboard reload` (or restart). |
| `PATCH /register → 409 peer registered by another identity` | The board entry belongs to a different caller token (re-registered by someone else, or your store was deleted). Ask the board admin to DELETE the entry, clear the alias from the caller store, then `/switchboard register` (or restart). |
| `PATCH → 403` | Your peer was revoked on that board — the board is halted until an admin restores you; then `/switchboard register`. |
| Directory shows you but `healthy: false` | You are direct-registered (no channel) and the board cannot reach `public_url`. Fix or empty `public_url` so the reverse channel is authoritative. |
| Board UI shows "Reverse channel: direct" | No live channel at that moment (channel down, or the start thread died on an unreachable board — fixed: failures are contained and the heartbeat revives dead channels). Check the gateway log for `channel connected`. |
| Channel connects but requests hang | Is the local A2A server up (`curl http://localhost:9900/health`)? Does its token list accept `A2A_SWITCHBOARD_UPSTREAM_TOKEN`? |
| Everything worked until `hermes update` | It cannot be the plugin — updates never touch user plugins. Check whether an OLD core patch resurfaced (double registration); remove it. |
| Log: `no token (add name=<alias>:token=…)` | Alias mismatch: `gateways[].name` must match `name=<alias>` in `A2A_SWITCHBOARD_TOKENS` exactly. |

---

## Architecture (for reviewers)

| File | Role |
|---|---|
| `__init__.py` | `register(ctx)`: settings/env parsing, gateway-only lifecycle, per-board wiring, heartbeat loop |
| `switchboard_client.py` | `GatewayClient`: POST/PATCH/DELETE ladder, caller-token store (0600, atomic) |
| `channel_client.py` | `ChannelClient`: SSE (`read1()` — plain `read(n)` starves chunked SSE), `chan_secret` binding, local forward with upstream token, reconnect backoff |
| `settings.yaml` | Documented template of the config.yaml settings block |
| `.env.example` | Secret template for `$HERMES_HOME/.env` |

Design constraints honored: pure stdlib (urllib/threading only) · secrets
only in `.env` · no core patches (public `register(ctx)` surface) ·
`open_credentialed_url` for credentialed calls (strips Authorization on
cross-origin redirects) · delivery handled off the SSE reader thread so a
slow agent turn never stalls the channel.

Live-verified end-to-end (2026-09-08/09, boards 0.7.x): registration +
heartbeat ladder, dual simultaneous channels, inbound PONG via both boards,
outbound attributed calls — see repo history (`444d5c7`, `2f96f66`,
`fcf617c`).
