"""Default codec, and the rolling-buffer stream.

Two measured facts drive these: full-resolution capture is capped at ~2 fps by
serve-sim's per-frame work, and hardware H.264 spends ~6x fewer bytes per frame at
the same rate. So the default codec must stop being mjpeg, and the small-frame
buffer must be reachable as an alternative stream.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.base import SessionConfig  # noqa: E402
from mobilelab.errors import UnsupportedOperation  # noqa: E402
from mobilelab.ios import IOSBackend  # noqa: E402


class CodecDefaultTests(unittest.TestCase):
    def test_the_default_capture_codec_is_h264(self):
        self.assertEqual(SessionConfig(platform="ios").codec, "h264")

    def test_an_explicit_codec_still_wins(self):
        self.assertEqual(SessionConfig(platform="ios", codec="mjpeg").codec, "mjpeg")


class FakeHttp:
    """Records calls and returns queued responses per (method, path prefix)."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def request(self, method, path, **kwargs):
        self.calls.append((method, path))
        for (m, prefix), value in self.responses.items():
            if m == method and path.startswith(prefix):
                if isinstance(value, Exception):
                    raise value
                return value
        return 404, b"Not found", {}


def backend_with(responses):
    be = IOSBackend.__new__(IOSBackend)
    be.device_id = "UDID"
    be.http = FakeHttp(responses)
    be.log = lambda *_a, **_k: None
    return be


FRAMES = [(200, b"\xff\xd8jpeg1\xff\xd9", {}), (200, b"\xff\xd8jpeg2\xff\xd9", {})]


class SmallFrameStreamTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch("time.sleep", lambda *_a, **_k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_it_starts_the_buffer_yields_frames_and_stops_it(self):
        responses = {("POST", "/helper/UDID/buffer/start"): (200, b"{}", {}),
                     ("GET", "/helper/UDID/buffer/frame"): FRAMES[0],
                     ("POST", "/helper/UDID/buffer/stop"): (200, b"{}", {})}
        be = backend_with(responses)
        gen = be.stream_small_frames(fps=8, size=960)
        first = next(gen)
        self.assertEqual(first.payload, FRAMES[0][1])
        self.assertEqual(first.content_type, "image/jpeg")
        gen.close()                      # finally: stop the buffer
        methods = [c[0] + " " + c[1] for c in be.http.calls]
        self.assertTrue(any(m.startswith("POST /helper/UDID/buffer/start") for m in methods))
        self.assertTrue(any(m.startswith("POST /helper/UDID/buffer/stop") for m in methods))

    def test_a_build_without_the_buffer_raises_unsupported(self):
        be = backend_with({("POST", "/helper/UDID/buffer/start"): (501, b"no thumbnails", {})})
        with self.assertRaises(UnsupportedOperation) as ctx:
            next(be.stream_small_frames())
        self.assertIn("buffer", str(ctx.exception).lower())

    def test_the_start_call_carries_the_requested_size(self):
        responses = {("POST", "/helper/UDID/buffer/start"): (200, b"{}", {}),
                     ("GET", "/helper/UDID/buffer/frame"): FRAMES[0]}
        be = backend_with(responses)
        next(be.stream_small_frames(fps=8, size=640, quality=0.5))
        started = [c[1] for c in be.http.calls if c[0] == "POST" and "start" in c[1]][0]
        self.assertIn("size=640", started)
        self.assertIn("fps=8", started)


if __name__ == "__main__":
    unittest.main()
