"""`simctl list` on a cold runner: retry once, do not fail the session.

The first simctl call on a fresh macOS VM starts CoreSimulator and has been
measured at 2-4 minutes. One run died on `list runtimes` after 180 s while the
device was fine, so the listing calls get a 420 s budget and one retry.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.errors import MobileLabError  # noqa: E402
from mobilelab.ios import IOSBackend  # noqa: E402


class ListingRetryTests(unittest.TestCase):
    def backend(self, outcomes):
        be = IOSBackend.__new__(IOSBackend)          # no __init__: no simulator needed
        calls = []

        def fake_json(*args, timeout=420.0):
            calls.append((args, timeout))
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        be._json = fake_json
        be.log = lambda *_a, **_k: None
        return be, calls

    def test_retries_once_after_a_timeout(self):
        be, calls = self.backend([
            MobileLabError("command timed out after 420.0s: xcrun simctl list runtimes -j",
                           code="timeout", status=504),
            {"runtimes": []},
        ])
        self.assertEqual(be._listing("list", "runtimes"), {"runtimes": []})
        self.assertEqual(len(calls), 2)

    def test_other_errors_propagate_without_retrying(self):
        be, calls = self.backend([MobileLabError("simctl exploded", code="device_error", status=500)])
        with self.assertRaises(MobileLabError):
            be._listing("list", "runtimes")
        self.assertEqual(len(calls), 1)

    def test_the_default_budget_covers_a_cold_vm(self):
        be, calls = self.backend([{"runtimes": []}])
        be._listing("list", "runtimes")
        self.assertGreaterEqual(calls[0][1], 400)


if __name__ == "__main__":
    unittest.main()
