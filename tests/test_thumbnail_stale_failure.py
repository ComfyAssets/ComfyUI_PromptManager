"""A failed or slow store call from an older thumbnail folder setting (#690).

``note_failure()`` marks the folder unreachable until the probe checks it
again. A call that began under an earlier setting must not do that to a
setting configured while it was still running: it is bound to the setting
it started under and ignored once another one is in force.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from py.api import preview_location, preview_store  # noqa: E402


class StaleFailureCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.base = Path(self.tmpdir.name)
        self.old = preview_location.ParsedLocation(
            mode=preview_store.FOLDER_MODE, path=str(self.base / "old"), id="old"
        )
        self.new = preview_location.ParsedLocation(
            mode=preview_store.FOLDER_MODE, path=str(self.base / "new"), id="new"
        )
        for name, value in (
            ("_parsed", self.old),
            ("_available", True),
            ("_problem", None),
        ):
            patcher = patch.object(preview_store, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def switch_to_new(self):
        preview_store._parsed = self.new
        preview_store._available = True
        preview_store._problem = None

    def assert_new_setting_untouched(self):
        location = preview_store.current()
        self.assertTrue(location.available)
        self.assertIsNone(location.problem)


class TestAnOlderSettingsFailureIsIgnored(StaleFailureCase):
    def test_a_failed_call_does_not_mark_the_new_setting_unreachable(self):
        with self.assertRaises(OSError):
            with preview_store.store_io():
                self.switch_to_new()
                raise OSError("store failed")
        self.assert_new_setting_untouched()

    def test_a_slow_call_does_not_mark_the_new_setting_unreachable(self):
        ticks = iter([0.0, preview_store.IO_BUDGET + 1.0])
        with patch.object(preview_store, "_clock", lambda: next(ticks)):
            with preview_store.store_io():
                self.switch_to_new()
        self.assert_new_setting_untouched()

    def test_make_parent_failure_does_not_mark_the_new_setting_unreachable(self):
        preview_store._available = True
        location = preview_store.current()

        def missing_marker(_path):
            self.switch_to_new()
            return None  # the folder holds no marker for the old setting

        dst = self.base / "new" / "key" / "sub" / "a_thumb.webp"
        with (
            patch.object(preview_location, "read_marker", missing_marker),
            patch.object(Path, "is_dir", lambda _path: True),
        ):
            with self.assertRaises(FileNotFoundError):
                preview_store.make_parent(dst, location)
        self.assert_new_setting_untouched()

    def test_note_failure_for_the_old_setting_is_ignored(self):
        self.switch_to_new()
        preview_store.note_failure(self.old)
        self.assert_new_setting_untouched()


class TestTheSettingInForceStillMarksUnreachable(StaleFailureCase):
    def test_a_failure_under_the_current_setting_marks_it_unreachable(self):
        with self.assertRaises(OSError):
            with preview_store.store_io():
                raise OSError("store failed")
        location = preview_store.current()
        self.assertFalse(location.available)
        self.assertEqual(location.problem, "unreachable")

    def test_note_failure_without_a_setting_marks_the_current_one(self):
        preview_store.note_failure()
        location = preview_store.current()
        self.assertFalse(location.available)
        self.assertEqual(location.problem, "unreachable")


if __name__ == "__main__":
    unittest.main()
