"""Unit tests for the control plane, using an in-process fake backend.

These tests exercise the parts of MobileLab that are *not* the device: auth,
routing, session lifecycle, capability reporting, TTL/idle reaping and error
mapping. Device behaviour is covered by the end-to-end workflow on real runners —
a fake device here would be worthless as evidence of emulation, so we don't
pretend otherwise.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab import daemon as daemon_mod  # noqa: E402
from mobilelab.base import Backend, Frame, SessionConfig  # noqa: E402


class FakeBackend(Backend):
    platform = "fake"
    SUPPORTED = {
        "screenshot": None, "tap": None, "get_ui_tree": None, "get_logs": None,
        "start_device": None, "stop_device": None,
    }

    prepared = 0
    torn_down = 0
    taps = []

    def prepare(self) -> None:
        FakeBackend.prepared += 1
        self.device_id = "fake-0"
        self.info = {"model": "FakePhone", "screen": {"width": 100, "height": 200}}

    def teardown(self) -> None:
        FakeBackend.torn_down += 1

    def screenshot(self, params):
        return self._record_artifact(params.get("name", "shot.png"), b"\x89PNG\r\n\x1a\n" + b"0" * 100)

    def tap(self, params):
        FakeBackend.taps.append((params.get("x"), params.get("y")))
        return {"tapped": params.get("x")}

    def get_ui_tree(self, params):
        return {"tree": {"label": "Hello", "children": []}}

    def get_logs(self, params):
        return {"lines": ["line-1"], "count": 1}

    def start_device(self, params):
        return {"state": "booted"}

    def stop_device(self, params):
        return {"state": "shutdown"}

    def stream_frames(self):
        while True:
            yield Frame(payload=b"\xff\xd8\xff" + b"x" * 50 + b"\xff\xd9", at=time.time())
            time.sleep(0.05)


class DaemonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer

        cls.tmp = tempfile.mkdtemp(prefix="mobilelab-test-")
        cls.original = dict(daemon_mod.BACKENDS)
        daemon_mod.BACKENDS["fake"] = FakeBackend
        cls.daemon = daemon_mod.Daemon(bind="127.0.0.1", port=0, root=cls.tmp,
                                       token="test-token", verbose=False)
        handler = type("Bound", (daemon_mod.Handler,), {})
        handler.daemon = cls.daemon
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.daemon.manager.shutdown()
        daemon_mod.BACKENDS.clear()
        daemon_mod.BACKENDS.update(cls.original)

    def call(self, method, path, body=None, token="test-token", timeout=10):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode() or "{}"
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}

    def start_session(self, **extra):
        status, payload = self.call("POST", "/v1/sessions?wait=5",
                                    {"platform": "fake", "ttl": "60", **extra})
        self.assertIn(status, (201, 202), payload)
        sid = payload["session"]["id"]
        for _ in range(50):
            _s, body = self.call("GET", f"/v1/sessions/{sid}")
            if body["session"]["status"] == "ready":
                return sid
            time.sleep(0.05)
        self.fail("session never became ready")

    def test_health_is_unauthenticated_but_capabilities_are_not(self):
        status, body = self.call("GET", "/v1/health", token=None)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, body = self.call("GET", "/v1/capabilities", token=None)
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_wrong_token_is_rejected(self):
        status, body = self.call("GET", "/v1/capabilities", token="nope")
        self.assertEqual(status, 401)

    def test_session_lifecycle_and_ops(self):
        sid = self.start_session()
        status, body = self.call("GET", f"/v1/sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(body["session"]["status"], "ready")

        status, body = self.call("POST", f"/v1/sessions/{sid}/ops",
                                 {"op": "tap", "args": {"x": 10, "y": 20}})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"], {"tapped": 10})

        status, body = self.call("POST", f"/v1/sessions/{sid}/ops",
                                 {"op": "screenshot", "args": {"name": "a.png"}})
        self.assertEqual(status, 200, body)
        self.assertGreater(body["result"]["bytes"], 8)

        req = urllib.request.Request(self.base + f"/v1/sessions/{sid}/artifacts/a.png",
                                     headers={"Authorization": "Bearer test-token"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            blob = resp.read()
        self.assertTrue(blob.startswith(b"\x89PNG"))

        status, body = self.call("DELETE", f"/v1/sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(body["session"]["status"], "stopped")

    def test_unsupported_operation_is_explicit(self):
        sid = self.start_session()
        status, body = self.call("POST", f"/v1/sessions/{sid}/ops",
                                 {"op": "swipe", "args": {"x1": 1, "y1": 2, "x2": 3, "y2": 4}})
        self.assertEqual(status, 501, body)
        self.assertEqual(body["error"], "unsupported_operation")
        self.assertIn("swipe", body["message"])
        status, body = self.call("DELETE", f"/v1/sessions/{sid}")
        self.assertEqual(status, 200)

    def test_missing_parameter_is_rejected_not_faked(self):
        sid = self.start_session()
        status, body = self.call("POST", f"/v1/sessions/{sid}/ops",
                                 {"op": "tap", "args": {}})
        self.assertEqual(status, 400, body)
        self.call("DELETE", f"/v1/sessions/{sid}")

    def test_ttl_reaper_stops_session(self):
        status, payload = self.call("POST", "/v1/sessions", {"platform": "fake", "ttl": "31"})
        sid = payload["session"]["id"]
        for _ in range(50):
            _s, body = self.call("GET", f"/v1/sessions/{sid}")
            if body["session"]["status"] == "ready":
                break
            time.sleep(0.05)
        # force expiry and run the reaper once
        self.daemon.manager.sessions[sid].created_at -= 120
        self.daemon.manager.reap()
        _s, body = self.call("GET", f"/v1/sessions/{sid}")
        self.assertEqual(body["session"]["status"], "stopped")

    def test_idle_timeout_stops_session(self):
        status, payload = self.call("POST", "/v1/sessions",
                                    {"platform": "fake", "ttl": "300", "idle_timeout": "40"})
        sid = payload["session"]["id"]
        for _ in range(50):
            _s, body = self.call("GET", f"/v1/sessions/{sid}")
            if body["session"]["status"] == "ready":
                break
            time.sleep(0.05)
        self.daemon.manager.sessions[sid].last_activity -= 120
        self.daemon.manager.reap()
        _s, body = self.call("GET", f"/v1/sessions/{sid}")
        self.assertEqual(body["session"]["status"], "stopped")

    def test_capabilities_are_per_session(self):
        sid = self.start_session()
        status, body = self.call("GET", f"/v1/sessions/{sid}/ops")
        self.assertEqual(status, 200)
        self.assertTrue(body["operations"]["screenshot"]["supported"])
        self.assertFalse(body["operations"]["rotate"]["supported"])
        self.call("DELETE", f"/v1/sessions/{sid}")

    def test_session_token_is_scoped_to_its_session(self):
        a = self.start_session()
        b = self.start_session()
        # the control token sees both
        status, body = self.call("GET", "/v1/sessions")
        ids = [s["id"] for s in body["sessions"]]
        self.assertIn(a, ids)
        self.assertIn(b, ids)
        # a session token sees only its own and cannot touch the other
        token_a = self.daemon.session_tokens[a]
        status, body = self.call("GET", "/v1/sessions", token=token_a)
        self.assertEqual(status, 200)
        self.assertEqual([s["id"] for s in body["sessions"]], [a])
        status, body = self.call("GET", f"/v1/sessions/{b}", token=token_a)
        self.assertEqual(status, 403, body)
        status, body = self.call("POST", f"/v1/sessions/{b}/ops",
                                 {"op": "tap", "args": {"x": 1, "y": 2}}, token=token_a)
        self.assertEqual(status, 403, body)
        # a session token cannot create sessions
        status, body = self.call("POST", "/v1/sessions",
                                 {"platform": "fake", "ttl": "60"}, token=token_a)
        self.assertEqual(status, 403, body)
        self.call("DELETE", f"/v1/sessions/{a}")
        self.call("DELETE", f"/v1/sessions/{b}")

    def test_session_token_dies_with_the_session(self):
        sid = self.start_session()
        token = self.daemon.session_tokens[sid]
        status, _ = self.call("GET", f"/v1/sessions/{sid}", token=token)
        self.assertEqual(status, 200)
        self.call("DELETE", f"/v1/sessions/{sid}")
        status, body = self.call("GET", f"/v1/sessions/{sid}", token=token)
        self.assertEqual(status, 401, body)

    def test_creating_a_session_returns_its_token(self):
        status, body = self.call("POST", "/v1/sessions", {"platform": "fake", "ttl": "60"})
        self.assertIn("session_token", body)
        self.assertGreaterEqual(len(body["session_token"]), 20)
        self.call("DELETE", f"/v1/sessions/{body['session']['id']}")

    def test_avcc_stream_is_refused_explicitly_when_the_backend_has_none(self):
        """No fake success: a platform without H.264 says 501 with a reason."""
        sid = self.start_session()
        status, body = self.call("GET", f"/v1/sessions/{sid}/stream.avcc")
        self.assertEqual(status, 501, body)
        self.assertIn("avcc", json.dumps(body).lower())

    def test_unknown_route_404(self):
        status, body = self.call("GET", "/v1/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
