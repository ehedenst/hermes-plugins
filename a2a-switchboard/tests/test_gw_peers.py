"""Self-check for gw_peers. Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

HOME = tempfile.TemporaryDirectory()  # caller-token store for every test; removed at exit
os.environ["HERMES_HOME"] = HOME.name
PLUGIN = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("a2a_sb_test", PLUGIN / "__init__.py",
                                              submodule_search_locations=[str(PLUGIN)])
assert spec is not None and spec.loader is not None
pkg = importlib.util.module_from_spec(spec)
sys.modules["a2a_sb_test"] = pkg
spec.loader.exec_module(pkg)
gw_peers = importlib.import_module("a2a_sb_test.gw_peers")
switchboard_client = importlib.import_module("a2a_sb_test.switchboard_client")

SEEN: list[tuple[str, str]] = []


class Board(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - base signature
        pass

    def _reply(self, code, body=None, headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if body is not None:
            self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        SEEN.append((self.path, self.headers.get("Authorization", "")))
        if self.path == "/.well-known/agent.json":
            self._reply(200, {"peers": [
                {"name": "gateway", "url": "/peer/gateway/", "skills": []},
                {"name": "alice", "url": "/peer/alice/", "skills": ["code", {"id": "research"}]},
                {"name": "me", "url": "/peer/me/"},
                {"name": "evil", "url": "http://evil.example:9900/"},
                {"name": "..", "url": "/peer/../"},
            ]})
        elif self.path == "/peer/bob/.well-known/agent-card.json":
            self._reply(302, headers=[("Location", "http://127.0.0.1:1/steal")])
        else:
            self._reply(404, {})

    def do_POST(self):
        SEEN.append((self.path, self.headers.get("Authorization", "")))
        self._reply(200, {"ok": True})


class GwPeersTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Board)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.board = f"http://127.0.0.1:{cls.srv.server_port}"
        switchboard_client.store_caller_token("fleet", cls.board, "me", "ct_fleet")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        SEEN.clear()
        self.mod: Any = types.ModuleType("fake_a2a.tools")
        self.mod._TOOLS = {"a2a_call": None}
        self.gwname = f"gw/127.0.0.1-{self.srv.server_port}/"
        self.mod._configured_peers = lambda: {self.gwname + "alice": {"url": "http://explicit/"},
                                              "mine": {"url": "http://x/"}}
        self.mod._rpc_url = lambda base, card: (card or {}).get("url") or base.rstrip("/")
        self.mod._http_json = lambda *a, **k: "orig"
        sys.modules["fake_a2a.tools"] = self.mod
        self.gw = gw_peers.GwPeers([("fleet", self.board + "/"), ("bad", "file:///etc")], "me")
        self.gw.patch()

    def tearDown(self):
        sys.modules.pop("fake_a2a.tools", None)

    def test_merge_and_filtering(self):
        peers = self.mod._configured_peers()
        self.assertEqual(peers[self.gwname + "alice"], {"url": "http://explicit/"})  # explicit wins
        self.assertIn("mine", peers)
        gwp = peers[self.gwname + "gateway"]
        self.assertEqual(gwp["url"], f"{self.board}/peer/gateway/")
        self.assertEqual(gwp["auth"], {"type": "bearer", "token": "ct_fleet"})
        for skipped in ("me", "evil", ".."):
            self.assertNotIn(self.gwname + skipped, peers)
        self.assertFalse(any(k.startswith("gw/") and not k.startswith(self.gwname) for k in peers))
        self.assertEqual(self.gw.peers()[self.gwname + "alice"]["capabilities"], ["code", "research"])
        self.assertEqual(SEEN[0], ("/.well-known/agent.json", "Bearer ct_fleet"))
        self.mod._configured_peers()  # cached: no second directory fetch
        self.assertEqual(len(SEEN), 1)

    def test_rpc_url_pinned(self):
        base = f"{self.board}/peer/alice/"
        self.assertEqual(self.mod._rpc_url(base, {"url": "http://lan.example:9900/"}), base)
        self.assertEqual(self.mod._rpc_url("http://other/", {"url": "http://lan/"}), "http://lan/")

    def test_no_redirects_and_passthrough(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.mod._http_json(f"{self.board}/peer/bob/.well-known/agent-card.json",
                                {"Authorization": "Bearer ct_fleet"}, 5, "GET")
        self.assertEqual(cm.exception.code, 302)
        self.assertEqual(self.mod._http_json("http://other/", {}, 5, "GET"), "orig")

    def test_idempotent(self):
        fn = self.mod._configured_peers
        self.gw.patch()
        self.assertIs(self.mod._configured_peers, fn)


    def test_switchboard_command(self):
        cmd = pkg._switchboard_command(self.gw, {"peer_name": "me"})
        self.assertIn("not fetched yet", cmd(""))
        out = cmd("refresh")
        self.assertIn(self.gwname + "alice", out)
        self.assertIn(self.gwname + "alice", cmd(""))
        self.assertIn("gateway_only", cmd("register"))  # runtime not started in this process
        self.assertEqual(cmd("bogus"), pkg._USAGE)


class HaltTest(unittest.TestCase):
    def test_halt_until_forced(self):
        calls = []
        c = switchboard_client.GatewayClient(board_name="nohome", url="http://127.0.0.1:1",
                                             token="agw_x", peer_name="me")  # noqa: S106 - fixture
        c._request = lambda *a: (calls.append(a[0]), (409, {"detail": "name taken"}))[1]
        self.assertFalse(c.register(force=True))
        self.assertIn("409", c.halted)
        self.assertFalse(c.register())  # heartbeat: halted, no request
        self.assertEqual(len(calls), 1)
        c._request = lambda *a: (calls.append(a[0]), (200, {"state": "accepted"}))[1]
        self.assertTrue(c.register(force=True))  # /switchboard register clears the halt
        self.assertEqual(c.halted, "")


class RuntimeTest(unittest.TestCase):
    def test_register_now_and_status(self):
        class Chan:
            def __init__(self, **kw):
                self._token, self.is_running = kw["token"], False

            def start(self):
                self.is_running = True

            def stop(self):
                self.is_running = False

            def status_text(self):
                return "connected since now"

        client = switchboard_client.GatewayClient(board_name="rt", url="http://127.0.0.1:1",
                                                  token="agw_rt", peer_name="me")  # noqa: S106 - fixture
        client._request = lambda *a: (409, {"detail": "name taken"})
        rt = pkg._Runtime()
        rt._channel_cls, rt._clients = Chan, [client]
        self.assertIn("halted", rt.register_now()[0])
        self.assertIn("HALTED", rt.status_lines()[0])
        client._request = lambda *a: (200, {"state": "accepted"})
        self.assertEqual(rt.register_now(), ["rt: registered, reverse channel on"])
        self.assertEqual(rt.register_now("rt"), ["rt: registered, reverse channel on"])  # one board by name
        self.assertEqual(rt.register_now("nope"), [])
        self.assertIn("registered · channel on", rt.status_lines()[0])
        self.assertIn("    board: unreachable at http://127.0.0.1:1", rt.status_lines()[1])  # check() ran
        self.assertEqual(rt.status_lines()[2], "    channel: connected since now")
        old = rt._channels["rt"]
        switchboard_client.store_caller_token("rt", "http://127.0.0.1:1", "me", "ct_new")  # re-registration minted a new token
        rt.register_now()
        self.assertFalse(old.is_running)
        self.assertEqual(rt._channels["rt"]._token, "ct_new")


if __name__ == "__main__":
    unittest.main()
