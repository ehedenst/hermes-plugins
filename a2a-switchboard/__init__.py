"""a2a-switchboard plugin for Hermes Agent.

Connects this Hermes to one or more a2a-switchboard gateways:

  1. REGISTRATION — POST/PATCH /register with heartbeat refresh
     (switchboard_client.GatewayClient, one per board).
  2. REVERSE CHANNEL — an outbound SSE connection per board
     (channel_client.ChannelClient), so the fleet can deliver A2A requests
     to this agent even when firewalls/NAT block every inbound route.

Configuration surface:
  - settings.yaml (rendered to plugins.entries.a2a-switchboard.settings in
    $HERMES_HOME/config.yaml): gateway URLs + aliases, peer name, public_url,
    heartbeat/idle knobs, gateway_only.
  - $HERMES_HOME/.env (REQUIRED for anything credential-shaped):
      A2A_SWITCHBOARD_TOKENS         name=<alias>:token=<agw_...>;...   (secrets)
      A2A_SWITCHBOARD_UPSTREAM_TOKEN  your inbound-server bearer token   (secret)
      A2A_SWITCHBOARD_CALLER_TOKENS   optional pre-seeded caller tokens  (secrets)

Lifecycle: register(ctx) is called by Hermes' PluginManager for every
kind: standalone plugin. Registration + channels start in gateway/web
processes only (gateway_only=true, the default) — CLI one-shots stay fast.
Teardown is wired to on_session_finalize? No — process exit: the channel
threads are daemon threads, and deregistration is intentionally NOT
automatic (a board entry surviving a restart is the desired steady state).
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

_PLUGIN_ID = "a2a-switchboard"

# tokens parse: name=<alias>:token=<value>[;name=<alias>:token=<value>]...
_TOKEN_ENTRY = re.compile(r"name=([^:,;\s]+)\s*:\s*token=([^,;\s]+)")


def _parse_token_map(raw: str, kind: str) -> dict[str, str]:
    """Parse 'name=a:token=x;name=b:token=y' → {a: x, b: y}. Last wins."""
    out: dict[str, str] = {}
    for alias, token in _TOKEN_ENTRY.findall(raw or ""):
        out[alias.strip()] = token.strip()
    if (raw or "").strip() and not out:
        logger.warning(
            "a2a-switchboard: %s set but no 'name=<alias>:token=<value>' entries parsed", kind
        )
    return out


def _settings(ctx: Any) -> dict[str, Any]:
    """Plugin settings dict (settings.yaml → config subtree)."""
    cfg: dict[str, Any] = {}
    for key in ("gateways", "peer_name", "public_url", "heartbeat_sec",
                "idle_timeout_sec", "gateway_only", "local_port",
                "ensure_channel_on", "hide_unhealthy", "metrics"):
        try:
            v = ctx.get_config(key)
        except Exception:
            v = None
        if v is not None:
            cfg[key] = v
    return cfg


def _in_gatewayish_process() -> bool:
    """True in the long-lived server processes (gateway / web / desktop)."""
    if os.environ.get("_HERMES_GATEWAY") == "1" or os.environ.get("HERMES_WEB_SERVER"):
        return True
    return "gateway.run" in sys.modules or "hermes_cli.web_server" in sys.modules


# Plugins load before `hermes gateway run` imports gateway.run (which sets _HERMES_GATEWAY),
# so a fresh gateway looks like a CLI at register() time. Wait for it to show up.
_GATEWAY_WAIT_SEC = 60.0


def _wait_for_gateway(timeout: float = _GATEWAY_WAIT_SEC, step: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout
    while not _in_gatewayish_process():
        if time.monotonic() >= deadline:
            return False
        time.sleep(step)
    return True


def _metrics() -> Any:
    from .metrics import METRICS
    return METRICS


def _env(key: str) -> str:
    """A secret/env value, read fresh: Hermes' .env-first lookup (an edited .env wins
    over the value the process started with; 1Password op:// refs resolve), else os.environ."""
    try:
        from hermes_cli.config import get_env_value_prefer_dotenv
        value = str(get_env_value_prefer_dotenv(key) or "")
    except Exception:
        value = ""
    # An unresolved secret reference is never a token: keep what the process was given.
    return value if value and not value.lstrip().startswith("op://") else os.environ.get(key, "")


def _peer_name(cfg: dict[str, Any]) -> str:
    return str(cfg.get("peer_name") or os.uname().nodename.split(".")[0]).strip()


def _gateways(cfg: dict[str, Any]) -> list[Any]:
    gateways = cfg.get("gateways") or []
    return [gateways] if isinstance(gateways, dict) else list(gateways)  # tolerate a single mapping


class _Runtime:
    """Owns the per-board GatewayClient + ChannelClient pairs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._channels: dict[str, Any] = {}
        self._clients: list[Any] = []
        self._started = False
        self._local_port = 9900
        self._ensure_on: Any = True
        self._channel_cls: Any = None
        self._stop = threading.Event()
        self._heartbeat: Optional[threading.Thread] = None
        self._specs: dict[str, dict[str, Any]] = {}  # alias -> the spec its client was built from
        self._interval = 60  # heartbeat_sec, re-read on reload

    def _plan(self, cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        """The boards the settings and tokens ask for, one comparable spec per board
        (reload diffs them), plus notes for the entries that can't run."""
        from .switchboard_client import load_caller_token, store_caller_token

        tokens = _parse_token_map(_env("A2A_SWITCHBOARD_TOKENS"), "A2A_SWITCHBOARD_TOKENS")
        caller_seeds = _parse_token_map(_env("A2A_SWITCHBOARD_CALLER_TOKENS"),
                                        "A2A_SWITCHBOARD_CALLER_TOKENS")
        upstream = _env("A2A_SWITCHBOARD_UPSTREAM_TOKEN").strip()
        peer_name = _peer_name(cfg)
        public_url = str(cfg.get("public_url") or "").strip()
        try:
            local_port = int(_env("A2A_PORT") or cfg.get("local_port") or 9900)
        except (TypeError, ValueError):
            local_port = 9900
        # ensure_channel_on (default true): the reverse channel IS the point
        # of the plugin — keep it open even when the board could reach us
        # directly at public_url. false opts a board back into direct-only.
        ensure_on = cfg.get("ensure_channel_on", True) is not False

        specs: list[dict[str, Any]] = []
        notes: list[str] = []
        for gw in _gateways(cfg):
            if not isinstance(gw, dict) or not gw.get("name") or not gw.get("url"):
                notes.append("skipped an invalid gateways[] entry")
                continue
            alias = str(gw["name"]).strip()
            url = str(gw["url"]).strip().rstrip("/")
            # Seed a pre-migrated caller token into the 0600 store so the
            # PATCH-first path finds it uniformly.
            seed = caller_seeds.get(alias)
            if seed and not load_caller_token(alias, url, peer_name):
                store_caller_token(alias, url, peer_name, seed)
            # PATCH-only path still works with a stored caller token.
            token = tokens.get(alias) or seed or load_caller_token(alias, url, peer_name)
            if not token:
                notes.append(f"{alias}: no token (add name={alias}:token=… to A2A_SWITCHBOARD_TOKENS)")
                continue
            specs.append({
                "alias": alias, "url": url, "token": token, "peer_name": peer_name,
                "upstream": upstream, "local_port": local_port, "ensure_on": ensure_on,
                # Per-gateway public_url override: what THIS board would use to reach
                # us directly. Falls back to the global public_url.
                "public_url": str(gw.get("public_url") or public_url),
            })
        return specs, notes

    def _add(self, spec: dict[str, Any]) -> str:
        """Register one board and open its channel; '' when the channel is on, else a note."""
        from .switchboard_client import GatewayClient

        peer_name = spec["peer_name"]
        client = GatewayClient(
            board_name=spec["alias"],
            url=spec["url"],
            token=spec["token"],
            peer_name=peer_name,
            upstream_token=spec["upstream"],
            public_url=spec["public_url"],
            card=lambda: _agent_card(peer_name),  # rebuilt every beat: new skills propagate
            local_port=spec["local_port"],
        )
        client.check()  # names a wrong URL / non-switchboard up front, in log and /switchboard
        ok = client.register(force=True)
        with self._lock:
            self._clients.append(client)
            self._specs[spec["alias"]] = spec
        return self._sync_channel(client, ok)

    def _drop(self, alias: str) -> None:
        """Forget one board: close its channel, stop heartbeating it (no DELETE)."""
        with self._lock:
            self._clients = [c for c in self._clients if c.board_name != alias]
            self._specs.pop(alias, None)
            chan = self._channels.pop(alias, None)
        if chan is not None:
            chan.stop()

    def _apply_globals(self, cfg: dict[str, Any], specs: list[dict[str, Any]]) -> None:
        if specs:
            self._local_port, self._ensure_on = specs[0]["local_port"], specs[0]["ensure_on"]
        try:
            self._interval = max(60, int(cfg.get("heartbeat_sec") or 60))
        except (TypeError, ValueError):
            self._interval = 60

    def start(self, cfg: dict[str, Any]) -> str:
        if not _gateways(cfg):
            return "no gateways configured (settings.gateways)"
        if self._channel_cls is None:
            try:
                from .channel_client import ChannelClient
            except Exception:
                import channel_client as ccmod  # hyphen-named dir: fallback import
                ChannelClient = ccmod.ChannelClient
            self._channel_cls = ChannelClient

        specs, notes = self._plan(cfg)
        self._apply_globals(cfg, specs)
        started: list[str] = []
        for spec in specs:
            note = self._add(spec)
            if note:
                notes.append(note)
            else:
                started.append(spec["alias"])

        parts = [f"channels on: {', '.join(started) or 'none'}"]
        parts += [f"[{n}]" for n in notes]
        self._start_heartbeat()
        return "; ".join(parts)

    def reload(self, cfg: dict[str, Any]) -> list[str]:
        """/switchboard reload: apply changed settings and tokens without a restart. Boards
        whose spec is unchanged keep their registration and channel untouched; changed ones
        are rebuilt, removed ones dropped (their board entry stays: deregister first to leave)."""
        specs, notes = self._plan(cfg)
        wanted = {s["alias"]: s for s in specs}
        with self._lock:
            had = dict(self._specs)
        old_names = {s["peer_name"] for s in had.values()}
        lines: list[str] = []
        for alias in had:
            if alias not in wanted:
                self._drop(alias)
                lines.append(f"{alias}: removed (its entry stays on the board; "
                             "/switchboard deregister before removing to leave it)")
        self._apply_globals(cfg, specs)
        for alias, spec in wanted.items():
            if had.get(alias) == spec:
                lines.append(f"{alias}: unchanged")
                continue
            if alias in had:
                self._drop(alias)
            note = self._add(spec)
            verb = "reconfigured" if alias in had else "added"
            lines.append(f"{alias}: {verb} — {note.split(': ', 1)[-1] if note else 'registered, reverse channel on'}")
        new_names = {s["peer_name"] for s in specs}
        if old_names and new_names and old_names != new_names:
            lines.append(f"peer_name changed ({', '.join(sorted(old_names))} → {', '.join(sorted(new_names))}): "
                         "the old entries stay on their boards until removed there")
        return lines + notes

    def _sync_channel(self, client: Any, ok: bool) -> str:
        """Open (or reopen) the reverse channel for a board that accepted us.
        Returns '' when the channel is on, else a note saying why not."""
        alias = client.board_name
        if client.halted:
            return f"{alias}: halted — {client.halted}"
        # A board is worth a channel when it accepted us OR we hold a
        # stored caller token (entry already accepted earlier).
        caller = client.caller_token()
        if not (ok or caller):
            return f"{alias}: registration failed — {client.problem or 'see log'}"
        if self._ensure_on is False:
            return f"{alias}: ensure_channel_on=false — direct only, no reverse channel"
        token = caller or client.token
        with self._lock:
            chan = self._channels.get(alias)
        if chan is not None and chan._token != token:  # re-registration minted a new caller token
            chan.stop()
            chan = None
        if chan is None:
            chan = self._channel_cls(
                board_url=client.url,
                peer_name=client.peer_name,
                token=token,
                local_port=self._local_port,
                local_auth_token=client.upstream_token or None,
                board_name=alias,
            )
            with self._lock:
                self._channels[alias] = chan
        if not chan.is_running:
            chan.start()
        return ""

    def register_now(self, board: str = "") -> list[str]:
        """/switchboard register [board]: force a registration on one board (every board
        when none is named), clearing any halt."""
        with self._lock:
            clients = [c for c in self._clients if not board or c.board_name == board]
        lines = []
        for client in clients:
            client.check()
            ok = client.register(force=True)
            note = self._sync_channel(client, ok)
            lines.append(note or f"{client.board_name}: registered, reverse channel on")
        return lines

    def deregister(self, board: str = "") -> list[str]:
        """/switchboard deregister [board]: leave a board (all when none is named) until
        /switchboard register or a gateway restart rejoins it."""
        from .switchboard_client import DEREGISTERED

        with self._lock:
            clients = [c for c in self._clients if not board or c.board_name == board]
        lines = []
        for client in clients:
            outcome = client.deregister()
            if client.halted == DEREGISTERED:
                with self._lock:
                    chan = self._channels.pop(client.board_name, None)
                if chan is not None:
                    chan.stop()
            lines.append(f"{client.board_name}: {outcome}")
        return lines

    def status_lines(self) -> list[str]:
        from .switchboard_client import DEREGISTERED

        with self._lock:
            clients = list(self._clients)
            channels = dict(self._channels)
        lines = []
        for c in clients:
            state = ("DEREGISTERED" if c.halted == DEREGISTERED
                     else f"HALTED ({c.halted})" if c.halted
                     else "UNREACHABLE" if c._unreachable
                     else "registered" if c._registered else "not registered")
            chan = channels.get(c.board_name)
            chan_state = "on" if chan is not None and chan.is_running else "off"
            ct = "stored" if c.caller_token() else "none"
            lines.append(f"  {c.board_name}  {c.url}  {state} · channel {chan_state} · caller token {ct}")
            if c.board_info:
                lines.append(f"    board: {c.board_info}")
            if chan is not None:
                lines.append(f"    channel: {chan.status_text()}")
            if c.problem:
                lines.append(f"    hint: {c.problem}")
        return lines

    def _start_heartbeat(self) -> None:
        """Background loop re-PATCHing each board every heartbeat_sec so
        skill/IP changes propagate (GatewayClient rate-limits internally)."""

        def _loop() -> None:
            while not self._stop.wait(self._interval):
                with self._lock:
                    clients = list(self._clients)
                    channels = dict(self._channels)
                for client in clients:
                    try:
                        client.register()
                    except Exception as exc:
                        logger.warning(
                            "a2a-switchboard[%s]: heartbeat failed: %s",
                            client.board_name, exc,
                        )
                # Self-heal: a channel thread can die (host sleep, long
                # network loss). revive dead channels so "reverse" stays the
                # steady state instead of silently decaying to direct.
                for alias, chan in channels.items():
                    if chan.is_running:
                        continue
                    try:
                        chan.start()
                        logger.warning(
                            "a2a-switchboard[%s]: revived dead reverse channel", alias
                        )
                    except Exception as exc:
                        logger.warning(
                            "a2a-switchboard[%s]: channel revive failed: %s", alias, exc
                        )

        if self._heartbeat is not None and self._heartbeat.is_alive():
            return
        self._stop.clear()
        self._heartbeat = threading.Thread(target=_loop, name="a2a-switchboard-heartbeat", daemon=True)
        self._heartbeat.start()

    def stop(self) -> None:
        """Stop the heartbeat and every reverse channel (shutdown, or a newer copy taking over)."""
        _metrics().log_summary("plugin stop")
        self._stop.set()
        with self._lock:
            channels, self._channels = self._channels, {}
            self._clients = []
            self._specs = {}
        for chan in channels.values():
            try:
                chan.stop()
            except Exception:
                pass


_runtime = _Runtime()

# A reload (e.g. `hermes plugins update` in a running gateway) imports a fresh copy of
# this module; the old copy's channel and heartbeat threads would keep running beside
# the new ones. The live runtime is parked on `sys` so the next copy can stop it.
_LIVE_ATTR = "_a2a_switchboard_live_runtime"


def _retire_previous() -> None:
    old = getattr(sys, _LIVE_ATTR, None)
    if old is None or old is _runtime:
        return
    try:
        old.stop()
        logger.info("a2a-switchboard: stopped the previous plugin copy's channels (reload)")
    except Exception as exc:
        logger.warning("a2a-switchboard: could not stop the previous copy: %s", exc)
    if getattr(sys, _LIVE_ATTR, None) is old:
        delattr(sys, _LIVE_ATTR)


_SKILL_DESC_LIMIT = 300  # chars per skill in the card; full text stays in SKILL.md
_BLOCK_SCALARS = (">", "|", ">-", "|-", ">+", "|+")


def _frontmatter(text: str) -> dict[str, Any]:
    """SKILL.md frontmatter via Hermes' own parser; a minimal key: value fallback otherwise."""
    try:
        from agent.skill_utils import parse_frontmatter
        fm = parse_frontmatter(text)[0] or {}
        # Without PyYAML Hermes splits lines too and leaves block scalars as ">".
        if str(fm.get("description", "")).strip() not in _BLOCK_SCALARS:
            return fm
    except Exception:
        pass
    lines = text.splitlines()
    out: dict[str, Any] = {}
    if not lines or lines[0].strip() != "---":
        return out
    key = ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line[:1].isspace():  # continuation of a `key: >` / `key: |` block scalar
            if key:
                out[key] = f"{out[key]} {line.strip()}".strip()
            continue
        k, sep, value = line.partition(":")
        key = ""
        if not sep:
            continue
        value = value.strip()
        if value in _BLOCK_SCALARS:
            key, out[k.strip()] = k.strip(), ""
        elif value:
            out[k.strip()] = value
    return out


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3].rsplit(" ", 1)[0] + "..."


def _skill_entry(skill_md: Any, skills_dir: Any) -> dict[str, Any]:
    """A2A AgentSkill for one SKILL.md: id/name from frontmatter `name:` (else the folder),
    description from `description:`, and the category folder as a tag."""
    try:
        fm = _frontmatter(skill_md.read_text(encoding="utf-8", errors="replace")[:16384])
    except OSError:
        fm = {}
    name = str(fm.get("name") or "").strip().strip("\"'") or skill_md.parent.name
    desc = str(fm.get("description") or "").strip().strip("\"'")
    entry: dict[str, Any] = {"id": name, "name": name, "description": _clip(desc, _SKILL_DESC_LIMIT)}
    parts = skill_md.relative_to(skills_dir).parts
    if len(parts) > 2:  # <category>/<skill>/SKILL.md
        entry["tags"] = [parts[0]]
    return entry


def _agent_card(peer_name: str) -> Optional[dict]:
    """Capability card for the board directory: one A2A skill (id, name, description, tags)
    per installed Hermes skill (skills/<category>/<skill>/SKILL.md)."""
    import pathlib

    skills_dir = pathlib.Path(
        os.environ.get("HERMES_HOME") or str(pathlib.Path.home() / ".hermes")
    ) / "skills"
    by_id: dict[str, dict[str, Any]] = {}
    try:
        for md in sorted(skills_dir.rglob("SKILL.md")):
            if any(part.startswith((".", "_")) for part in md.relative_to(skills_dir).parts):
                continue
            entry = _skill_entry(md, skills_dir)
            by_id.setdefault(entry["id"], entry)  # same name twice: first path wins
    except OSError:
        pass
    return {
        "name": peer_name,
        "description": "Hermes Agent (a2a-switchboard plugin)",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "skills": [by_id[k] for k in sorted(by_id)],
    }


def _maybe_start(ctx: Any, cfg: dict[str, Any]) -> None:
    _retire_previous()  # a reload: the old copy's channels go before ours open (no-op on a first load)
    if cfg.get("gateway_only", True) and not _wait_for_gateway():
        logger.info("a2a-switchboard: gateway_only=true, non-gateway process — skipping")
        return
    if _runtime._started:
        return
    _runtime._started = True
    setattr(sys, _LIVE_ATTR, _runtime)
    status = _runtime.start(cfg)
    logger.info("a2a-switchboard: %s", status)


def _gw_boards(cfg: dict[str, Any]) -> list[tuple]:
    """Boards whose directory becomes gw/* entries. Per board: expose_peers: false keeps it
    out; peers_allow: [glob, ...] limits which of its peers appear (default: all)."""
    boards = []
    for g in _gateways(cfg):
        if not (isinstance(g, dict) and g.get("name") and g.get("url")) or g.get("expose_peers") is False:
            continue
        allow = g.get("peers_allow") or []
        boards.append((str(g["name"]).strip(), str(g["url"]).strip(),
                       {"allow": [allow] if isinstance(allow, str) else list(allow)}))
    return boards


def _register_gw_peers(ctx: Any, cfg: dict[str, Any]) -> Any:
    """Expose directory peers as gw/<name> in the a2a toolset. Runs in every process
    (not gateway_only): calls use the caller tokens the gateway process persisted."""
    try:
        from .gw_peers import GwPeers
    except Exception as exc:  # older Hermes without NoRedirectHandler etc.
        logger.warning("a2a-switchboard: gw/* peers disabled: %s", exc)
        return None
    gw = GwPeers(_gw_boards(cfg), _peer_name(cfg), hide_unhealthy=cfg.get("hide_unhealthy") is True)

    def _on_pre_tool_call(tool_name: str = "", **_: Any) -> None:
        if str(tool_name).startswith("a2a_"):
            gw.patch()

    def _on_session_start(**_: Any) -> None:
        gw.patch()

    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("on_session_start", _on_session_start)
    return gw


_USAGE = "Usage: /switchboard [refresh|register [board]|peers|deregister [board]|reload|metrics]"


def _switchboard_command(gw: Any, cfg: dict[str, Any], ctx: Any = None) -> Any:
    """/switchboard: status · refresh: refetch the peer directory · register: re-run
    registration now (clears a 403/409 halt) · peers: gw/* peers with health ·
    reload: re-read settings and tokens without a restart (needs ctx)."""
    current = {"cfg": cfg}  # replaced by /switchboard reload

    def handler(raw_args: str = "") -> str:
        args = (raw_args or "").split()
        sub = args[0].lower() if args else ""
        cfg = current["cfg"]
        peer_name = _peer_name(cfg)
        why_idle = ("gateway_only=true" if cfg.get("gateway_only", True)
                    else "startup has not run here yet")
        if sub == "metrics" and len(args) == 1:
            if not _metrics().enabled:
                return "Metrics are off. Set metrics: true in the plugin settings, then /switchboard reload."
            return "\n".join(_metrics().lines())
        if sub == "reload" and len(args) == 1:
            if ctx is None:
                return "Reload is not available here."
            cfg = current["cfg"] = _settings(ctx)
            _metrics().enable(cfg.get("metrics") is True)
            lines = ["Settings reloaded."]
            if gw is not None:
                gw.configure(_gw_boards(cfg), _peer_name(cfg), hide_unhealthy=cfg.get("hide_unhealthy") is True)
                lines.append(f"  gw peers: {len(gw._boards)} board(s) exposed; directory refetched on next use")
            if _runtime._started:
                lines += [f"  {ln}" for ln in (_runtime.reload(cfg) or ["no boards configured"])]
            else:
                lines.append(f"  boards: registration not running in this process ({why_idle})")
            return "\n".join(lines)
        if sub == "refresh":
            if gw is None:
                return "gw/* peers are disabled on this Hermes (see log)."
            gw.refresh()
            return "\n".join(["Peer directory refreshed.", *gw.status_lines()])
        if sub == "peers":
            if gw is None:
                return "gw/* peers are disabled on this Hermes (see log)."
            return "\n".join(gw.peer_lines())
        if sub == "register" and len(args) <= 2:
            if not _runtime._started:
                return (f"Registration does not run in this process ({why_idle}). "
                        "Run /switchboard register from a gateway chat, or `hermes gateway restart`.")
            board = args[1] if len(args) == 2 else ""
            lines = _runtime.register_now(board)
            if not lines:
                return f"No board named {board!r}." if board else "No boards yet (startup still running?)."
            return "\n".join(["Registration re-run:", *(f"  {ln}" for ln in lines)])
        if sub == "deregister" and len(args) <= 2:
            if not _runtime._started:
                return (f"Registration does not run in this process ({why_idle}). "
                        "Run /switchboard deregister from a gateway chat.")
            board = args[1] if len(args) == 2 else ""
            lines = _runtime.deregister(board)
            if not lines:
                return f"No board named {board!r}." if board else "No boards yet (startup still running?)."
            return "\n".join(["Deregistered:", *(f"  {ln}" for ln in lines),
                              f"Rejoin with /switchboard register {board}".rstrip()
                              + " (a gateway restart rejoins too)."])
        if sub or len(args) > 1:
            return _USAGE
        lines = [f"a2a-switchboard: peer {peer_name!r}"]
        if _runtime._started:
            lines += ["boards:", *(_runtime.status_lines() or ["  (startup still running)"])]
        else:
            lines.append(f"boards: registration not running in this process ({why_idle})")
        if gw is not None:
            lines += gw.status_lines()
        return "\n".join(lines)

    return handler


def register(ctx) -> None:
    """PluginManager entry point."""
    cfg = _settings(ctx)
    metrics = _metrics()
    metrics.enable(cfg.get("metrics") is True)
    atexit.register(metrics.log_summary, "process exit")  # a gateway restart without plugin shutdown
    if not cfg.get("gateways"):
        logger.info("a2a-switchboard: no settings.gateways configured — inactive")
        # Stopping joins channel threads: never on the plugin-discovery thread.
        threading.Thread(target=_retire_previous, name="a2a-switchboard-retire", daemon=True).start()
        return
    gw = _register_gw_peers(ctx, cfg)
    ctx.register_command("switchboard", _switchboard_command(gw, cfg, ctx),
                         description="Switchboard status; refresh = refetch peer directory; "
                                     "register [board] = re-run registration now (clears a halt); "
                                     "peers = gw/* peers with health; "
                                     "deregister [board] = leave a board; "
                                     "reload = apply changed settings/tokens without a restart; "
                                     "metrics = a2a call counts and latency (metrics: true)",
                         args_hint="[refresh|register [board]|peers|deregister [board]|reload|metrics]")
    # Defer to a worker thread: register() runs inside plugin discovery and
    # must never block process startup on network I/O.
    threading.Thread(
        target=_maybe_start, args=(ctx, cfg), name="a2a-switchboard-start", daemon=True
    ).start()


def shutdown() -> None:
    """Best-effort teardown (exported for hosts that call it)."""
    _runtime.stop()
    if getattr(sys, _LIVE_ATTR, None) is _runtime:
        delattr(sys, _LIVE_ATTR)
