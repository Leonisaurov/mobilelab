"""`up` and `mobilelab_start_session` must attach, block, and be resumable.

The rule these encode: a command that brings a device up does not return "booting"
and leave the polling to the caller, and running it again after being killed
attaches to the session that is still booting instead of starting a second device.
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "packages", "mobilelab"))

from mobilelab.cli import _pick_session  # noqa: E402
from mobilelab.errors import MobileLabError  # noqa: E402
from mobilelab.mcp import Server, _json_object_from_output  # noqa: E402


class PickSessionTests(unittest.TestCase):
    sessions = [
        {"id": "a", "platform": "ios", "status": "failed"},
        {"id": "b", "platform": "ios", "status": "stopped"},
        {"id": "c", "platform": "ios", "status": "booting"},
        {"id": "d", "platform": "ios", "status": "ready"},
        {"id": "e", "platform": "android", "status": "ready"},
    ]

    def test_ready_wins_over_booting(self):
        self.assertEqual(_pick_session(self.sessions, "ios")["id"], "d")

    def test_a_booting_session_is_attached_to(self):
        booting_only = [s for s in self.sessions if s["id"] in ("a", "c")]
        self.assertEqual(_pick_session(booting_only, "ios")["id"], "c")

    def test_failed_and_stopped_are_not_reused(self):
        self.assertIsNone(_pick_session([s for s in self.sessions if s["id"] in ("a", "b")], "ios"))

    def test_platform_is_respected(self):
        self.assertEqual(_pick_session(self.sessions, "android")["id"], "e")


class CliOutputParsingTests(unittest.TestCase):
    """`--json` is pretty-printed; a number inside an array must not win."""

    def test_pretty_printed_payload_with_numbers_in_arrays(self):
        text = json.dumps({"run": None,
                           "session": {"id": "abc", "info": {"groups": [4, 1001]}}},
                          indent=2)
        self.assertEqual(_json_object_from_output(text)["session"]["id"], "abc")

    def test_progress_lines_before_the_payload(self):
        text = "  waiting for the daemon\n" + json.dumps({"session": {"id": "z"}}, indent=2)
        self.assertEqual(_json_object_from_output(text)["session"]["id"], "z")

    def test_a_bare_number_is_not_a_payload(self):
        self.assertIsNone(_json_object_from_output("1001"))

    def test_garbage_returns_none(self):
        self.assertIsNone(_json_object_from_output(""))


class FakeHttp:
    """Just enough of HttpClient for the MCP start path."""

    def __init__(self, sessions, transition_to_ready_after=None, fail_after=None):
        self.sessions = [dict(s) for s in sessions]
        self.posts = 0
        self.reads = 0
        self.transition = transition_to_ready_after
        self.fail_after = fail_after

    def json(self, method, path, body=None, timeout=None):  # noqa: ARG002
        if method == "GET" and path == "/v1/sessions":
            return {"sessions": self.sessions}
        if method == "POST" and path == "/v1/sessions":
            self.posts += 1
            session = {"id": f"new{self.posts}", "platform": body["platform"],
                       "status": "booting", "error": None}
            self.sessions.append(session)
            return {"session": session}
        if method == "GET" and path.startswith("/v1/sessions/"):
            self.reads += 1
            sid = path.rsplit("/", 1)[-1]
            for session in self.sessions:
                if session["id"] == sid:
                    if self.transition is not None and self.reads >= self.transition:
                        session["status"] = "ready"
                    if self.fail_after is not None and self.reads >= self.fail_after:
                        session["status"] = "failed"
                        session["error"] = {"error": "device_error",
                                            "message": "bootstatus timed out"}
                    return {"session": session}
        raise AssertionError(f"unexpected {method} {path}")


class McpStartTests(unittest.TestCase):
    def server(self, http):
        return Server(http)

    def test_attaches_to_a_booting_session_without_creating_another(self):
        http = FakeHttp([{"id": "abc", "platform": "ios", "status": "booting"}],
                        transition_to_ready_after=1)
        with mock.patch("time.sleep", lambda *_a, **_k: None):
            result = self.server(http).tools["mobilelab_start_session"]["handler"](
                {"platform": "ios"})
        self.assertEqual(result["session"]["id"], "abc")
        self.assertEqual(result["session"]["status"], "ready")
        self.assertEqual(http.posts, 0)

    def test_creates_one_when_none_exists_and_waits_for_ready(self):
        http = FakeHttp([], transition_to_ready_after=2)
        with mock.patch("time.sleep", lambda *_a, **_k: None):
            result = self.server(http).tools["mobilelab_start_session"]["handler"](
                {"platform": "android"})
        self.assertEqual(http.posts, 1)
        self.assertEqual(result["session"]["status"], "ready")

    def test_a_session_that_fails_while_booting_raises_with_the_reason(self):
        # A failed session is not "live", so the tool creates a fresh one; the
        # interesting path is a device that dies *while* we wait for it.
        http = FakeHttp([], fail_after=1)
        with mock.patch("time.sleep", lambda *_a, **_k: None):
            with self.assertRaises(MobileLabError) as ctx:
                self.server(http).tools["mobilelab_start_session"]["handler"]({"platform": "ios"})
        self.assertIn("bootstatus timed out", str(ctx.exception))
        self.assertEqual(http.posts, 1)

    def test_dispatch_starts_a_runner_and_returns_its_session(self):
        http = FakeHttp([])
        fake = mock.Mock(returncode=0, stderr="", stdout=json.dumps(
            {"run": 42, "session": {"id": "run123", "platform": "android", "status": "ready"}}))
        with mock.patch("subprocess.run", return_value=fake) as runner:
            result = self.server(http).tools["mobilelab_start_session"]["handler"](
                {"platform": "android", "dispatch": True, "repo": "o/r"})
        self.assertEqual(result["session"]["id"], "run123")
        self.assertEqual(http.posts, 0)
        self.assertIn("--repo", runner.call_args[0][0])

    def test_dispatch_failure_is_reported_not_swallowed(self):
        http = FakeHttp([])
        fake = mock.Mock(returncode=3, stderr="gh: not logged in", stdout="")
        with mock.patch("subprocess.run", return_value=fake):
            with self.assertRaises(MobileLabError) as ctx:
                self.server(http).tools["mobilelab_start_session"]["handler"](
                    {"platform": "android", "dispatch": True})
        self.assertIn("not logged in", str(ctx.exception))

    def test_dispatch_is_skipped_when_a_device_is_already_live(self):
        http = FakeHttp([{"id": "live", "platform": "android", "status": "ready"}])
        with mock.patch("subprocess.run") as runner:
            result = self.server(http).tools["mobilelab_start_session"]["handler"](
                {"platform": "android", "dispatch": True})
        runner.assert_not_called()
        self.assertEqual(result["session"]["id"], "live")

    def test_a_session_that_never_readies_times_out_and_names_it(self):
        http = FakeHttp([{"id": "slow", "platform": "ios", "status": "booting"}])
        with mock.patch("time.sleep", lambda *_a, **_k: None):
            with self.assertRaises(MobileLabError) as ctx:
                self.server(http).tools["mobilelab_start_session"]["handler"](
                    {"platform": "ios", "timeout_seconds": 0})
        self.assertIn("slow", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
