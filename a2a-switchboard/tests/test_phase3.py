"""Regression tests for TODO.md phase 3 (B7-B12, B15). Run: PYTHONPATH=<hermes-agent checkout> python3 -m unittest discover -s tests"""

import base64
import json
import sys
import threading
import time
import types
import unittest
from typing import Any
from unittest import mock

from test_gw_peers import gw_peers, pkg, switchboard_client
from test_phase1 import _Server, channel_client

sc = switchboard_client


def _chan(port=1):
    return channel_client.ChannelClient(board_url="http://board.lan:9920", peer_name="p1",
                                        token="ct_x", local_port=port)  # noqa: S106 - fixture


def _envelope(req_id=1, secret=None):
    env = {"id": req_id, "method": "POST", "path": "/", "headers": {},
           "body_b64": base64.b64encode(b"{}").decode()}
    if secret:
        env["chan_secret"] = secret
    return json.dumps(env)


class BodyCapTest(unittest.TestCase):  # B7
    def test_oversized_reply_becomes_502(self):
        local = _Server(lambda h: (200, b"x" * 64))
        self.addCleanup(local.close)
        chan = _chan(local.srv.server_port)
        with mock.patch.object(channel_client, "_BODY_CAP", 32), self.assertLogs(channel_client.logger, "ERROR"):
            status, _, body = chan._forward_local("POST", "/", "", {}, b"")
        self.assertEqual(status, 502)
        self.assertIn("32-byte limit", json.loads(body)["error"])
        with mock.patch.object(channel_client, "_BODY_CAP", 64):
            self.assertEqual(chan._forward_local("POST", "/", "", {}, b"")[0], 200)  # at the cap: fine

    def test_oversized_error_body_capped_too(self):
        local = _Server(lambda h: (500, b"e" * 64))
        self.addCleanup(local.close)
        chan = _chan(local.srv.server_port)
        with mock.patch.object(channel_client, "_BODY_CAP", 32), self.assertLogs(channel_client.logger, "ERROR"):
            self.assertEqual(chan._forward_local("POST", "/", "", {}, b"")[0], 502)


class DeliveryPoolTest(unittest.TestCase):  # B8, B9
    def test_bounded_concurrency_and_connection_secret(self):
        chan = _chan()
        self.addCleanup(chan.stop)
        lock, live, peak, posted = threading.Lock(), [0], [0], []
        done = threading.Semaphore(0)

        def forward(*a):
            with lock:
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            time.sleep(0.05)
            with lock:
                live[0] -= 1
            return 200, {}, b"{}"

        def post(req_id, status, headers, body, secret):
            posted.append((req_id, secret))
            done.release()
            return True

        chan._forward_local, chan._post_response = forward, post
        chan._handle_event("hello", "sec_conn")
        with mock.patch.object(channel_client, "_MAX_DELIVERIES", 2), \
                self.assertLogs(channel_client.logger, "WARNING") as logs:
            for i in range(6):
                chan._handle_event("request", _envelope(i, secret="sec_conn" if i else "sec_other"))
            for _ in range(6):
                self.assertTrue(done.acquire(timeout=5))
        self.assertLessEqual(peak[0], 2)
        self.assertEqual({s for _, s in posted}, {"sec_conn"})  # B9: this connection's secret
        self.assertIn("another connection's secret", "\n".join(logs.output))


class BackoffTest(unittest.TestCase):  # B10
    def test_backoff_resets_on_hello_only(self):
        chan = _chan()
        chan._delay = 20.0
        chan._handle_event("ping", "")
        self.assertEqual(chan._delay, 20.0)
        chan._handle_event("hello", "sec")
        self.assertEqual(chan._delay, channel_client._INITIAL_DELAY)


class HeartbeatStopTest(unittest.TestCase):  # B11
    def test_stop_ends_heartbeat(self):
        rt = pkg._Runtime()
        rt._start_heartbeat({"heartbeat_sec": 60})
        thread = rt._heartbeat
        rt._start_heartbeat({})  # second call: no second thread
        self.assertIs(rt._heartbeat, thread)
        rt.stop()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())


class UnreachableTest(unittest.TestCase):  # B12
    def test_one_request_per_beat_and_logged_once(self):
        sc.store_caller_token("b12", "http://board.lan:9920", "p1", "ct_b12")
        c = sc.GatewayClient(board_name="b12", url="http://board.lan:9920", token="agw_b12",  # noqa: S106
                             peer_name="p1")
        calls = []
        c._request = lambda method, *a: (calls.append(method), (0, {}))[1]
        with self.assertLogs(sc.logger, "DEBUG") as logs:
            self.assertFalse(c.register(force=True))
            self.assertFalse(c.register(force=True))
        self.assertEqual(calls, ["PATCH", "PATCH"])  # no POST after an unreachable PATCH
        self.assertEqual(sum("WARNING" in line for line in logs.output), 1)
        self.assertTrue(c._unreachable)
        c._request = lambda method, *a: (calls.append(method), (200, {}))[1]
        with self.assertLogs(sc.logger, "INFO") as logs:
            self.assertTrue(c.register(force=True))
        self.assertIn("reachable again", "\n".join(logs.output))


class ReloadTest(unittest.TestCase):  # B15
    def tearDown(self):
        if hasattr(sys, pkg._LIVE_ATTR):
            delattr(sys, pkg._LIVE_ATTR)

    def test_previous_copy_stopped(self):
        class Chan:
            is_running = True

            def stop(self):
                self.is_running = False

        old = pkg._Runtime()
        chan = Chan()
        old._channels = {"fleet": chan}
        old._start_heartbeat({})
        setattr(sys, pkg._LIVE_ATTR, old)
        with self.assertLogs(pkg.logger, "INFO"):
            pkg._retire_previous()
        self.assertFalse(chan.is_running)
        old._heartbeat.join(timeout=2)
        self.assertFalse(old._heartbeat.is_alive())
        self.assertFalse(hasattr(sys, pkg._LIVE_ATTR))
        setattr(sys, pkg._LIVE_ATTR, pkg._runtime)
        pkg._retire_previous()  # our own runtime is never stopped
        self.assertIs(getattr(sys, pkg._LIVE_ATTR), pkg._runtime)

    def test_tools_rewired_without_wrapper_chain(self):
        mod: Any = types.ModuleType("reload_a2a.tools")
        stock_calls = []
        mod._TOOLS = {"a2a_call": None}
        mod._configured_peers = lambda: (stock_calls.append(1), {"mine": {"url": "http://x/"}})[1]
        mod._rpc_url = lambda base, card: base
        mod._http_json = lambda *a, **k: "orig"
        sys.modules["reload_a2a.tools"] = mod
        self.addCleanup(sys.modules.pop, "reload_a2a.tools", None)
        first, second = gw_peers.GwPeers([], "me"), gw_peers.GwPeers([], "me")
        first.patch()
        first_fn = mod._configured_peers
        second.patch()  # the reloaded copy takes over
        self.assertIs(getattr(mod, gw_peers._MARK), second)
        self.assertIsNot(mod._configured_peers, first_fn)
        self.assertEqual(mod._configured_peers(), {"mine": {"url": "http://x/"}})
        self.assertEqual(len(stock_calls), 1)  # stock function called once: no chain
        second.patch()  # idempotent
        self.assertIs(getattr(mod, gw_peers._MARK), second)


if __name__ == "__main__":
    unittest.main()
