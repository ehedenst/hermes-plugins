"""/switchboard metrics: opt-in outgoing (per gw peer) and incoming (per board) counts and latency.
Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import base64
import importlib
import json
import socket
import sys
import types
import unittest
import urllib.error
from typing import Any

from test_gw_peers import gw_peers, pkg, switchboard_client
from test_phase1 import _Server, channel_client

metrics_mod = importlib.import_module("a2a_sb_test.metrics")
METRICS = metrics_mod.METRICS


def _reset():
    METRICS.__init__()


class _MetricsCase(unittest.TestCase):
    def setUp(self):
        _reset()
        METRICS.enable(True)
        self.addCleanup(_reset)


class MetricsUnitTest(_MetricsCase):
    def test_disabled_records_nothing(self):
        _reset()
        METRICS.record("outgoing", "gw/x/a", True, "", 0.1)
        self.assertIn("(none yet)", "\n".join(METRICS.lines()))

    def test_counts_outcomes_and_percentiles(self):
        for i in range(10):
            METRICS.record("outgoing", "gw/b-1/alice", True, "", (i + 1) / 10)
        METRICS.record("outgoing", "gw/b-1/alice", False, "HTTP 502", 2.0)
        METRICS.record("outgoing", "gw/b-1/alice", False, "timeout", 30.0)
        METRICS.record("outgoing", "gw/b-1/alice", False, "timeout", 30.0)
        text = "\n".join(METRICS.lines())
        self.assertIn("gw/b-1/alice  13 calls · 10 ok · 2 timeout · 1 HTTP 502 · p50 700ms · p95 30.0s · max 30.0s",
                      text)
        self.assertIn("incoming (peers → this agent, per board; the board does not name callers):\n  (none yet)",
                      text)

    def test_sample_window_bounded(self):
        for _ in range(metrics_mod._SAMPLES + 50):
            METRICS.record("incoming", "fleet", True, "", 0.5)
        self.assertEqual(len(METRICS._data["incoming"]["fleet"].durations), metrics_mod._SAMPLES)
        self.assertIn(f"{metrics_mod._SAMPLES + 50} requests", "\n".join(METRICS.lines()))

    def test_summary_logged_once_per_batch(self):
        METRICS.record("incoming", "fleet", True, "", 0.5)
        with self.assertLogs(metrics_mod.logger, "INFO") as logs:
            METRICS.log_summary("plugin stop")
        self.assertIn("metrics at plugin stop", logs.output[0])
        self.assertIn("fleet  1 requests", logs.output[0])
        with self.assertNoLogs(metrics_mod.logger, "INFO"):
            METRICS.log_summary("process exit")  # nothing new since
        METRICS.record("incoming", "fleet", True, "", 0.5)
        with self.assertLogs(metrics_mod.logger, "INFO"):
            METRICS.log_summary("process exit")


class OutgoingTest(_MetricsCase):
    @classmethod
    def setUpClass(cls):
        def reply(h):
            if h.command == "GET":
                return 200, b'{"name": "alice"}'
            return {"/peer/alice/": (200, b'{"result": {}}'),
                    "/peer/bob/": (200, b'{"error": {"message": "nope"}}'),
                    "/peer/carol/": (502, b"peer channel closed")}[h.path]
        cls.board = _Server(reply)
        cls.addClassCleanup(cls.board.close)
        switchboard_client.store_caller_token("mo", cls.board.url, "me", "ct_mo")
        cls.prefix = f"gw/127.0.0.1-{cls.board.srv.server_port}/"

    def setUp(self):
        super().setUp()
        self.mod: Any = types.ModuleType("metrics_a2a.tools")
        self.mod._TOOLS = {"a2a_call": None}
        self.mod._configured_peers = lambda: {}
        self.mod._rpc_url = lambda base, card: base
        self.mod._http_json = lambda *a, **k: "orig"
        sys.modules["metrics_a2a.tools"] = self.mod
        self.addCleanup(sys.modules.pop, "metrics_a2a.tools", None)
        gw_peers.GwPeers([("mo", self.board.url)], "me").patch()

    def _post(self, peer):
        return self.mod._http_json(f"{self.board.url}/peer/{peer}/", {}, 5, "POST", b"{}")

    def test_per_peer_outcomes(self):
        self.mod._http_json(f"{self.board.url}/peer/alice/.well-known/agent-card.json", {}, 5, "GET")  # not a call
        self.assertEqual(self._post("alice"), {"result": {}})
        self.assertIn("error", self._post("bob"))  # returned to the tool unchanged
        with self.assertRaises(urllib.error.HTTPError):
            self._post("carol")
        text = "\n".join(METRICS.lines())
        self.assertIn(f"{self.prefix}alice  1 calls · 1 ok · p50", text)
        self.assertIn(f"{self.prefix}bob  1 calls · 0 ok · 1 JSON-RPC error", text)
        self.assertIn(f"{self.prefix}carol  1 calls · 0 ok · 1 HTTP 502", text)

    def test_off_means_no_recording(self):
        METRICS.enable(False)
        self._post("alice")
        self.assertEqual(METRICS._data["outgoing"], {})

    def test_outcome_names(self):
        self.assertEqual(gw_peers._outcome(socket.timeout("timed out")), "timeout")
        self.assertEqual(gw_peers._outcome(urllib.error.URLError(TimeoutError())), "timeout")
        self.assertEqual(gw_peers._outcome(urllib.error.URLError(ConnectionRefusedError())), "unreachable")
        self.assertEqual(gw_peers._outcome(ValueError("bad json")), "error")


class IncomingTest(_MetricsCase):
    def test_per_board(self):
        chan = channel_client.ChannelClient(board_url="http://board.lan:9920", peer_name="me", token="ct_x",  # noqa: S106
                                            board_name="fleet")
        codes = iter([200, 404])
        chan._forward_local = lambda *a: (next(codes), {}, b"{}")
        chan._post_response = lambda *a: True
        env = json.dumps({"id": 1, "method": "POST", "path": "/", "body_b64": base64.b64encode(b"{}").decode()})
        chan._handle_request(env)
        chan._handle_request(env)
        chan._post_response = lambda *a: False
        chan._forward_local = lambda *a: (200, {}, b"{}")
        chan._handle_request(env)
        self.assertIn("fleet  3 requests · 1 ok · 1 HTTP 404 · 1 reply not delivered", "\n".join(METRICS.lines()))
        self.assertIn("requests 1 ok / 2 failed", chan.status_text())


class CommandTest(unittest.TestCase):
    def tearDown(self):
        _reset()

    def test_off_hint_reload_on_and_stop_logs(self):
        class Ctx:
            def get_config(self, key, default=None):
                return {"peer_name": "me", "metrics": True}.get(key, default)

        cmd = pkg._switchboard_command(None, {"peer_name": "me"}, Ctx())
        self.assertIn("Metrics are off", cmd("metrics"))
        cmd("reload")
        self.assertTrue(METRICS.enabled)
        self.assertIn("a2a-switchboard metrics since", cmd("metrics"))
        self.assertEqual(cmd("metrics now"), pkg._USAGE)
        METRICS.record("outgoing", "gw/b-1/alice", True, "", 0.2)
        with self.assertLogs(metrics_mod.logger, "INFO") as logs:
            pkg._Runtime().stop()
        self.assertIn("metrics at plugin stop", logs.output[0])


if __name__ == "__main__":
    unittest.main()
