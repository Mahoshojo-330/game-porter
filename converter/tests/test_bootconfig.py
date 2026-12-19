"""Tests for gameport.bootconfig: turning off graphics jobs in a game's boot.config.

    cd converter && python3 -m unittest tests.test_bootconfig
"""
import unittest

from gameport import bootconfig as B
from gameport.report import summarize

# boot.config of a Unity 2021.1 Windows build made with Graphics Jobs on (Windows line endings)
WINDOWS = ("gfx-enable-gfx-jobs=1\r\ngfx-enable-native-gfx-jobs=1\r\nwait-for-native-debugger=0\r\n"
           "hdr-display-enabled=0\r\ngc-max-time-slice=3\r\nbuild-guid=96da46d85e094c1f96428dddf3e4f196\r\n")


class Settings(unittest.TestCase):
    def test_reads_the_graphics_jobs_lines(self):
        self.assertEqual(B.graphics_jobs(WINDOWS), {"gfx-enable-gfx-jobs": "1", "gfx-enable-native-gfx-jobs": "1"})
        self.assertEqual(B.graphics_jobs("wait-for-native-debugger=0\n"), {})

    def test_empty_or_zero_is_off(self):
        self.assertFalse(B.enabled({"gfx-enable-gfx-jobs": "", "gfx-enable-native-gfx-jobs": "0"}))
        self.assertTrue(B.enabled({"gfx-enable-native-gfx-jobs": "1"}))
        self.assertFalse(B.enabled({}))

    def test_removing_keeps_every_other_line_and_the_line_endings(self):
        out = B.without_graphics_jobs(WINDOWS)
        self.assertEqual(out, "wait-for-native-debugger=0\r\nhdr-display-enabled=0\r\ngc-max-time-slice=3\r\n"
                              "build-guid=96da46d85e094c1f96428dddf3e4f196\r\n")
        self.assertEqual(B.graphics_jobs(out), {})

    def test_a_last_line_without_newline_and_similar_keys(self):
        text = "gfx-enable-gfx-jobs-extra=1\nscripting-runtime-version=latest\ngfx-enable-gfx-jobs=1"
        self.assertEqual(B.without_graphics_jobs(text), "gfx-enable-gfx-jobs-extra=1\nscripting-runtime-version=latest\n")


class Decide(unittest.TestCase):
    ON = {"gfx-enable-gfx-jobs": "1", "gfx-enable-native-gfx-jobs": "1"}

    def test_auto_turns_them_off_before_2022_1(self):
        for unity in ("2021.1.29f1", "2020.3.25f1", "2021.3.45f2"):
            with self.subTest(unity=unity):
                off, reason = B.decide(unity, self.ON)
                self.assertTrue(off)
                self.assertIn("multithreaded rendering stays on", reason)

    def test_auto_keeps_them_from_2022_1(self):
        for unity in ("2022.1.0f1", "2022.3.38f1", "6000.0.61f1"):
            with self.subTest(unity=unity):
                self.assertFalse(B.decide(unity, self.ON)[0])

    def test_modes(self):
        self.assertTrue(B.decide("6000.0.61f1", self.ON, "off")[0])
        self.assertFalse(B.decide("2021.1.29f1", self.ON, "keep")[0])
        self.assertFalse(B.decide("2021.1.29f1", {}, "off")[0])  # nothing to turn off
        with self.assertRaisesRegex(ValueError, "graphics_jobs"):
            B.decide("2021.1.29f1", self.ON, "maybe")


class Report(unittest.TestCase):
    def test_the_summary_says_so(self):
        report = {"result": "built", "warnings": [], "app": "/Users/me/Games/Game.app", "profile": {"unity": "2021.1.29f1", "product": "Game"},
                  "steps": [{"name": "graphics_jobs", "before": Decide.ON, "turned_off": True, "reason": "x"}]}
        did = " ".join(summarize(report)["what_we_did"])
        self.assertIn("graphics jobs", did)
        self.assertIn("Multithreaded rendering stays on", did)


if __name__ == "__main__":
    unittest.main()
