# TODO

Known bugs and loose ends. Features and direction live in PLAN.md.
Rule: fix plus test in one commit, then move the item to **Fixed** with the
commit hash.

## Open

None.

## Blocked

- **Incoming per-caller metrics.** The board (v0.8.1) strips
  `X-Gateway-Caller` and its channel envelope has no caller field, so the
  receiving agent cannot tell who called. Unblocked when the board sends the
  caller (e.g. `src`) in the envelope.

## Fixed

| # | Problem | Commit |
|---|---------|--------|
| B1 | `POST /register` sent no `url` when `public_url` was empty → board 422; plain-text errors logged as `{}` | `b1b7276` |
| B2 | Agent card listed skill categories instead of skills | `b1b7276` |
| B3 | Agent card never refreshed; named after the hostname, not `peer_name` | `b1b7276` |
| B4 | Caller tokens keyed by alias only: re-pointing an alias leaked the old board's token | `b1b7276` |
| B5 | Token store briefly world-readable; concurrent writers clobbered each other | `b1b7276` |
| B6 | Envelope path could move the local forward to another host (and hand it the upstream token) | `b1b7276` |
| B7 | Replies over 4 MiB silently truncated (broken JSON) | `e9574bc` |
| B8 | One unbounded thread per delivered request | `e9574bc` |
| B9 | Replies echoed the envelope's `chan_secret` instead of the receiving connection's | `e9574bc` |
| B10 | Reconnect backoff reset on TCP accept → 1 s loop against a flapping board | `e9574bc` |
| B11 | Heartbeat thread could not be stopped | `e9574bc` |
| B12 | Unreachable board cost a PATCH and a POST every beat, logged every time | `e9574bc` |
| B13 | Clean-ups: leftover walrus, peer-name/gateway parsing copied three times | `e9574bc` |
| B14 | Fresh gateway skipped registration with `gateway_only: true` (plugins load before the gateway marker is set) | `e6b1b55` |
| B15 | In-process plugin reload left the old copy's channels and heartbeat running | `e9574bc` |
| B16 | PATCH 413/422/429/5xx fell back to re-minting via POST | `eda472b` |
| B17 | `idle_timeout_sec` documented but never implemented (removed) | `f545753` |
| B18 | `settings.yaml` said `gateway_only` defaults to false (it is true) | `f545753` |
| — | Channel request counts treated 4xx replies as ok (now failed, matching metrics) | `e983891` |
