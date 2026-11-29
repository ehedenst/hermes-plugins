# TODO — known bugs

Found in the code review of 2026-11-29. Numbers match PLAN.md. Tick an item
when its fix and its test are committed.

## Phase 1 — fix in one commit, each with a test

- [x] **B1. POST /register fails with 422 when `public_url` is empty and the board is remote.**
  `switchboard_client._register_post` deletes `url` from the body, but the
  board requires it (`RegBody.url: String` in the switchboard's `peers.rs`), so
  serde rejects the request. The board's error is plain text, so the log shows
  `422 {}`. Fix: always send a url (loopback fallback), or refuse to register
  with a clear message. Log the raw response text when it isn't JSON.
- [x] **B2. The agent card lists skill categories, not skills.**
  `_agent_card()` lists the folders directly under `skills/`, which are
  categories (16 of them on the `hermes` host, which has 92 skills). Fix: list
  every `SKILL.md` and use the skill name, with its description where there is
  one.
- [x] **B3. The agent card is never refreshed.**
  It is built once in `_Runtime.start`, although the docstring says it is
  refreshed on every heartbeat. Its `name` is the hostname rather than
  `peer_name`. Fix: rebuild the card on each beat (cached and cheap), and use
  `peer_name` as its name.
- [x] **B4. The caller-token store is keyed by board alias only.**
  Pointing an alias at another board URL sends the old board's caller token to
  the new board. Fix: key by alias + board origin + peer name; migrate old
  keys.
- [x] **B5. Writing the caller-token store is unsafe.**
  The temp file is created with default permissions and only restricted to
  0600 afterwards. Its fixed name `.tmp` and the lack of a lock let the
  heartbeat thread, `/switchboard register` and other processes overwrite each
  other. Fix: create it with `os.open(..., 0o600)` under a unique name; add a
  process lock and an `fcntl` file lock.
- [x] **B6. The envelope path is spliced into the local URL unchecked.**
  `channel_client._forward_local` builds `f"http://127.0.0.1:{port}{path}"`. A
  path like `@evil.lan/x` turns `evil.lan` into the host and sends
  `upstream_token` there. Fix: accept only paths that start with a single `/`;
  answer 400 otherwise.

## Phase 1b — smaller items (fix when touching the file)

- [ ] **B7.** Local responses over 4 MiB are cut off silently, which breaks the
  JSON. `HTTPError` bodies have no size cap at all. Fix: return a clean 502
  with an error message when the cap is exceeded.
- [ ] **B8.** Every delivered request starts a new thread, with no limit. Fix:
  use a bounded `ThreadPoolExecutor`.
- [ ] **B9.** Responses echo the envelope's `chan_secret` instead of the one
  received in `hello`.
- [ ] **B10.** The reconnect backoff resets as soon as the connection opens.
  When a board accepts and then immediately drops the connection, the plugin
  reconnects every second. Reset the backoff only after a stable period or the
  first event.
- [ ] **B11.** The heartbeat thread is never stopped by `shutdown()`.
- [ ] **B12.** When a board is unreachable (code 0), each beat still makes both
  a PATCH and a POST attempt.
- [ ] **B13.** Clean-ups:
  - remove the leftover `startled :=` walrus in `_Runtime.start`;
  - move the parsing of `peer_name` and `gateways`, now copied in three
    places, into one helper.
