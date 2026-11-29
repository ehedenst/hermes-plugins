"""Regression tests for TODO.md B1-B6. Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import importlib
import json
import os
import shutil
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from test_gw_peers import HOME, pkg, switchboard_client  # loads the plugin with HERMES_HOME=HOME

channel_client = importlib.import_module("a2a_sb_test.channel_client")
sc = switchboard_client
LOCAL_PORT = 9911


class _Server:
    """Stdlib HTTP server on a free loopback port; `reply(handler)` -> (code, body bytes)."""

    def __init__(self, reply):
        self.seen: list[tuple[str, str, dict, bytes]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 - base signature
                pass

            def _any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.seen.append((self.command, self.path, dict(self.headers), body))
                code, out = reply(self)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = do_PATCH = _any

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class RegisterPostTest(unittest.TestCase):  # B1
    def test_url_always_sent_and_plain_text_error_logged(self):
        board = _Server(lambda h: (422, b"url: scheme must be http or https"))
        self.addCleanup(board.close)
        c = sc.GatewayClient(board_name="b1", url=board.url, token="agw_b1",  # noqa: S106 - fixture
                             peer_name="p1", local_port=LOCAL_PORT)  # no public_url
        with self.assertLogs(sc.logger, "WARNING") as logs:
            self.assertFalse(c.register(force=True))
        method, _, _, body = board.seen[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(json.loads(body)["url"], f"http://127.0.0.1:{LOCAL_PORT}/")
        self.assertIn("url: scheme must be http or https", "\n".join(logs.output))

    def test_public_url_wins_and_token_minted(self):
        board = _Server(lambda h: (200, b'{"state": "accepted", "caller_token": "ct_b1"}'))
        self.addCleanup(board.close)
        c = sc.GatewayClient(board_name="b1ok", url=board.url, token="agw_b1",  # noqa: S106 - fixture
                             peer_name="p1", public_url="http://hermes.lan:9900/")
        self.assertTrue(c.register(force=True))
        self.assertEqual(json.loads(board.seen[-1][3])["url"], "http://hermes.lan:9900/")
        self.assertEqual(c.caller_token(), "ct_b1")


class AgentCardTest(unittest.TestCase):  # B2, B3
    def setUp(self):
        self.skills = Path(HOME.name) / "skills"
        self.addCleanup(shutil.rmtree, self.skills, True)
        self._skill("devops/docker-ops", "---\nname: docker-ops\ndescription: x\n---\nbody")
        self._skill("creative/poem", "no frontmatter")
        self._skill(".hidden/secret", "---\nname: secret\n---")
        self._skill("_drafts/wip", "---\nname: wip\n---")

    def _skill(self, rel, text):
        d = self.skills / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(text, encoding="utf-8")

    def test_card_lists_skills_not_categories(self):
        card = pkg._agent_card("p1")
        self.assertEqual(card["skills"], [
            {"id": "docker-ops", "name": "docker-ops", "description": "x", "tags": ["devops"]},
            {"id": "poem", "name": "poem", "description": "", "tags": ["creative"]},
        ])
        self.assertEqual(card["name"], "p1")

    def test_skill_description_quoted_folded_and_clipped(self):
        self._skill("misc/quoted", '---\nname: quoted\ndescription: "Read Reddit: subs."\n---\n')
        self._skill("misc/folded", "---\nname: folded\ndescription: >\n  line one\n  line two\n---\n")
        self._skill("misc/long", "---\nname: long\ndescription: " + "word " * 200 + "\n---\n")
        skills = {s["id"]: s for s in pkg._agent_card("p1")["skills"]}
        self.assertEqual(skills["quoted"]["description"], "Read Reddit: subs.")
        self.assertEqual(skills["folded"]["description"], "line one line two")
        self.assertLessEqual(len(skills["long"]["description"]), pkg._SKILL_DESC_LIMIT)
        self.assertTrue(skills["long"]["description"].endswith("..."))

    def test_card_rebuilt_every_beat(self):
        sc.store_caller_token("b3", "http://board.lan:9920", "p1", "ct_b3")
        c = sc.GatewayClient(board_name="b3", url="http://board.lan:9920", token="agw_b3",  # noqa: S106
                             peer_name="p1", card=lambda: pkg._agent_card("p1"))
        bodies = []
        c._request = lambda method, path, body, bearer: (bodies.append((method, body)), (200, {}))[1]
        self.assertTrue(c.register(force=True))
        self._skill("devops/new-skill", "---\nname: new-skill\n---")
        self.assertTrue(c.register(force=True))
        self.assertEqual([m for m, _ in bodies], ["PATCH", "PATCH"])
        self.assertNotIn("new-skill", [s["id"] for s in bodies[0][1]["card"]["skills"]])
        self.assertIn("new-skill", [s["id"] for s in bodies[1][1]["card"]["skills"]])

    def test_broken_card_does_not_stop_heartbeat(self):
        def boom():
            raise RuntimeError("bad card")
        sc.store_caller_token("b3x", "http://board.lan:9920", "p1", "ct_b3x")
        c = sc.GatewayClient(board_name="b3x", url="http://board.lan:9920", token="agw_x",  # noqa: S106
                             peer_name="p1", card=boom)
        bodies = []
        c._request = lambda method, path, body, bearer: (bodies.append(body), (200, {}))[1]
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertTrue(c.register(force=True))
        self.assertNotIn("card", bodies[0])


class TokenStoreTest(unittest.TestCase):  # B4, B5
    def test_keyed_by_board_origin_and_peer(self):
        sc.store_caller_token("fleet4", "http://board.lan:9920", "p1", "ct_a")
        self.assertEqual(sc.load_caller_token("fleet4", "HTTP://Board.LAN:9920/", "p1"), "ct_a")
        self.assertEqual(sc.load_caller_token("fleet4", "http://other.lan:9920", "p1"), "")
        self.assertEqual(sc.load_caller_token("fleet4", "http://board.lan:9921", "p1"), "")
        self.assertEqual(sc.load_caller_token("fleet4", "http://board.lan:9920", "p2"), "")
        sc.clear_caller_token("fleet4", "http://board.lan:9920", "p1")
        self.assertEqual(sc.load_caller_token("fleet4", "http://board.lan:9920", "p1"), "")

    def test_legacy_alias_key_migrated_once(self):
        with sc._locked_store() as path:
            data = sc._read_store(path)
            data["legacy4"] = "ct_old"
            sc._write_store(path, data)
        self.assertEqual(sc.load_caller_token("legacy4", "http://board.lan:9920", "p1"), "ct_old")
        data = sc._read_store(sc._token_store_path())
        self.assertNotIn("legacy4", data)
        self.assertEqual(data[sc.token_key("legacy4", "http://board.lan:9920", "p1")], "ct_old")

    def test_file_mode_and_concurrent_writers(self):
        threads = [threading.Thread(target=sc.store_caller_token,
                                    args=(f"c{i}", "http://board.lan:9920", "p1", f"ct_{i}"))
                   for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        path = sc._token_store_path()
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        for i in range(20):
            self.assertEqual(sc.load_caller_token(f"c{i}", "http://board.lan:9920", "p1"), f"ct_{i}")
        self.assertEqual([p.name for p in path.parent.glob("*.tmp")], [])


class EnvelopePathTest(unittest.TestCase):  # B6
    def test_only_local_paths_delivered(self):
        local = _Server(lambda h: (200, b'{"ok": true}'))
        self.addCleanup(local.close)
        chan = channel_client.ChannelClient(board_url="http://board.lan:9920", peer_name="p1",
                                            token="ct_x", local_port=local.srv.server_port,  # noqa: S106
                                            local_auth_token="up_tok")  # noqa: S106 - fixture
        for bad in ("@evil.lan/x", "//evil.lan/x", "x", ":1@evil.lan/", None):
            with self.assertLogs(channel_client.logger, "WARNING"):
                status, _, _ = chan._forward_local("POST", bad, "", {}, b"{}")
            self.assertEqual(status, 400, bad)
        self.assertEqual(local.seen, [])
        status, _, body = chan._forward_local("POST", "/a2a", "x=1", {"Authorization": "Bearer board"}, b"{}")
        self.assertEqual((status, body), (200, b'{"ok": true}'))
        self.assertEqual(local.seen[-1][1], "/a2a?x=1")
        self.assertEqual(local.seen[-1][2]["Authorization"], "Bearer up_tok")


if __name__ == "__main__":
    unittest.main()
