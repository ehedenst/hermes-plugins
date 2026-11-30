# a2a-switchboard — project plan

## Goal

Make a Hermes agent a reliable member of an
[a2a-switchboard](https://github.com/bacnh85/a2a-switchboard) fleet:

- **Reachable** — registered with every configured board, with a reverse
  channel to each, so it works behind NAT with no inbound port.
- **Able to reach others** — every accepted directory peer appears as a
  `gw/<board-host>-<board-port>/<name>` peer in Hermes' a2a tools.
- **Observable and operable** — `/switchboard` shows what is happening and
  fixes common problems without log reading or restarts.

## Current features

| Area | What exists |
|------|-------------|
| Registration | POST mint → PATCH heartbeat; caller tokens in a 0600 store keyed by alias + board origin + peer name; halt on 403/409; no re-mint on PATCH 413/422/429/5xx; one request per beat while a board is unreachable |
| Agent card | One A2A skill (id, name, description, category tag) per installed `SKILL.md`, rebuilt every heartbeat |
| Reverse channel | SSE per board with backoff (reset on `hello`), self-healing, bounded delivery pool, 4 MiB reply cap, path check on deliveries |
| gw/* peers | Directory peers patched into `a2a_list` / `a2a_call` / `a2a_orchestrate`; pinned to the board, no redirects, off-origin peers ignored, explicit `a2a_agents` win; per-board `peers_allow` / `expose_peers`; optional `hide_unhealthy` |
| `/switchboard` | Status (board check, hints, channel health); `refresh`, `peers`, `register [board]`, `deregister [board]`, `reload`, `metrics` |
| Reload | `/switchboard reload` applies settings and tokens without a restart; an in-process plugin update hands over cleanly |
| Metrics | Opt-in (`metrics: true`): outgoing per gw/* peer, incoming per board; outcomes and p50/p95/max latency; logged on stop and exit |
| Packaging | `tools.override` declared; passes Hermes' install scan as SAFE |

## Next

| Idea | Value | Effort |
|------|-------|--------|
| Metrics: periodic summary log line | Trends without running the command | S |
| Metrics: export (Prometheus text file or the Langfuse plugin) | Dashboards and alerts | M |
| Incoming per-caller metrics | Blocked on the board (see TODO.md) | — |

## Non-goals

- No changes to Hermes core: only the plugin API and the declared
  `tools.override`.
- No third-party dependencies (stdlib plus `hermes_cli` helpers).
- No secrets in `config.yaml` or the repo.

## History

| Phase | Content | Commits |
|-------|---------|---------|
| 0 | gw/* peers, host-port naming, `/switchboard` + halt, install-scan clean | `b96de70` … `a203de2` |
| 1 | Correctness and security (B1–B6) | `b1b7276` |
| 2 | Peer health, channel status, `/switchboard peers`; gateway detection (B14) | `7cb4e97`, `e6b1b55` |
| — | Skill descriptions in the card | `fbe51b2` |
| 3 | Robustness (B7–B13, B15) | `e9574bc` |
| 4 | Peer filters, board check + hints, `deregister`, `register [board]` (B16) | `eda472b`, `b9b2c52` |
| 5 | `/switchboard reload` | `f30e504` |
| 6 | Opt-in metrics | `e983891` |
| — | Settings docs match the code (B17, B18); docs restructured | `f545753`, `3ed6020` |
