"""Backend mapping tests that do not need a device.

`press_key` is the one operation where a platform difference is easy to get
wrong: iOS treats hardware buttons and keyboard usages as two different HID
messages, so a key that silently maps to the wrong one looks like a broken
simulator rather than a broken mapping.
"""
import unittest

from mobilelab.android import KEYCODES
from mobilelab.ios import IOSBackend, KEY_USAGES


def bare_ios():
    """An IOSBackend with no device: only the mapping is under test."""
    backend = object.__new__(IOSBackend)
    backend.sent = []
    backend._hid = lambda tag, payload: backend.sent.append((tag, payload))
    return backend


class IOSPressKeyTests(unittest.TestCase):
    def test_enter_is_a_hid_keyboard_usage_not_a_button(self):
        backend = bare_ios()
        result = backend.press_key({"key": "enter"})
        self.assertEqual(result["via"], "hid keyboard")
        self.assertEqual([payload["type"] for _, payload in backend.sent], ["down", "up"])
        self.assertEqual(backend.sent[0][1]["usage"], KEY_USAGES["enter"])

    def test_backspace_maps_to_the_backspace_usage(self):
        backend = bare_ios()
        backend.press_key({"key": "backspace"})
        self.assertEqual(backend.sent[0][1]["usage"], 0x2A)

    def test_home_still_uses_the_button_channel(self):
        backend = bare_ios()
        result = backend.press_key({"key": "home"})
        self.assertEqual(result["via"], "hardware button")
        self.assertEqual(backend.sent[0][1], {"button": "home"})

    def test_unknown_key_lists_what_is_supported(self):
        from mobilelab.errors import UnsupportedOperation

        backend = bare_ios()
        with self.assertRaises(UnsupportedOperation) as ctx:
            backend.press_key({"key": "f13"})
        message = str(ctx.exception)
        self.assertIn("enter", message)
        self.assertIn("home", message)


class AndroidKeycodeTests(unittest.TestCase):
    def test_backspace_alias_exists(self):
        self.assertEqual(KEYCODES["backspace"], 67)

    def test_arrow_keys_exist(self):
        for name in ("up", "down", "left", "right"):
            self.assertIn(name, KEYCODES)


if __name__ == "__main__":
    unittest.main()


class ScreenrecordProbeTests(unittest.TestCase):
    """A recording is running if the device says so — process or growing file."""

    def test_pid_is_enough(self):
        from mobilelab.android import _screenrecord_started
        self.assertTrue(_screenrecord_started("1234", ""))

    def test_file_size_is_enough_when_pid_probe_is_silent(self):
        from mobilelab.android import _screenrecord_started
        self.assertTrue(_screenrecord_started("", "48213"))

    def test_zero_size_with_no_pid_is_not_a_recording(self):
        from mobilelab.android import _screenrecord_started
        self.assertFalse(_screenrecord_started("", "0"))
        self.assertFalse(_screenrecord_started("", ""))

    def test_garbage_from_a_missing_tool_is_not_evidence(self):
        from mobilelab.android import _screenrecord_started
        self.assertFalse(_screenrecord_started("", "stat: not found"))


class AndroidInstallRecoveryTests(unittest.TestCase):
    """A cached AVD can hold an older build signed with another key."""

    def test_conflicting_signature_names_the_package(self):
        from mobilelab.android import _conflicting_package
        out = ("Performing Streamed Install\nadb: failed to install demo.apk: Failure "
               "[INSTALL_FAILED_UPDATE_INCOMPATIBLE: Existing package com.mobilelab.demo "
               "signatures do not match newer version; ignoring!]")
        self.assertEqual(_conflicting_package(out), "com.mobilelab.demo")

    def test_other_failures_are_not_treated_as_signature_conflicts(self):
        from mobilelab.android import _conflicting_package
        self.assertIsNone(_conflicting_package("Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]"))
        self.assertIsNone(_conflicting_package("Success"))

    def test_success_output_is_decoded_from_both_streams(self):
        from mobilelab.android import _decode_install

        class P:
            stdout = b"Performing Streamed Install\n"
            stderr = b"Success\n"

        self.assertIn("Success", _decode_install(P()))
