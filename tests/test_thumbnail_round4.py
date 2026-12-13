"""Thumbnail folder confinement, review round 4 (#685).

- A startup check that did not finish keeps the folder pending: the full
  startup rules run again before it is ever available.
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.modules.setdefault("server", MagicMock())

from py.api import preview_location as pl  # noqa: E402
from py.api import preview_store  # noqa: E402
from py.config import PromptManagerConfig  # noqa: E402

try:
    from tests.test_thumbnail_move import MoveCase
except ImportError:  # discovered with tests/ as the top-level directory
    from test_thumbnail_move import MoveCase


def first_call_times_out(real):
    """*real*, except that its first call raises TimeoutError."""
    calls = []

    def fake(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise TimeoutError("slow")
        return real(*args, **kwargs)

    return fake


class TestAStartupTimeoutKeepsTheStartupRules(MoveCase):
    """Item 1: a transient failure of the first full check leaves the folder
    pending; neither the probe nor a later refresh publishes it available
    before the full startup check passed."""

    def start_with(self, folder, *, slow=True):
        folder.mkdir(parents=True, exist_ok=True)
        marker_id = pl.init_folder(str(folder), created_by_pm=True)
        value = {"mode": "folder", "path": str(folder), "id": marker_id}
        patcher = patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value)
        patcher.start()
        self.addCleanup(patcher.stop)
        real = pl.allowed_folder_within
        with patch.object(preview_store._probe, "start"):
            self.api.use_preview_location()
            # The import's probe runs before the startup check.
            self.assertFalse(preview_store.refresh())
            self.assertFalse(preview_store.current().available)
            with patch.object(
                pl,
                "allowed_folder_within",
                first_call_times_out(real) if slow else real,
            ):
                return self.api.start_preview_location()

    def test_a_served_folder_stays_refused_after_a_timeout(self):
        served = self.output_dir / "thumbs"
        location = self.start_with(served)
        self.assertFalse(location.available)
        self.assertFalse(preview_store.refresh())
        location = preview_store.current()
        self.assertEqual((location.available, location.problem), (False, "invalid"))
        self.assertFalse(preview_store.refresh())

    def test_an_allowed_folder_recovers_after_a_timeout(self):
        location = self.start_with(self.folder)
        self.assertEqual((location.available, location.problem), (False, "unreachable"))
        self.assertTrue(preview_store.refresh())
        self.assertEqual(preview_store.current().problem, None)

    def test_a_startup_check_that_cannot_finish_stays_pending(self):
        location = self.start_with(self.folder, slow=False)
        self.assertTrue(location.available)
        served = self.output_dir / "thumbs"
        real = pl.location_problem
        with patch.object(pl, "location_problem", first_call_times_out(real)):
            location = self.start_with(served, slow=False)
            self.assertEqual(
                (location.available, location.problem), (False, "unreachable")
            )
            self.assertFalse(preview_store.refresh())
        self.assertEqual(preview_store.current().problem, "invalid")


if __name__ == "__main__":
    unittest.main()
