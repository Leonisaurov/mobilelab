"""CLI helpers for `mobilelab up`: which run did we queue, and what is stored.

Both sit between "the workflow was dispatched" and "the session is usable", the
part of the flow that used to be done by hand and therefore never tested.
"""
import calendar
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.cli import _pick_dispatched_run, remember_session  # noqa: E402


def utc(y, mo, d, h, mi, s):
    return float(calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)))


class PickDispatchedRunTests(unittest.TestCase):
    def test_picks_the_newest_run_created_after_dispatch(self):
        dispatched = utc(2026, 12, 2, 22, 30, 0)
        runs = [
            {"databaseId": 100, "createdAt": "2026-12-02T22:29:00Z"},   # just before
            {"databaseId": 101, "createdAt": "2026-12-02T22:30:05Z"},   # ours
            {"databaseId": 102, "createdAt": "2026-12-02T21:00:00Z"},   # old
        ]
        self.assertEqual(_pick_dispatched_run(runs, dispatched), 101)

    def test_ignores_runs_older_than_the_dispatch_window(self):
        dispatched = utc(2026, 12, 2, 22, 30, 0)
        runs = [{"databaseId": 90, "createdAt": "2026-12-02T20:00:00Z"}]
        self.assertIsNone(_pick_dispatched_run(runs, dispatched))

    def test_utc_is_not_shifted_by_the_local_timezone(self):
        """The bug this guards: time.mktime would apply the local offset."""
        dispatched = utc(2026, 12, 2, 22, 30, 0)
        runs = [{"databaseId": 7, "createdAt": "2026-12-02T22:30:10Z"}]
        self.assertEqual(_pick_dispatched_run(runs, dispatched), 7)

    def test_missing_or_bad_timestamps_are_skipped(self):
        dispatched = utc(2026, 12, 2, 22, 30, 0)
        runs = [{"databaseId": 1}, {"databaseId": 2, "createdAt": "not-a-date"}]
        self.assertIsNone(_pick_dispatched_run(runs, dispatched))


class RememberSessionTests(unittest.TestCase):
    def test_a_session_without_a_token_is_still_recorded(self):
        import json
        import tempfile

        profile = {}
        remember_session(profile, "https://example.test", 
                         {"id": "abc", "platform": "android", "expires_at": 123.0}, None)
        self.assertIn("abc", profile["sessions"])
        self.assertNotIn("token", profile["sessions"]["abc"])
        self.assertEqual(profile["session"], "abc")
        json.dumps(profile)  # must stay serialisable for the profile file

    def test_a_token_is_stored_when_given(self):
        profile = {}
        remember_session(profile, "https://example.test",
                         {"id": "def", "platform": "ios", "expires_at": 9.0}, "tok")
        self.assertEqual(profile["sessions"]["def"]["token"], "tok")


if __name__ == "__main__":
    unittest.main()
