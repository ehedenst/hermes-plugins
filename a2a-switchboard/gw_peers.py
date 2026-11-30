"""Expose switchboard directory peers as ``gw/<host>-<port>/<name>`` in Hermes' built-in a2a toolset.

Swaps functions in the loaded a2a tools module (``plugins/platforms/a2a/tools.py``):

  _configured_peers()  a2a_agents merged over the gw/* directory entries (explicit entries win).
                       Each gw/* entry authenticates with this board's caller_token, so the
                       routing log attributes calls to our peer name, not the bootstrap token.
  _rpc_url()           URLs under <switchboard>/peer/ stay pinned there (trailing slash kept);
                       the stock version follows the peer's Agent Card to its direct LAN URL
                       and would send the switchboard token there.
  _http_json()         requests under <switchboard>/peer/ never follow redirects (urllib
                       would replay Authorization to wherever a 3xx points).

Directory entries whose URL is not on the switchboard origin are ignored.
"""

from __future__ import annotations

import json
import fnmatch
import logging
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from hermes_cli.urllib_security import NoRedirectHandler, url_origin

from .metrics import METRICS
from .switchboard_client import load_caller_token

logger = logging.getLogger(__name__)

_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_TTL = 60.0  # s between directory refreshes
_TIMEOUT = 5  # s per directory fetch
_MARK = "_a2a_switchboard_patched"  # the GwPeers currently wired into a module
_ORIG = "_a2a_switchboard_orig"  # the module's stock functions, kept across reloads
_opener = urllib.request.build_opener(NoRedirectHandler)


def _skill_names(skills: Any) -> list[str]:
    """Directory skills (plain names or A2A skill dicts) -> capability strings for a2a_orchestrate."""
    out = []
    for s in skills if isinstance(skills, list) else []:
        n = s if isinstance(s, str) else (s.get("id") or s.get("name")) if isinstance(s, dict) else None
        if n:
            out.append(str(n))
    return out


def _gw_prefix(board: str) -> str:
    origin = url_origin(board)
    return f"gw/{origin[1]}-{origin[2]}/"  # board host-port keeps names unique across boards


def _outcome(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason):
        return "timeout"
    return "unreachable" if isinstance(exc, urllib.error.URLError) else "error"


class GwPeers:
    def __init__(self, boards: list[tuple], self_name: str, hide_unhealthy: bool = False) -> None:
        self._lock = threading.Lock()
        self.configure(boards, self_name, hide_unhealthy)

    def configure(self, boards: list[tuple], self_name: str, hide_unhealthy: bool = False) -> None:
        """(Re)apply settings; /switchboard reload calls it. Drops the cached directory.

        boards: (alias, url) or (alias, url, {"allow": [glob, ...]}) in config order (= precedence).
        An empty or missing allow list exposes every directory peer."""
        with self._lock:
            # http(s) only, so a2a traffic can never be sent to file:/custom schemes
            self._boards = [(b[0], b[1].rstrip("/")) for b in boards
                            if urllib.parse.urlparse(b[1]).scheme in ("http", "https")]
            self._allow = {b[0]: [str(g) for g in (b[2].get("allow") or [])]
                           for b in boards if len(b) > 2 and isinstance(b[2], dict)}
            self._self = self_name
            self._hide_unhealthy = hide_unhealthy
            self._by_board: dict[str, dict[str, dict]] = {}
            self._meta: dict[str, dict] = {}  # gw name -> {"healthy", "channel"} from the directory
            self._errors: dict[str, str] = {}  # alias -> why the last fetch gave nothing new
            self._fetched = 0.0

    def on_board(self, url: str) -> bool:
        return any(url.startswith(board + "/peer/") for _, board in self._boards)

    def gw_name(self, url: str) -> str:
        """gw/<host>-<port>/<peer> for a URL under <board>/peer/<peer>/ ('' when off-board)."""
        for _, board in self._boards:
            if url.startswith(board + "/peer/"):
                return _gw_prefix(board) + url[len(board) + 6:].split("/", 1)[0]
        return ""

    def _fetch(self, board: str, token: str, allow: list[str]) -> tuple[dict[str, dict], dict[str, dict]]:
        # board is http(s)-only (filtered in __init__); parse errors are caught in peers()
        req = urllib.request.Request(board + "/.well-known/agent.json",  # noqa: S310  # nosec B310
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        with _opener.open(req, timeout=_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        origin = url_origin(board)
        prefix = _gw_prefix(board)
        out: dict[str, dict] = {}
        meta: dict[str, dict] = {}
        for p in (data.get("peers") if isinstance(data, dict) else None) or []:
            if not isinstance(p, dict):
                continue
            name, rel = str(p.get("name") or ""), str(p.get("url") or "")
            # "." / ".." pass the charset but would escape /peer/ — refuse them.
            if not _NAME.match(name) or not name.strip(".") or name == self._self or not rel:
                continue
            if allow and not any(fnmatch.fnmatchcase(name, g) for g in allow):
                continue  # peers_allow: only the listed peers reach the a2a tools
            try:
                same_origin = url_origin(urllib.parse.urljoin(board + "/", rel)) == origin
            except ValueError:
                same_origin = False
            if not same_origin:
                logger.warning("a2a-switchboard: ignoring directory peer %r: url %r is off the switchboard origin",
                               name, rel)
                continue
            out[prefix + name] = {"url": f"{board}/peer/{name}/",
                                 "auth": {"type": "bearer", "token": token},
                                 "capabilities": _skill_names(p.get("skills"))}
            # Missing "healthy" (older boards) counts as healthy: hide only what the board flags.
            meta[prefix + name] = {"healthy": p.get("healthy") is not False, "channel": bool(p.get("channel"))}
        return out, meta

    def peers(self) -> dict[str, dict]:
        with self._lock:  # held across the fetch: concurrent callers wait instead of refetching
            if not self._fetched or time.monotonic() - self._fetched >= _TTL:
                for alias, board in self._boards:
                    token = load_caller_token(alias, board, self._self)
                    if not token:
                        self._drop_board(alias)
                        self._errors[alias] = "no caller token stored (not registered yet)"
                        continue
                    try:
                        old = self._by_board.get(alias, {})
                        self._by_board[alias], meta = self._fetch(board, token, self._allow.get(alias, []))
                        for name in old.keys() - self._by_board[alias].keys():
                            self._meta.pop(name, None)
                        self._meta.update(meta)
                        self._errors.pop(alias, None)
                    except Exception as exc:  # keep the last good listing for this board
                        self._errors[alias] = f"directory fetch failed: {exc}"
                        logger.warning("a2a-switchboard[%s]: directory fetch failed: %s", alias, exc)
                self._fetched = time.monotonic()
            merged = self._merged()
            if self._hide_unhealthy:
                merged = {n: e for n, e in merged.items() if self._healthy(n)}
            return merged

    def _drop_board(self, alias: str) -> None:
        """Caller holds self._lock."""
        for name in self._by_board.pop(alias, {}):
            self._meta.pop(name, None)

    def _healthy(self, name: str) -> bool:
        """Caller holds self._lock."""
        return self._meta.get(name, {}).get("healthy", True)

    def peer_lines(self) -> list[str]:
        """/switchboard peers: every directory peer with health, route and capabilities
        (refetches when the cache is stale, like an a2a call would)."""
        self.peers()
        with self._lock:
            merged = self._merged()
            meta = dict(self._meta)
        if not merged:
            return ["No gw/* peers (see /switchboard for directory errors)."]
        lines = []
        for name in sorted(merged):
            m = meta.get(name, {})
            health = "healthy" if m.get("healthy", True) else "UNHEALTHY"
            if self._hide_unhealthy and health == "UNHEALTHY":
                health += " (hidden from a2a tools)"
            route = "channel" if m.get("channel") else "direct"
            caps = merged[name].get("capabilities") or []
            shown = ", ".join(caps[:8]) + (f", … (+{len(caps) - 8})" if len(caps) > 8 else "")
            lines.append(f"  {name}  {health} · {route}" + (f" · {shown}" if shown else ""))
        return [f"gw peers: {len(merged)}", *lines]

    def refresh(self) -> dict[str, dict]:
        """/switchboard refresh: refetch the directory now, ignoring the TTL."""
        with self._lock:
            self._fetched = 0.0
        return self.peers()

    def status_lines(self) -> list[str]:
        """Cached view for /switchboard (no network)."""
        with self._lock:
            merged = self._merged()
            errors = dict(self._errors)
            age = time.monotonic() - self._fetched if self._fetched else None
            unhealthy = {n for n in merged if not self._healthy(n)}
        when = f"fetched {int(age)}s ago" if age is not None else "not fetched yet"
        hidden = " (hidden from a2a tools)" if self._hide_unhealthy else ""
        lines = [f"gw peers: {len(merged)} ({when})"]
        lines += [f"  {name}" + (f"  UNHEALTHY{hidden}" if name in unhealthy else "") for name in sorted(merged)]
        lines += [f"  [{alias}] {err}" for alias, err in errors.items()]
        return lines

    def _merged(self) -> dict[str, dict]:
        """Caller holds self._lock."""
        merged: dict[str, dict] = {}
        for alias, _ in self._boards:  # same board listed twice: first configured alias wins
            for name, entry in self._by_board.get(alias, {}).items():
                merged.setdefault(name, entry)
        return merged

    def patch(self) -> None:
        """Swap the functions in every loaded a2a tools module (idempotent). A module wired
        by an older copy of this plugin (in-process reload) is rewired to this one."""
        for name, mod in list(sys.modules.items()):
            try:
                if (not name.endswith(".tools") or getattr(mod, _MARK, None) is self
                        or "a2a_call" not in (getattr(mod, "_TOOLS", None) or {})
                        or not all(callable(getattr(mod, f, None))
                                   for f in ("_configured_peers", "_rpc_url", "_http_json"))):
                    continue
            except Exception as exc:  # lazy/proxy modules can raise on attribute access
                logger.debug("a2a-switchboard: skipped module %s: %s", name, exc)
                continue
            self._patch_module(mod)
            logger.info("a2a-switchboard: gw/* peers wired into %s", name)

    def _patch_module(self, mod: Any) -> None:
        # Wrap the stock functions, never an older copy's wrappers (no chains after reloads).
        if getattr(mod, _ORIG, None) is None:
            setattr(mod, _ORIG, (mod._configured_peers, mod._rpc_url, mod._http_json))
        orig_peers, orig_rpc, orig_http = getattr(mod, _ORIG)

        def _configured_peers() -> dict:
            return {**self.peers(), **(orig_peers() or {})}

        def _rpc_url(base_url: str, card: Any) -> str:
            return base_url if self.on_board(base_url) else orig_rpc(base_url, card)

        def _http_json(url: str, headers: dict, timeout: int, method: str, data: Any = None) -> dict:
            if not self.on_board(url):
                return orig_http(url, headers, timeout, method, data)
            # on_board() => http(s) board URL. Errors propagate like the stock _http_json.
            req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310  # nosec B310
            if method != "POST" or not METRICS.enabled:  # card GETs are not calls
                with _opener.open(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            started = time.monotonic()
            try:
                with _opener.open(req, timeout=timeout) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:
                METRICS.record("outgoing", self.gw_name(url), False, _outcome(exc), time.monotonic() - started)
                raise
            rpc_error = isinstance(result, dict) and "error" in result
            METRICS.record("outgoing", self.gw_name(url), not rpc_error, "JSON-RPC error",
                           time.monotonic() - started)
            return result

        mod._configured_peers, mod._rpc_url, mod._http_json = _configured_peers, _rpc_url, _http_json
        setattr(mod, _MARK, self)
