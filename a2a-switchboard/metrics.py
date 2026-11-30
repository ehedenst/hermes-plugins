"""Opt-in, in-memory a2a traffic metrics for /switchboard metrics (settings: metrics: true).

Outgoing: one entry per gw/* peer this agent calls (SendMessage POSTs through the board).
Incoming: one entry per board for requests delivered over the reverse channel; the board
does not tell the receiver who called, so there is no per-caller split.
Counts, outcomes and durations only — never message content. Lost on restart; the
summary is written to the log when the plugin stops or the process exits.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter, deque
from typing import Optional

logger = logging.getLogger(__name__)

_SAMPLES = 200  # durations kept per peer/board for the percentiles


class _Entry:
    __slots__ = ("calls", "ok", "outcomes", "durations", "last")

    def __init__(self) -> None:
        self.calls = 0
        self.ok = 0
        self.outcomes: Counter[str] = Counter()  # failure outcome -> count
        self.durations: deque[float] = deque(maxlen=_SAMPLES)
        self.last = 0.0  # wall clock of the last call


def _pct(sorted_values: list[float], q: float) -> float:
    return sorted_values[min(len(sorted_values) - 1, int(q * len(sorted_values)))]


def _secs(value: float) -> str:
    return f"{value * 1000:.0f}ms" if value < 1 else f"{value:.1f}s"


def _ago(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    return f"{seconds / 3600:.1f}h ago"


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.enabled = False
        self._since: Optional[float] = None
        self._data: dict[str, dict[str, _Entry]] = {"outgoing": {}, "incoming": {}}
        self._logged = True  # nothing new to write to the log yet

    def enable(self, on: bool) -> None:
        with self._lock:
            if on and self._since is None:
                self._since = time.time()
            self.enabled = on

    def record(self, direction: str, key: str, ok: bool, outcome: str, seconds: float) -> None:
        """direction: outgoing | incoming. outcome names a failure ("HTTP 502", "timeout")."""
        if not self.enabled:
            return
        with self._lock:
            e = self._data[direction].setdefault(key, _Entry())
            e.calls += 1
            e.ok += int(ok)
            if not ok:
                e.outcomes[outcome or "error"] += 1
            e.durations.append(seconds)
            e.last = time.time()
            self._logged = False

    def lines(self) -> list[str]:
        now = time.time()
        with self._lock:
            since = self._since
            snap = {d: {k: (e.calls, e.ok, dict(e.outcomes), sorted(e.durations), e.last)
                        for k, e in entries.items()} for d, entries in self._data.items()}
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)) if since else "—"
        out = [f"a2a-switchboard metrics since {start} (in memory; reset on restart)"]
        titles = {"outgoing": ("outgoing (this agent → gw peers)", "calls"),
                  "incoming": ("incoming (peers → this agent, per board; the board does not name callers)",
                               "requests")}
        for direction, (title, noun) in titles.items():
            out.append(f"{title}:")
            rows = snap[direction]
            if not rows:
                out.append("  (none yet)")
            for key in sorted(rows):
                calls, ok, outcomes, durs, last = rows[key]
                parts = [f"{calls} {noun}", f"{ok} ok"]
                parts += [f"{n} {what}" for what, n in sorted(outcomes.items(), key=lambda kv: (-kv[1], kv[0]))]
                if durs:
                    parts.append(f"p50 {_secs(_pct(durs, 0.5))} · p95 {_secs(_pct(durs, 0.95))} · max {_secs(durs[-1])}")
                parts.append(f"last {_ago(now - last)}")
                out.append(f"  {key}  " + " · ".join(parts))
        return out

    def log_summary(self, reason: str) -> None:
        """Write the summary to the log once per batch of new data (stop, reload, exit)."""
        with self._lock:
            if not self.enabled or self._logged:
                return
            self._logged = True
        logger.info("a2a-switchboard: metrics at %s:\n%s", reason, "\n".join(self.lines()))


METRICS = Metrics()
