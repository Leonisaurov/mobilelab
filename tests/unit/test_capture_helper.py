"""The optional ScreenCaptureKit helper: opt-in, and never a reason to fail.

The helper captures the Simulator window instead of serve-sim's framebuffer — measured
at 27.9 fps still and 14.2 rotating against 2.6. It is newer surface, so it is opt-in
and every failure path falls back to serve-sim.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.errors import UnsupportedOperation  # noqa: E402
from mobilelab.ios import IOSBackend  # noqa: E402


def backend():
    be = IOSBackend.__new__(IOSBackend)
    be.device_id = "UDID"
    be.log = lambda *_a, **_k: None
    be.helper_port = None
    be._helper_proc = None
    be._routes = {}
    # The serve-sim branch asserts a started session; the helper branch does not.
    be.http = object()
    return be


class HelperOptInTests(unittest.TestCase):
    def test_it_does_nothing_without_the_environment_flag(self):
        be = backend()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MOBILELAB_CAPTURE_HELPER", None)
            with mock.patch("subprocess.Popen") as popen:
                be._maybe_start_capture_helper()
        popen.assert_not_called()
        self.assertIsNone(be.helper_port)

    def test_an_unavailable_binary_does_not_raise(self):
        be = backend()
        with mock.patch.dict(os.environ, {"MOBILELAB_CAPTURE_HELPER": "1"}):
            with mock.patch.object(IOSBackend, "_helper_binary", return_value=None):
                be._maybe_start_capture_helper()      # must not raise
        self.assertIsNone(be.helper_port)

    def test_a_failure_inside_the_startup_never_escapes(self):
        # This actually happened: a missing artifact directory raised inside prepare()
        # and killed a measurement after serve-sim was already healthy.
        be = backend()
        with mock.patch.dict(os.environ, {"MOBILELAB_CAPTURE_HELPER": "1"}):
            with mock.patch.object(IOSBackend, "_start_capture_helper",
                                   side_effect=OSError("boom")):
                be._maybe_start_capture_helper()      # must not raise
        self.assertIsNone(be.helper_port)


class SourceSelectionTests(unittest.TestCase):
    def test_a_healthy_helper_is_preferred(self):
        be = backend()
        be.helper_port = 3211
        marker = [b"avcc"]
        be._helper_healthy = lambda: True
        be._avcc_chunks = lambda: (_ for _ in ()).throw(AssertionError("serve-sim used"))
        be._helper_chunks = lambda: iter(marker)
        self.assertEqual(list(be.stream_avcc()), marker)

    def test_an_unhealthy_helper_falls_back_to_serve_sim(self):
        be = backend()
        be.helper_port = 3211
        be._routes = {"avcc": True}
        be._helper_healthy = lambda: False
        be._helper_chunks = lambda: (_ for _ in ()).throw(AssertionError("helper used"))
        be._avcc_chunks = lambda: iter([b"serve-sim"])
        self.assertEqual(list(be.stream_avcc()), [b"serve-sim"])

    def test_no_helper_and_no_avcc_route_is_an_honest_error(self):
        be = backend()
        be._routes = {"avcc": False}
        with self.assertRaises(UnsupportedOperation):
            be.stream_avcc()


if __name__ == "__main__":
    unittest.main()
