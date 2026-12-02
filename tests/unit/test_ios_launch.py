"""`launch_app` must survive a simulator that never answers `simctl launch`.

On a cold Intel runner `xcrun simctl launch` has been observed to block past two
minutes while the app was in fact starting. The code retries with a longer budget
and then asks `launchctl` whether the process exists — these tests pin that
decision without needing a device.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab import ios as ios_mod  # noqa: E402
from mobilelab.errors import DeviceError  # noqa: E402
from mobilelab.ios import IOSBackend  # noqa: E402

LAUNCHCTL_LIST = (
    "PID\tStatus\tLabel\n"
    "10977\t0\tUIKitApplication:com.mobilelab.demo[0x1a2b][rb-legacy]\n"
    "501\t0\tcom.apple.SpringBoard\n"
)


def bare_backend():
    backend = object.__new__(IOSBackend)
    backend.device_id = "AAAA-BBBB"
    backend.log = lambda *_a, **_k: None
    return backend


class LaunchAppTests(unittest.TestCase):
    def setUp(self):
        self._real_run_text = ios_mod.run_text
        self._real_sleep = ios_mod.time.sleep
        ios_mod.time.sleep = lambda *_a, **_k: None      # no 3 s waits in tests
        self.launch_calls = 0

    def tearDown(self):
        ios_mod.run_text = self._real_run_text
        ios_mod.time.sleep = self._real_sleep

    def install_fake(self, launch_raises=True, launch_output="", app_running=True):
        def fake_run_text(argv, timeout=None):  # noqa: ARG001
            if "launchctl" in argv:
                return LAUNCHCTL_LIST if app_running else "501\t0\tcom.apple.SpringBoard\n"
            self.launch_calls += 1
            if launch_raises:
                raise TimeoutError("command timed out")
            return launch_output

        ios_mod.run_text = fake_run_text

    def test_a_blocked_launch_is_success_when_the_process_is_alive(self):
        self.install_fake(launch_raises=True, app_running=True)
        result = bare_backend().launch_app({"bundle_id": "com.mobilelab.demo"})
        self.assertEqual(result["pid"], 10977)
        self.assertIn("note", result)
        self.assertEqual(self.launch_calls, 1)   # did not wait for a second attempt

    def test_normal_output_gives_the_pid(self):
        self.install_fake(launch_raises=False, launch_output="com.mobilelab.demo: 4242")
        result = bare_backend().launch_app({"bundle_id": "com.mobilelab.demo"})
        self.assertEqual(result["pid"], 4242)

    def test_two_blocked_attempts_with_no_process_is_an_error(self):
        self.install_fake(launch_raises=True, app_running=False)
        with self.assertRaises(DeviceError) as ctx:
            bare_backend().launch_app({"bundle_id": "com.mobilelab.demo"})
        self.assertEqual(self.launch_calls, 2)
        self.assertIn("could not launch", str(ctx.exception))

    def test_running_pid_ignores_non_app_labels(self):
        self.install_fake(launch_raises=True, app_running=True)
        self.assertEqual(bare_backend()._running_pid("com.mobilelab.demo"), 10977)
        self.assertIsNone(bare_backend()._running_pid("com.absent.app"))


if __name__ == "__main__":
    unittest.main()
