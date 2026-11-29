"""Health and status features (PLAN.md phase 2). Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import base64
import json
import unittest

from test_gw_peers import gw_peers, pkg, switchboard_client
from test_phase1 import _Server, channel_client

DIRECTORY = {"peers": [
    {"name": "up", "url": "/peer/up/", "healthy": True, "channel": True, "skills": ["a", "b"]},
    {"name": "down", "url": "/peer/down/", "healthy": False, "channel": False},
    {"name": "old", "url": "/peer/old/"},  # older board: no health fields
]}


class DirectoryHealthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.board = _Server(lambda h: (200, json.dumps(DIRECTORY).encode()))
        switchboard_client.store_caller_token("hb", cls.board.url, "me", "ct_hb")
        cls.prefix = f"gw/127.0.0.1-{cls.board.srv.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.board.close()

    def test_unhealthy_listed_and_marked(self):
        gw = gw_peers.GwPeers([("hb", self.board.url)], "me")
        self.assertEqual(set(gw.peers()), {self.prefix + n for n in ("up", "down", "old")})
        status = "\n".join(gw.status_lines())
        self.assertIn(f"{self.prefix}down  UNHEALTHY", status)
        self.assertNotIn("old  UNHEALTHY", status)
        lines = "\n".join(gw.peer_lines())
        self.assertIn(f"{self.prefix}up  healthy · channel · a, b", lines)
        self.assertIn(f"{self.prefix}down  UNHEALTHY · direct", lines)
        self.assertIn(f"{self.prefix}old  healthy · direct", lines)

    def test_hide_unhealthy(self):
        gw = gw_peers.GwPeers([("hb", self.board.url)], "me", hide_unhealthy=True)
        self.assertEqual(set(gw.peers()), {self.prefix + "up", self.prefix + "old"})
        self.assertIn("UNHEALTHY (hidden from a2a tools)", "\n".join(gw.peer_lines()))

    def test_peers_command(self):
        gw = gw_peers.GwPeers([("hb", self.board.url)], "me")
        cmd = pkg._switchboard_command(gw, {"peer_name": "me"})
        self.assertIn(self.prefix + "up", cmd("peers"))
        self.assertIn("No gw/* peers", pkg._switchboard_command(gw_peers.GwPeers([], "me"), {})("peers"))


class GatewayDetectTest(unittest.TestCase):
    def test_waits_for_late_gateway_marker(self):
        import os
        import threading
        os.environ.pop("_HERMES_GATEWAY", None)
        self.assertFalse(pkg._wait_for_gateway(timeout=0.05, step=0.01))  # plain process: gives up
        self.addCleanup(os.environ.pop, "_HERMES_GATEWAY", None)
        threading.Timer(0.1, os.environ.__setitem__, ("_HERMES_GATEWAY", "1")).start()
        self.assertTrue(pkg._wait_for_gateway(timeout=5, step=0.01))  # gateway.run imported later


class ChannelStatusTest(unittest.TestCase):
    def _chan(self, port):
        chan = channel_client.ChannelClient(board_url="http://board.lan:9920", peer_name="p1",
                                            token="ct_x", local_port=port)  # noqa: S106 - fixture
        chan._post_response = lambda *a: True
        return chan

    @staticmethod
    def _envelope(path="/"):
        return json.dumps({"id": 1, "method": "POST", "path": path, "headers": {},
                           "body_b64": base64.b64encode(b"{}").decode()})

    def test_counts_and_ping(self):
        codes = iter([200, 500])
        local = _Server(lambda h: (next(codes), b"{}"))
        self.addCleanup(local.close)
        chan = self._chan(local.srv.server_port)
        self.assertEqual(chan.status_text(), "stopped · no ping yet · requests 0 ok / 0 failed")
        chan._handle_event("ping", "")
        chan._handle_request(self._envelope())
        chan._handle_request(self._envelope())
        text = chan.status_text()
        self.assertIn("last ping 0s ago", text)
        self.assertIn("requests 1 ok / 1 failed", text)

    def test_failed_post_and_forward_counted_with_error(self):
        chan = self._chan(1)  # nothing listens on port 1
        with self.assertLogs(channel_client.logger, "ERROR"):
            chan._handle_request(self._envelope())
        text = chan.status_text()
        self.assertIn("0 ok / 1 failed", text)
        self.assertIn("last error: local forward failed", text)


if __name__ == "__main__":
    unittest.main()
