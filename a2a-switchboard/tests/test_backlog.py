"""Backlog S features: per-board peer filters, board check + hints, /switchboard deregister.
Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import json
import unittest

from test_gw_peers import gw_peers, pkg, switchboard_client
from test_phase1 import _Server

sc = switchboard_client
DIRECTORY = {"name": "a2a-switchboard", "version": "0.7.3", "peers": [
    {"name": "gateway", "url": "/peer/gateway/"},
    {"name": "up", "url": "/peer/up/"},
    {"name": "old", "url": "/peer/old/"},
    {"name": "other", "url": "/peer/other/"},
]}


class _Ctx:
    def register_hook(self, *a):
        pass


class PeerFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.board = _Server(lambda h: (200, json.dumps(DIRECTORY).encode()))
        sc.store_caller_token("pf", cls.board.url, "me", "ct_pf")
        cls.prefix = f"gw/127.0.0.1-{cls.board.srv.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.board.close()

    def _cfg(self, **board):
        return {"peer_name": "me", "gateways": [{"name": "pf", "url": self.board.url, **board}]}

    def test_peers_allow_globs(self):
        gw = pkg._register_gw_peers(_Ctx(), self._cfg(peers_allow=["up", "o*"]))
        self.assertEqual(set(gw.peers()), {self.prefix + "up", self.prefix + "old", self.prefix + "other"})
        gw = pkg._register_gw_peers(_Ctx(), self._cfg(peers_allow="up"))  # a single string works too
        self.assertEqual(set(gw.peers()), {self.prefix + "up"})

    def test_default_exposes_all_and_expose_false_hides_board(self):
        gw = pkg._register_gw_peers(_Ctx(), self._cfg())
        self.assertEqual(len(gw.peers()), 4)
        gw = pkg._register_gw_peers(_Ctx(), self._cfg(expose_peers=False))
        self.assertEqual(gw.peers(), {})
        self.assertEqual(gw._boards, [])

    def test_two_tuple_boards_still_accepted(self):
        self.assertEqual(len(gw_peers.GwPeers([("pf", self.board.url)], "me").peers()), 4)


class BoardCheckTest(unittest.TestCase):
    def _client(self, url):
        return sc.GatewayClient(board_name="bc", url=url, token="agw_bc", peer_name="p1")  # noqa: S106

    def test_switchboard_found(self):
        board = _Server(lambda h: (200, json.dumps(DIRECTORY).encode()))
        self.addCleanup(board.close)
        c = self._client(board.url)
        self.assertTrue(c.check())
        self.assertEqual(c.board_info, "a2a-switchboard 0.7.3")
        self.assertNotIn("Authorization", board.seen[-1][2])  # the check sends no token

    def test_wrong_service_404_and_unreachable(self):
        other = _Server(lambda h: (200, b'{"name": "some-api"}'))
        self.addCleanup(other.close)
        missing = _Server(lambda h: (404, b"nope"))
        self.addCleanup(missing.close)
        for url, expect in ((other.url, "not an a2a-switchboard"), (missing.url, "HTTP 404"),
                            ("http://127.0.0.1:1", "unreachable")):
            c = self._client(url)
            with self.assertLogs(sc.logger, "WARNING"):
                self.assertFalse(c.check())
            self.assertIn(expect, c.board_info)


class HintTest(unittest.TestCase):
    def _client(self, name, caller=None):
        if caller:
            sc.store_caller_token(name, "http://board.lan:9920", "p1", caller)
        return sc.GatewayClient(board_name=name, url="http://board.lan:9920", token="agw_h",  # noqa: S106
                                peer_name="p1")

    def test_post_401_and_pending(self):
        c = self._client("h1")
        c._request = lambda *a: (401, {"detail": "invalid or missing gateway token"})
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertFalse(c.register(force=True))
        self.assertIn("A2A_SWITCHBOARD_TOKENS", c.problem)
        c._request = lambda *a: (201, {"state": "pending", "caller_token": "ct_h1"})
        self.assertFalse(c.register(force=True))
        self.assertIn("an admin must accept", c.problem)
        c._request = lambda *a: (200, {"state": "accepted"})  # PATCH once accepted
        self.assertTrue(c.register(force=True))
        self.assertEqual(c.problem, "")

    def test_patch_422_does_not_remint(self):
        c = self._client("h2", caller="ct_h2")
        calls = []
        c._request = lambda method, *a: (calls.append(method), (422, {"detail": "url: bad scheme"}))[1]
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertFalse(c.register(force=True))
        self.assertEqual(calls, ["PATCH"])
        self.assertEqual(c.caller_token(), "ct_h2")
        self.assertIn("url: bad scheme", c.problem)

    def test_halt_hint(self):
        c = self._client("h3", caller="ct_h3")
        c._request = lambda *a: (409, {"detail": "peer registered by another identity"})
        with self.assertLogs(sc.logger, "ERROR"):
            c.register(force=True)
        self.assertIn("change peer_name", c.problem)


class DeregisterTest(unittest.TestCase):
    def _client(self, name):
        sc.store_caller_token(name, "http://board.lan:9920", "me", f"ct_{name}")
        return sc.GatewayClient(board_name=name, url="http://board.lan:9920", token="agw_d",  # noqa: S106
                                peer_name="me")

    def test_deregister_then_rejoin(self):
        c = self._client("d1")
        calls = []
        c._request = lambda method, path, body, bearer: (calls.append((method, path, bearer)),
                                                        (200, {"status": "deregistered"}))[1]
        self.assertEqual(c.deregister(), "deregistered")
        self.assertEqual(calls[-1], ("DELETE", "/register?name=me", "ct_d1"))
        self.assertEqual(c.caller_token(), "")
        self.assertEqual(c.halted, sc.DEREGISTERED)
        self.assertFalse(c.register())  # heartbeat stays quiet
        self.assertEqual(len(calls), 1)
        c._request = lambda *a: (201, {"state": "accepted", "caller_token": "ct_new"})
        self.assertTrue(c.register(force=True))  # /switchboard register rejoins
        self.assertEqual(c.halted, "")

    def test_unreachable_keeps_token(self):
        c = self._client("d2")
        c._request = lambda *a: (0, {})
        self.assertIn("still registered", c.deregister())
        self.assertEqual(c.caller_token(), "ct_d2")
        self.assertEqual(c.halted, "")

    def test_runtime_and_command(self):
        class Chan:
            is_running = True
            _token = "ct_d3"

            def stop(self):
                self.is_running = False

            def status_text(self):
                return "stopped"

        c = self._client("d3")
        c._request = lambda *a: (200, {})
        rt = pkg._Runtime()
        chan = Chan()
        rt._clients, rt._channels = [c], {"d3": chan}
        self.assertEqual(rt.deregister("nope"), [])
        self.assertEqual(rt.deregister("d3"), ["d3: deregistered"])
        self.assertFalse(chan.is_running)
        self.assertNotIn("d3", rt._channels)
        self.assertIn("DEREGISTERED", rt.status_lines()[0])
        cmd = pkg._switchboard_command(None, {"peer_name": "me"})
        self.assertIn("does not run in this process", cmd("deregister"))  # module runtime not started here
        self.assertEqual(cmd("deregister a b"), pkg._USAGE)
        self.assertIn("does not run in this process", cmd("register fleet"))
        self.assertEqual(cmd("register a b"), pkg._USAGE)
        self.assertEqual(cmd("status extra"), pkg._USAGE)


if __name__ == "__main__":
    unittest.main()
