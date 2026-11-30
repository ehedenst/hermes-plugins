# Notes for AI agents

A Hermes Agent plugin that connects one Hermes to one or more
[a2a-switchboard](https://github.com/bacnh85/a2a-switchboard) boards. Read
README.md for user-facing behaviour, PLAN.md for direction and TODO.md for
known bugs.

## Tech stack

- Python 3.11+ (the `hermes` host runs 3.11 in its venv), **standard library
  only**. Never add a dependency.
- Runs **inside the Hermes process** as a plugin. It may import
  `hermes_cli.*` helpers: `hermes_cli.urllib_security`
  (`open_credentialed_url`, `NoRedirectHandler`, `url_origin`).
- Networking: `urllib.request`, with SSE for the reverse channel and
  JSON-over-HTTP for registration.
- Tests: `unittest` with a stdlib `HTTPServer` acting as the board; no network
  access.
- Lint: ruff (the editor runs it). Existing UP045/S310 warnings are known.

## File structure

```text
a2a-switchboard/
├── plugin.yaml           # manifest: name, version, capabilities [tools.override]
├── __init__.py           # register(ctx): settings, _Runtime (registration, channels,
│                         #   heartbeat), /switchboard command, gw/* hook wiring
├── switchboard_client.py # GatewayClient: POST/PATCH /register ladder, halt on
│                         #   403/409; 0600 caller-token store
├── channel_client.py     # ChannelClient: reverse SSE channel, delivers board
│                         #   requests to the local A2A server, posts responses
├── gw_peers.py           # GwPeers: fetches the board directory, patches the a2a
│                         #   tools module (_configured_peers, _rpc_url, _http_json)
├── metrics.py            # opt-in in-memory call metrics for /switchboard metrics
├── settings.yaml         # documented default settings
├── .env.example          # secret template (tokens live in $HERMES_HOME/.env)
├── tests/                # test_gw_peers.py (gw/* + halt), test_phase1.py (B1–B6),
│                         #   test_status.py (health + status), test_phase3.py (B7–B15),
│                         #   test_backlog.py (filters, board check, deregister),
│                         #   test_reload.py (/switchboard reload),
│                         #   test_metrics.py (/switchboard metrics)
├── README.md · PLAN.md · TODO.md · this file
```

## Commands

```bash
# tests (Hermes checkout on PYTHONPATH for hermes_cli imports)
PYTHONPATH=~/Repos/github.com/NousResearch/hermes-agent \
  python3 -m unittest discover -s tests

# Hermes' install scan, run locally. It must stay "Verdict: SAFE"
# (scan_plugin in hermes_cli.plugins_install_scan, with source="community").
```

Delete `__pycache__/` after running the tests; it is not tracked.

## Rules

- **Secrets:** tokens come only from env vars (`A2A_SWITCHBOARD_TOKENS`,
  `A2A_SWITCHBOARD_CALLER_TOKENS`, `A2A_SWITCHBOARD_UPSTREAM_TOKEN`) or the 0600
  caller-token store. Never log full tokens; never put them in config or code.
  Use obvious placeholders in examples (`agw_...`), never realistic tokens.
- **Install scan:** docs, tests and docstrings must not contain literal
  `IP:port` pairs, Hermes-home paths spelled with a tilde (the `.env` and
  `config.yaml` under the tilde-dot-hermes folder), clone commands, or a quoted
  token value of 20+ characters. Use `board.lan`-style hostnames, `localhost`
  and `$HERMES_HOME/...`. Run the scan after touching docs.
- **gw/* peers:**
  - gw calls must stay pinned to `<board>/peer/<name>/` (`_rpc_url`);
  - redirects are never followed (`NoRedirectHandler`);
  - directory peers whose url leaves the board origin are ignored;
  - explicit `a2a_agents` entries win over gw entries;
  - gw entries use the caller token, never the bootstrap token.
- **Registration:** 403/409 halts a board until `/switchboard register`; never
  re-register over a revoked entry or another identity.
- **Never block startup:**
  - `register(ctx)` does no network I/O; startup runs in a daemon thread;
  - `/switchboard` (status) is cache-only;
  - network timeouts are bounded (5s directory, 15s register).
- **Threads:** shared state in `_Runtime` / `GwPeers` is guarded by their
  locks; keep network calls outside `_Runtime._lock`.
- **Protocol reference:** the switchboard's `docs/INTEGRATION.md` and
  `src/peers.rs`. Check them before changing registration or channel
  behaviour.
- **Tests:** every bug fix and every non-trivial branch gets a unit test
  against the fake board in `tests/`.
- **Commits:** conventional style, `fix(a2a-switchboard): ...` /
  `feat(a2a-switchboard): ...`. Commit or push only when the maintainer asks.
- **Deploy:** the `hermes` host installs from GitHub with
  `hermes plugins update a2a-switchboard`; changes reach it only after a push.
