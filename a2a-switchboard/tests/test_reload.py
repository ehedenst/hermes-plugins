"""/switchboard reload: settings and tokens applied without a restart.
Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import json
import os
import sys
import types
import unittest
from unittest import mock

from test_gw_peers import gw_peers, pkg
from test_phase1 import _Server


def _board_reply(h):
    if h.command == "GET":
        return 200, json.dumps({"name": "a2a-switchboard", "version": "0.7.3", "peers": []}).encode()
    if h.command == "POST":
        return 201, b'{"state": "accepted", "caller_token": "ct_minted"}'
    return 200, b'{"state": "accepted"}'


class Chan:
    def __init__(self, **kw):
        self._token, self.kw, self.is_running = kw["token"], kw, False

    def start(self):
        self.is_running = True

    def stop(self):
        self.is_running = False

    def status_text(self):
        return "on"


class _Ctx:
    def __init__(self, settings):
        self.settings = settings

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, *a):
        pass


class RuntimeReloadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.board = _Server(_board_reply)
        env = mock.patch.dict(os.environ, {"A2A_SWITCHBOARD_TOKENS": "name=r1:token=agw_r1;name=r2:token=agw_r2"})
        env.start()
        cls.addClassCleanup(env.stop)
        cls.addClassCleanup(cls.board.close)

    def _cfg(self, **over):
        cfg = {"peer_name": "me", "gateways": [{"name": "r1", "url": self.board.url},
                                               {"name": "r2", "url": self.board.url}]}
        cfg.update(over)
        return cfg

    def _runtime(self, cfg):
        rt = pkg._Runtime()
        rt._channel_cls = Chan
        self.assertEqual(rt.start(cfg), "channels on: r1, r2")
        self.addCleanup(rt.stop)
        return rt

    def test_unchanged_boards_untouched(self):
        rt = self._runtime(self._cfg())
        clients, channels = list(rt._clients), dict(rt._channels)
        requests = len(self.board.seen)
        self.assertEqual(rt.reload(self._cfg()), ["r1: unchanged", "r2: unchanged"])
        self.assertEqual(rt._clients, clients)
        self.assertEqual(rt._channels, channels)
        self.assertTrue(all(c.is_running for c in channels.values()))
        self.assertEqual(len(self.board.seen), requests)  # no network for unchanged boards

    def test_changed_added_removed_and_globals(self):
        rt = self._runtime(self._cfg())
        old_r1, old_r2 = rt._channels["r1"], rt._channels["r2"]
        cfg = self._cfg(heartbeat_sec=120, gateways=[
            {"name": "r1", "url": self.board.url, "public_url": "http://hermes.lan:9900/"},
            {"name": "r3", "url": self.board.url},  # no token for r3
        ])
        lines = rt.reload(cfg)
        self.assertIn("r2: removed (its entry stays on the board; /switchboard deregister before removing "
                      "to leave it)", lines)
        self.assertIn("r1: reconfigured — registered, reverse channel on", lines)
        self.assertIn("r3: no token (add name=r3:token=… to A2A_SWITCHBOARD_TOKENS)", lines)
        self.assertFalse(old_r1.is_running)
        self.assertFalse(old_r2.is_running)
        self.assertEqual(set(rt._channels), {"r1"})
        self.assertTrue(rt._channels["r1"].is_running)
        self.assertEqual([c.board_name for c in rt._clients], ["r1"])
        self.assertEqual(rt._clients[0].public_url, "http://hermes.lan:9900/")
        self.assertEqual(rt._interval, 120)

    def test_token_and_peer_name_changes(self):
        rt = self._runtime(self._cfg())
        with mock.patch.dict(os.environ, {"A2A_SWITCHBOARD_TOKENS": "name=r1:token=agw_new;name=r2:token=agw_r2"}):
            lines = rt.reload(self._cfg())
        self.assertEqual(lines[0].split(" — ")[0], "r1: reconfigured")
        self.assertEqual(lines[1], "r2: unchanged")
        lines = rt.reload(self._cfg(peer_name="me2"))
        self.assertIn("peer_name changed (me → me2): the old entries stay on their boards until removed there",
                      lines)
        self.assertEqual({c.peer_name for c in rt._clients}, {"me2"})

    def test_all_boards_removed(self):
        rt = self._runtime(self._cfg())
        lines = rt.reload(self._cfg(gateways=[]))
        self.assertEqual(len(lines), 2)
        self.assertEqual(rt._clients, [])
        self.assertEqual(rt._channels, {})


class CommandReloadTest(unittest.TestCase):
    def test_reload_reconfigures_gw_peers_and_status(self):
        old = {"peer_name": "me", "gateways": [{"name": "fleet", "url": "http://board.lan:9920"}]}
        new = {"peer_name": "me2", "hide_unhealthy": True,
               "gateways": [{"name": "fleet", "url": "http://board.lan:9920", "expose_peers": False},
                            {"name": "dev", "url": "http://localhost:9920", "peers_allow": "vs*"}]}
        gw = gw_peers.GwPeers(pkg._gw_boards(old), "me")
        cmd = pkg._switchboard_command(gw, old, _Ctx(new))
        self.assertIn("peer 'me'", cmd(""))
        out = cmd("reload")
        self.assertIn("gw peers: 1 board(s) exposed", out)
        self.assertIn("registration not running in this process", out)  # module runtime not started here
        self.assertEqual(gw._boards, [("dev", "http://localhost:9920")])
        self.assertEqual(gw._allow, {"dev": ["vs*"]})
        self.assertTrue(gw._hide_unhealthy)
        self.assertIn("peer 'me2'", cmd(""))
        self.assertEqual(cmd("reload now"), pkg._USAGE)
        self.assertEqual(pkg._switchboard_command(gw, old)("reload"), "Reload is not available here.")


class EnvTest(unittest.TestCase):
    def _dotenv(self, value):
        fake = types.ModuleType("hermes_cli.config")
        fake.get_env_value_prefer_dotenv = lambda key: value
        return mock.patch.dict(sys.modules, {"hermes_cli.config": fake})

    def test_unresolved_secret_reference_ignored(self):
        with self._dotenv("op://vault/item/token"), \
                mock.patch.dict(os.environ, {"A2A_SWITCHBOARD_TOKENS": "name=x:token=agw_real"}):
            self.assertEqual(pkg._env("A2A_SWITCHBOARD_TOKENS"), "name=x:token=agw_real")
        with self._dotenv("from-dotenv"):
            self.assertEqual(pkg._env("A2A_SWITCHBOARD_TOKENS"), "from-dotenv")  # an edited .env wins


if __name__ == "__main__":
    unittest.main()
