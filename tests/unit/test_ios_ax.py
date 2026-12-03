"""An empty accessibility tree is a bridge fault, not a blank screen.

serve-sim answers "native AX returned 0 elements in 0x0 AX space" after some app
launches; returning {} silently made an agent believe the screen had no controls.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.errors import MobileLabError  # noqa: E402
from mobilelab.ios import IOSBackend  # noqa: E402

EMPTY = {"elements": []}
TREE = {"elements": [{"ref": "@e1", "label": "Increment"}]}


class AccessibilityRetryTests(unittest.TestCase):
    def backend(self, outcomes):
        be = IOSBackend.__new__(IOSBackend)
        be.device_id = "UDID"
        be._routes = {"ax_snapshot": True}
        be.info = {"serve_sim_routes": ["ax_snapshot"]}
        calls = []

        def fake_get_json(url, timeout=90):  # noqa: ARG001
            calls.append(url)
            outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        be._get_json = fake_get_json
        be.log = lambda *_a, **_k: None
        be._nudge_simulator = lambda: None
        return be, calls

    def setUp(self):
        patcher = mock.patch("time.sleep", lambda *_a, **_k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_empty_tree_is_retried_until_real(self):
        be, calls = self.backend([EMPTY, EMPTY, TREE])
        self.assertEqual(be.get_ui_tree({}), TREE)
        self.assertEqual(len(calls), 3)

    def test_it_gives_up_with_a_reason_after_all_attempts(self):
        be, calls = self.backend([EMPTY])
        with self.assertRaises(MobileLabError) as ctx:
            be.get_ui_tree({"attempts": 3})
        self.assertIn("empty", str(ctx.exception).lower())
        self.assertEqual(len(calls), 3)

    def test_a_filtered_request_may_legitimately_be_empty(self):
        be, calls = self.backend([EMPTY])
        self.assertEqual(be.get_ui_tree({"all": False}), EMPTY)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
