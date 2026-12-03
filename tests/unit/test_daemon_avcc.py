"""The H.264 relay: bytes must reach the client, and the handler must not blow up.

This exists because `/stream.avcc` referenced two names that do not exist in its own
signature (`note`, `fps`). The NameError fired after the headers were queued, so every
H.264 client — the web UI and the e2e — got a closed socket instead of a stream, and
nothing in the logs said why: the exception was raised outside the try block.
"""
import io
import os
import sys
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.daemon import Daemon  # noqa: E402


class FakeHandler:
    def __init__(self):
        self.wfile = io.BytesIO()
        self.headers = []
        self.close_connection = False

    def send_response(self, code):
        self.status = code

    def send_header(self, name, value):
        self.headers.append((name, value))

    def end_headers(self):
        pass


def session_with(chunks):
    backend = types.SimpleNamespace(stream_avcc=lambda: iter(chunks))
    return types.SimpleNamespace(
        status="ready", backend=backend, platform="ios",
        metrics={"stream_clients": 0}, last_activity=0.0)


class RelayAvccTests(unittest.TestCase):
    def relay(self, session):
        daemon = Daemon.__new__(Daemon)
        daemon.log = lambda *_a, **_k: None
        handler = FakeHandler()
        daemon.relay_avcc(session, handler)
        return handler

    def test_it_forwards_every_chunk(self):
        handler = self.relay(session_with([b"one", b"two"]))
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.wfile.getvalue(), b"onetwo")
        self.assertTrue(handler.close_connection)
        self.assertEqual(dict(handler.headers).get("Content-Type"), "application/octet-stream")

    def test_it_counts_the_client_and_releases_it(self):
        session = session_with([b"x"])
        self.relay(session)
        self.assertEqual(session.metrics["stream_clients"], 0)   # balanced in finally
        self.assertEqual(session.metrics["avcc_clients"], 1)
        self.assertEqual(session.metrics["bytes_served"], 1)
        self.assertGreater(session.last_activity, 0)

    def test_a_failing_stream_does_not_escape(self):
        def boom():
            def gen():
                yield b"first"
                raise RuntimeError("upstream died")
            return gen()
        backend = types.SimpleNamespace(stream_avcc=boom)
        session = types.SimpleNamespace(
            status="ready", backend=backend, platform="ios",
            metrics={"stream_clients": 0}, last_activity=0.0)
        handler = self.relay(session)
        self.assertEqual(handler.wfile.getvalue(), b"first")
        self.assertEqual(session.metrics.get("stream_errors"), 1)


if __name__ == "__main__":
    unittest.main()
