"""Switchboard client: registration + heartbeat against N a2a-switchboards.

One ``GatewayClient`` per configured board. Implements the a2a-switchboard
registration protocol (docs/INTEGRATION.md §1):

  POST   /register   shared gateway/bootstrap token → mints per-peer
                     ``caller_token`` (disclosed ONCE; persisted 0600)
  PATCH  /register   steady-state heartbeat with the caller_token — partial
                     update {name, url?, card?, upstream_token?}; admission
                     state is never changed by PATCH
  DELETE /register   deregister (same token class that registered)

Status-code ladder for PATCH (verified against src/peers.rs 0.7.x):
  200 keep going · 401/404 caller token dead or entry gone → clear + POST
  fallback · 405 pre-PATCH board → POST-only for the process lifetime ·
  403 revoked / 409 foreign identity → FAIL, never re-register over it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional, Union

from hermes_cli.urllib_security import NoRedirectHandler, open_credentialed_url, url_origin

try:
    import fcntl
except ImportError:  # Windows: thread lock only
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

REGISTER_TIMEOUT = 15
CHECK_TIMEOUT = 5
_check_opener = urllib.request.build_opener(NoRedirectHandler)
DEREGISTERED = "deregistered — /switchboard register rejoins"  # GatewayClient.halted after /switchboard deregister
HEARTBEAT_MIN_INTERVAL = 60.0  # s, matches board politeness (rate limit 20/min/IP)

# Per-board caller-token store (mode 0600, under HERMES_HOME)
_TOKEN_DIRNAME = "a2a-switchboard"
_TOKEN_FILENAME = "caller_tokens.json"


def _token_store_path() -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / _TOKEN_DIRNAME / _TOKEN_FILENAME


def token_key(board_name: str, board_url: str, peer_name: str) -> str:
    """Store key: a caller token belongs to one alias AND one board origin AND one peer
    name, so re-pointing an alias at another board never sends it the old token."""
    try:
        scheme, host, port = url_origin(board_url)
    except ValueError:
        scheme, host, port = "?", board_url, None
    return f"{board_name} {scheme}://{host}:{port} {peer_name}"


_store_lock = threading.Lock()


@contextlib.contextmanager
def _locked_store():
    """Serialise read-modify-write of the store across threads (lock) and processes (flock)."""
    path = _token_store_path()
    with _store_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield path
        finally:
            os.close(fd)  # closing releases the flock


def _read_store(path: Path) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_store(path: Path, data: dict[str, str]) -> None:
    # mkstemp creates the file 0600 under a unique name: no window where tokens are
    # world-readable, and concurrent writers never share a temp file.
    fd, tmp = tempfile.mkstemp(prefix=".caller_tokens.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load_caller_token(board_name: str, board_url: str, peer_name: str) -> str:
    """Persisted caller_token for this board + peer ('' when none).

    A legacy entry keyed by the alias alone (before per-origin keys) is adopted once
    under the new key; it was minted for whatever URL the alias had at the time."""
    key = token_key(board_name, board_url, peer_name)
    data = _read_store(_token_store_path())
    if key in data or board_name not in data:
        return str(data.get(key, "") or "")
    try:
        with _locked_store() as path:
            data = _read_store(path)
            legacy = str(data.pop(board_name, "") or "")
            if legacy and key not in data:
                data[key] = legacy
            _write_store(path, data)
            return str(data.get(key, "") or "")
    except OSError as exc:
        logger.warning("a2a-switchboard[%s]: could not migrate caller_token: %s", board_name, exc)
        return ""


def store_caller_token(board_name: str, board_url: str, peer_name: str, token: str) -> None:
    """Persist a minted caller_token (0600 file, atomic replace)."""
    key = token_key(board_name, board_url, peer_name)
    try:
        with _locked_store() as path:
            data = _read_store(path)
            if data.get(key) == token:
                return
            data[key] = token
            _write_store(path, data)
        logger.info("a2a-switchboard[%s]: caller_token stored", board_name)
    except OSError as exc:
        logger.warning("a2a-switchboard[%s]: could not store caller_token: %s", board_name, exc)


def clear_caller_token(board_name: str, board_url: str, peer_name: str) -> None:
    key = token_key(board_name, board_url, peer_name)
    try:
        with _locked_store() as path:
            data = _read_store(path)
            if data.pop(key, None) is not None:
                _write_store(path, data)
    except OSError as exc:
        logger.warning("a2a-switchboard[%s]: could not clear caller_token: %s", board_name, exc)


class GatewayClient:
    """Registration + heartbeat state machine for ONE switchboard."""

    def __init__(
        self,
        *,
        board_name: str,
        url: str,
        token: str,
        peer_name: str,
        upstream_token: str = "",
        public_url: str = "",
        card: Union[dict, Callable[[], Optional[dict]], None] = None,
        local_port: int = 9900,
    ) -> None:
        self.board_name = board_name
        self.url = url.rstrip("/")
        self.token = (token or "").strip()
        self.peer_name = peer_name
        self.upstream_token = (upstream_token or "").strip()
        self.public_url = (public_url or "").strip()
        self.card = card  # a dict, or a callable rebuilt on every beat
        self.local_port = local_port
        # POST-only for the process lifetime once a pre-PATCH board answers 405
        self._post_only = False
        self._last_beat = 0.0
        self._registered = False
        self._unreachable = False  # log an outage once, not every beat
        self.board_info = ""  # what check() found at the board URL
        self.problem = ""  # actionable hint after the last failed or pending registration
        # Non-empty after 403 (revoked) / 409 (name owned by another identity): heartbeats
        # stop until a forced register (/switchboard register) clears it.
        self.halted = ""

    # ── caller token (keyed by alias + board origin + peer name) ─────────

    def caller_token(self) -> str:
        return load_caller_token(self.board_name, self.url, self.peer_name)

    def _store_caller(self, token: str) -> None:
        store_caller_token(self.board_name, self.url, self.peer_name, token)

    def _clear_caller(self) -> None:
        clear_caller_token(self.board_name, self.url, self.peer_name)

    def _card(self) -> Optional[dict]:
        if not callable(self.card):
            return self.card
        try:
            return self.card()
        except Exception as exc:  # a broken card must never stop the heartbeat
            logger.warning("a2a-switchboard[%s]: agent card failed: %s", self.board_name, exc)
            return None

    # ── wire helpers ─────────────────────────────────────────────────────

    def _request(
        self, method: str, path_qs: str, body: Optional[dict], bearer: str
    ) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.url + path_qs,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            method=method,
        )
        req.add_header("Authorization", f"Bearer {bearer}")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        try:
            with open_credentialed_url(req, timeout=REGISTER_TIMEOUT) as resp:
                raw = resp.read()
                code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                raw = exc.read() if exc.fp else b"{}"
            except Exception:
                raw = b"{}"
        except OSError:
            # URLError/socket failure (board down, DNS, timed out) — not an
            # HTTP status. Returns code 0 ("unreachable") instead of escaping:
            # an escaped URLError here used to kill the plugin's whole start
            # thread before it logged anything, leaving every channel down.
            return 0, {}
        text = raw.decode("utf-8", errors="replace").strip() if raw else ""
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            # Boards answer validation errors in plain text ("url: ..."); keep it for the log.
            return code, {"detail": text[:300]}
        return code, data if isinstance(data, dict) else {}

    # ── board check ──────────────────────────────────────────────────────

    def check(self) -> bool:
        """Is an a2a-switchboard answering at self.url? Unauthenticated GET of its card
        (no token is sent, redirects are refused). Sets board_info; True when it is."""
        req = urllib.request.Request(self.url + "/.well-known/agent.json",  # noqa: S310  # nosec B310
                                     headers={"Accept": "application/json"})
        ok = False
        try:
            with _check_opener.open(req, timeout=CHECK_TIMEOUT) as resp:
                card = json.loads(resp.read(65536).decode("utf-8"))
            name = str(card.get("name") or "") if isinstance(card, dict) else ""
            if name == "a2a-switchboard":
                ok = True
                self.board_info = f"a2a-switchboard {card.get('version') or '(unknown version)'}"
            else:
                self.board_info = (f"answers at {self.url} but is not an a2a-switchboard "
                                   f"(card name {name!r}) — check gateways[].url")
        except urllib.error.HTTPError as exc:
            exc.close()
            self.board_info = (f"HTTP {exc.code} from {self.url}/.well-known/agent.json — "
                               "is this an a2a-switchboard? check gateways[].url")
        except (OSError, ValueError) as exc:
            reason = getattr(exc, "reason", None) or exc
            self.board_info = f"unreachable at {self.url}: {reason} — check gateways[].url and the network"
        log = logger.info if ok else logger.warning
        log("a2a-switchboard[%s]: board check: %s", self.board_name, self.board_info)
        return ok

    # ── registration ladder ──────────────────────────────────────────────

    def register(self, *, force: bool = False) -> bool:
        """Register (POST) or heartbeat (PATCH). Returns True when accepted.

        Heartbeats are rate-limited to one per HEARTBEAT_MIN_INTERVAL unless
        ``force`` (first beat, or a token just changed).
        """
        import time

        if self.halted:
            if not force:
                return False
            self.halted = ""

        now = time.monotonic()
        if self._registered and not force and (now - self._last_beat) < HEARTBEAT_MIN_INTERVAL:
            return True

        # PATCH-first whenever we hold a caller token (steady state). On the
        # very first call this is what makes a pre-registered peer (caller
        # token seeded/persisted) resume instead of colliding via POST.
        if not self._post_only:
            caller = self.caller_token()
            if caller:
                code, body = self._heartbeat(caller)
                self._last_beat = now
                if code == 200:
                    self._registered = True
                    self._note_reachable()
                    self._note_state(body.get("state"))
                    return True
                if code == 0:
                    # Board unreachable: a POST would fail the same way. Try again next beat.
                    self._note_unreachable("PATCH")
                    return False
                if code == 401 or code == 404:
                    # dead token / entry deleted — re-mint below
                    self._clear_caller()
                elif code == 405:
                    self._post_only = True  # old board, stick to POST
                elif code in (403, 409):
                    # revoked / another identity owns the name — do NOT retry
                    self._halt("PATCH", code, body)
                    return False
                else:
                    # 413/422/429/5xx: the entry is fine, the update isn't — re-minting
                    # over it via POST would not help. Report and retry next beat.
                    self._note_reachable()
                    self.problem = _hint(code, body, self)
                    logger.warning("a2a-switchboard[%s]: PATCH /register → %s %s",
                                   self.board_name, code, body)
                    return False

        return self._register_post()

    def _heartbeat(self, caller_token: str) -> tuple[int, dict]:
        body: dict[str, Any] = {"name": self.peer_name}
        if self.public_url:
            body["url"] = self.public_url
        card = self._card()
        if card:
            body["card"] = card
        if self.upstream_token:
            body["upstream_token"] = self.upstream_token
        return self._request("PATCH", "/register", body, caller_token)

    def _register_post(self) -> bool:
        import time

        if not self.token:
            logger.warning(
                "a2a-switchboard[%s]: no token configured (A2A_SWITCHBOARD_TOKENS); skipping",
                self.board_name,
            )
            return False
        # The board requires url (RegBody.url: String; 422 without it). Without a
        # public_url, loopback is the honest answer: a remote board can't reach it
        # directly and serves us over the reverse channel instead.
        body: dict[str, Any] = {
            "name": self.peer_name,
            "url": self.public_url or f"http://127.0.0.1:{self.local_port}/",
        }
        card = self._card()
        if card:
            body["card"] = card
        if self.upstream_token:
            body["upstream_token"] = self.upstream_token

        code, resp = self._request("POST", "/register", body, self.token)
        if code == 0:
            self._note_unreachable("POST")
            return False
        self._note_reachable()
        if code in (403, 409):
            self._halt("POST", code, resp)
            return False
        if code not in (200, 201):
            self.problem = _hint(code, resp, self)
            logger.warning(
                "a2a-switchboard[%s]: POST /register → %s %s",
                self.board_name, code, resp,
            )
            return False

        minted = str(resp.get("caller_token") or "")
        if minted:
            self._store_caller(minted)
        self._registered = True
        self._last_beat = time.monotonic()
        logger.info(
            "a2a-switchboard[%s]: registered as %r (state=%s%s)",
            self.board_name,
            self.peer_name,
            resp.get("state"),
            ", caller_token minted" if minted else "",
        )
        self._note_state(resp.get("state"))
        return resp.get("state") in ("accepted", "updated", "registered")

    def _note_state(self, state: Any) -> None:
        if state == "pending":
            self.problem = (f"pending: an admin must accept {self.peer_name!r} on the board "
                            "(registered with a gateway-class token)")
        else:
            self.problem = ""

    def _note_unreachable(self, method: str) -> None:
        level = logging.DEBUG if self._unreachable else logging.WARNING
        self._unreachable = True
        self.problem = f"board unreachable at {self.url} — check gateways[].url and the network"
        logger.log(level, "a2a-switchboard[%s]: board unreachable (%s /register); retrying every beat",
                   self.board_name, method)

    def _note_reachable(self) -> None:
        if self._unreachable:
            self._unreachable = False
            logger.info("a2a-switchboard[%s]: board reachable again", self.board_name)

    def _halt(self, method: str, code: int, body: dict | None) -> None:
        detail = (body or {}).get("status") or (body or {}).get("detail") or "denied"
        self.halted = f"{method} /register → {code} ({detail})"
        self.problem = _hint(code, body, self)
        self._registered = False
        logger.error("a2a-switchboard[%s]: %s; NOT re-registering until /switchboard register",
                     self.board_name, self.halted)

    def deregister(self) -> str:
        """DELETE /register, then stop heartbeating until a forced register. Returns a
        one-line outcome; the caller token is kept when the board could not be reached."""
        bearer = self.caller_token() or self.token
        code, body = (self._request("DELETE", f"/register?name={urllib.parse.quote(self.peer_name, safe='')}",
                                    None, bearer) if bearer else (401, {}))
        if code == 0:
            return f"board unreachable at {self.url}; still registered"
        if code not in (200, 404):
            detail = body.get("detail") or body.get("status") or ""
            return f"DELETE /register → {code} {detail}".rstrip()
        self._clear_caller()
        self._registered = False
        self.halted = DEREGISTERED
        self.problem = ""
        return "deregistered" if code == 200 else "not registered on the board (nothing to remove)"


def _hint(code: int, body: Optional[dict], client: GatewayClient) -> str:
    """What to do about a failed /register, in one line for /switchboard."""
    detail = str((body or {}).get("detail") or (body or {}).get("status") or "").strip()
    alias, peer = client.board_name, client.peer_name
    if code == 401:
        return f"token rejected (401): update name={alias} in A2A_SWITCHBOARD_TOKENS, then /switchboard reload"
    if code == 403:
        return f"revoked on the board (403): ask an admin to restore {peer!r}, then /switchboard register"
    if code == 409:
        return (f"name {peer!r} belongs to another identity (409): ask an admin to delete it "
                "or change peer_name, then /switchboard register")
    if code == 413:
        return "agent card too large for the board (413)"
    if code == 422:
        return f"board rejected the registration (422): {detail or 'invalid name/url'}"
    if code == 429:
        return "rate limited by the board (429); retrying next beat"
    return f"/register → {code}" + (f": {detail}" if detail else "")
