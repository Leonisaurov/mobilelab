"""Model selection on iOS: the bug was picking "iPhone Xʀ" as the newest iPhone.

`simctl create` then answers "403 Incompatible device", which is a confusing way
to learn that a lexicographic sort is not a version sort.
"""
import unittest

from mobilelab.errors import MobileLabError
from mobilelab.ios import IOSBackend, _device_rank


def bare_backend(device_wanted="iPhone"):
    backend = object.__new__(IOSBackend)
    backend.cfg = type("Cfg", (), {"device": device_wanted, "runtime": ""})()
    backend.log = lambda *_a, **_k: None
    backend.device_types = lambda: [
        {"id": "com.apple.CoreSimulator.SimDeviceType.iPhone-XR", "name": "iPhone Xʀ"},
        {"id": "com.apple.CoreSimulator.SimDeviceType.iPhone-16", "name": "iPhone 16"},
        {"id": "com.apple.CoreSimulator.SimDeviceType.iPhone-16-Pro", "name": "iPhone 16 Pro"},
        {"id": "com.apple.CoreSimulator.SimDeviceType.iPhone-17", "name": "iPhone 17"},
        {"id": "com.apple.CoreSimulator.SimDeviceType.iPad-Pro-13", "name": "iPad Pro 13-inch (M4)"},
    ]
    return backend


class DeviceRankTests(unittest.TestCase):
    def test_numeric_order_beats_alphabetical(self):
        self.assertGreater(_device_rank("iPhone 17"), _device_rank("iPhone Xʀ"))
        self.assertGreater(_device_rank("iPhone 16"), _device_rank("iPhone Xʀ"))

    def test_plain_model_beats_pro_of_the_same_number(self):
        self.assertGreater(_device_rank("iPhone 16"), _device_rank("iPhone 16 Pro"))
        self.assertGreater(_device_rank("iPhone 16 Pro"), _device_rank("iPhone 16 Pro Max"))


class PickDeviceTypeTests(unittest.TestCase):
    def test_family_request_picks_the_newest_number(self):
        chosen = bare_backend()._pick_device_type()
        self.assertEqual(chosen["name"], "iPhone 17")

    def test_runtime_support_filters_the_family(self):
        runtime = {"supported_device_types": [
            "com.apple.CoreSimulator.SimDeviceType.iPhone-16",
            "com.apple.CoreSimulator.SimDeviceType.iPhone-XR",
        ]}
        chosen = bare_backend()._pick_device_type(runtime)
        self.assertEqual(chosen["name"], "iPhone 16")

    def test_runtime_support_accepts_the_object_shape_simctl_returns(self):
        """simctl emits [{"identifier": ...}], not ["..."]; both must work."""
        runtime = {"supported_device_types": [
            {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-16",
             "name": "iPhone 16"},
        ]}
        chosen = bare_backend()._pick_device_type(runtime)
        self.assertEqual(chosen["name"], "iPhone 16")

    def test_exact_request_is_honoured_when_supported(self):
        chosen = bare_backend("iPhone 16 Pro")._pick_device_type()
        self.assertEqual(chosen["name"], "iPhone 16 Pro")

    def test_unsupported_exact_request_falls_back_instead_of_failing_later(self):
        runtime = {"supported_device_types": [
            "com.apple.CoreSimulator.SimDeviceType.iPhone-16",
        ]}
        chosen = bare_backend("iPhone 17")._pick_device_type(runtime)
        self.assertEqual(chosen["name"], "iPhone 16")

    def test_ipad_family(self):
        chosen = bare_backend("iPad")._pick_device_type()
        self.assertTrue(chosen["name"].startswith("iPad"))

    def test_unknown_family_is_an_explicit_error(self):
        from mobilelab.errors import NotFound

        with self.assertRaises(NotFound):
            bare_backend("Nokia 3310")._pick_device_type()


class ProbeRouteTests(unittest.TestCase):
    """A slow device must not be mistaken for one without the route."""

    class FakeHttp:
        def __init__(self, responses):
            self.responses = list(responses)
            self.calls = 0

        def request(self, method, path, timeout=None):  # noqa: ARG002
            self.calls += 1
            item = self.responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item      # already a (status, payload, headers) tuple

    def backend(self, responses):
        backend = object.__new__(IOSBackend)
        backend.device_id = "X"          # `base` is a property built from this
        backend.http = self.FakeHttp(responses)
        backend.log = lambda *_a, **_k: None
        return backend

    def test_timeout_is_retried_once(self):
        backend = self.backend([MobileLabError("timed out", code="device_error"), (200, b"", {})])
        self.assertTrue(backend._probe_route("/ax/snapshot"))
        self.assertEqual(backend.http.calls, 2)

    def test_two_timeouts_mean_absent(self):
        backend = self.backend([MobileLabError("timed out"), MobileLabError("timed out")])
        self.assertFalse(backend._probe_route("/ax/snapshot"))

    def test_404_is_absent_and_405_is_present(self):
        self.assertFalse(self.backend([(404, b"", {})])._probe_route("/x"))
        self.assertTrue(self.backend([(405, b"", {})])._probe_route("/x"))


if __name__ == "__main__":
    unittest.main()
