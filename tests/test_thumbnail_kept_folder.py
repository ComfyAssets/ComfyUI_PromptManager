"""An existing custom local thumbnail folder keeps working (#685 round 7).

Maintainer ruling 2026-12-13: a folder already in config.json that is not
the default or inside a listed root, and is a local path, stays in force
after the upgrade (the "kept folder"): thumbnails are read from it and
written to it as before. A network folder stays refused, and no request can
name the kept folder, or return to it once the setting moved away.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.modules.setdefault("server", MagicMock())

from py.api import preview_location as pl  # noqa: E402
from py.api import preview_store, thumbnail_roots  # noqa: E402
from py.api import thumbnail_move_files as files  # noqa: E402

try:
    from tests.test_api_images import make_png
    from tests.test_thumbnail_rejected_folder import LegacyCase, PathSpy
    from tests.test_thumbnail_round4 import link_dir, needs_symlinks
except ImportError:  # discovered with tests/ as the top-level directory
    from test_api_images import make_png
    from test_thumbnail_rejected_folder import LegacyCase, PathSpy
    from test_thumbnail_round4 import link_dir, needs_symlinks


class KeptCase(LegacyCase):
    def start(self):
        with patch.object(preview_store._probe, "start"):
            return self.use_legacy()


class TestAKeptLocalFolderKeepsWorking(KeptCase):
    def test_it_is_available_after_startup_and_a_restart(self):
        for _ in range(2):  # the second start is the restart
            location = self.start()
            self.assertEqual(
                (location.available, location.problem, location.path),
                (True, None, str(self.legacy)),
            )
            self.assertEqual(preview_store.trusted_folder(), str(self.legacy))

    def test_it_is_available_after_configure(self):
        location = preview_store.configure(self.value)
        self.assertEqual((location.available, location.problem), (True, None))

    def test_its_thumbnails_are_read_and_written(self):
        self.start()
        resolved = os.path.realpath(self.legacy)
        self.assertEqual(pl.require_allowed(str(self.legacy)), resolved)
        root = files.StoreRoot.folder(str(self.legacy))
        store = self.legacy / "output-0123abcd"
        root.check(str(store / "a_thumb.webp"))
        # The marker is rewritten in the hashed form like any folder's.
        with preview_store.write_lock:
            pl.write_marker(str(self.legacy), lambda marker: marker)
        text = (self.legacy / pl.MARKER_NAME).read_text(encoding="utf-8")
        self.assertNotIn(str(self.legacy), text)

    async def test_the_settings_say_it_is_kept(self):
        self.start()
        resp = await self.client.get("/prompt_manager/settings")
        body = (await resp.json())["thumbnail_location"]
        self.assertEqual(
            (body["available"], body["problem"], body["kept"]),
            (True, None, True),
        )
        self.assertEqual((body["root"], body["name"]), (None, None))

    async def test_an_allowed_folder_is_not_kept(self):
        self.folder.mkdir()
        marker_id = pl.init_folder(str(self.folder), created_by_pm=True)
        preview_store.configure(
            {"mode": "folder", "path": str(self.folder), "id": marker_id}
        )
        resp = await self.client.get("/prompt_manager/settings")
        body = (await resp.json())["thumbnail_location"]
        self.assertFalse(body["kept"])

    @needs_symlinks
    def test_it_is_unavailable_once_it_resolves_elsewhere(self):
        self.start()
        moved = Path(self.tmpdir) / "elsewhere"
        self.legacy.rename(moved)
        link_dir(self, self.legacy, moved)
        self.assertFalse(preview_store.refresh())
        with self.assertRaises(pl.NotAllowed):
            pl.require_allowed(str(self.legacy))

    @needs_symlinks
    def test_a_folder_that_is_a_link_is_not_kept(self):
        actual = Path(self.tmpdir) / "actual"
        self.legacy.rename(actual)
        link_dir(self, self.legacy, actual)
        location = self.start()
        self.assertEqual((location.available, location.problem), (False, "not-allowed"))


class TestAKeptNetworkFolderIsRefused(KeptCase):
    def test_a_unc_folder_is_never_looked_at(self):
        for spelling in ("//server/share/thumbs", "\\\\server\\share\\thumbs"):
            with self.subTest(spelling=spelling):
                self.value = dict(self.value, path=spelling)
                with PathSpy(spelling) as spy:
                    location = self.start()
                self.assertEqual(
                    (location.available, location.problem), (False, "not-allowed")
                )
                self.assertEqual(spy.calls, [])

    def test_a_mapped_network_drive_is_never_looked_at(self):
        legacy = str(self.legacy)
        with (
            patch.object(
                thumbnail_roots,
                "is_remote_drive",
                lambda path: os.path.abspath(path).startswith(legacy),
            ),
            PathSpy(self.legacy) as spy,
        ):
            location = self.start()
        self.assertEqual((location.available, location.problem), (False, "not-allowed"))
        self.assertEqual(spy.calls, [])
        with self.assertRaises(pl.NotAllowed):
            pl.require_allowed(legacy)


class TestARequestCannotChooseIt(KeptCase):
    async def test_a_request_cannot_name_it(self):
        self.start()
        with PathSpy(self.legacy) as spy:
            for location in (
                {"mode": "folder", "path": str(self.legacy)},
                {"mode": "folder", "root": "bogus", "name": "thumbs"},
            ):
                status, body = await self.plan(location)
                self.assertEqual(
                    (status, body["code"]), (400, "location-not-allowed"), location
                )
        self.assertEqual(spy.calls, [])

    async def test_moving_away_leaves_it_and_it_cannot_be_chosen_again(self):
        self.start()
        # A store made (and its key written) in the kept folder.
        store = Path(preview_store.ensure_store(str(self.output_dir), create=True))
        self.assertEqual(store.parent, self.legacy)
        make_png(store / "a_thumb.webp", size=(4, 4))
        status, plan = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual(status, 200, plan)
        self.assertTrue(plan["from"]["left_in_place"])
        before = {p: p.read_bytes() for p in self.legacy.rglob("*") if p.is_file()}
        _plan, job = await self.move({"mode": "folder", "root": "default"})
        self.assertEqual(job.state, "finished", job.log)
        self.assertIn("the old folder was left in place", job.status_line)
        after = {p: p.read_bytes() for p in self.legacy.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        # Its thumbnails were read: the one there is in the new folder.
        moved = Path(str(pl.default_folder())) / plan["sources"][0]["key"]
        self.assertTrue((moved / "a_thumb.webp").is_file(), job.log)
        await self.client.get("/prompt_manager/settings")
        self.assertEqual(after, before)
        with self.assertRaises(pl.NotAllowed):
            pl.require_allowed(str(self.legacy))
        with PathSpy(self.legacy) as spy:
            status, body = await self.plan({"mode": "folder", "path": str(self.legacy)})
        self.assertEqual((status, body["code"]), (400, "location-not-allowed"))
        self.assertEqual(spy.calls, [])

    def test_a_check_still_running_for_it_cannot_bring_it_back(self):
        """Review: a probe check that ends after the setting moved away
        records nothing that counts."""
        self.start()
        old_epoch = preview_store._epoch
        self.folder.mkdir()
        marker_id = pl.init_folder(str(self.folder), created_by_pm=True)
        preview_store.configure(
            {"mode": "folder", "path": str(self.folder), "id": marker_id}
        )
        self.assertIsNotNone(pl.settle_in_force(str(self.legacy), None, old_epoch))
        self.assertIsNone(pl.kept_folder(str(self.legacy)))
        with self.assertRaises(pl.NotAllowed):
            pl.require_allowed(str(self.legacy))

    def test_once_allowed_it_is_no_longer_kept(self):
        self.start()
        self.assertTrue(preview_store.is_kept())
        resolved = os.path.realpath(self.legacy)
        pl.settle_in_force(str(self.legacy), resolved, preview_store.epoch())
        self.assertFalse(preview_store.is_kept())

    async def test_moving_into_it_from_a_request_is_refused_at_start(self):
        """Only the setting in force is kept: never a request's target."""
        self.start()
        self.assertIsNone(pl.allowed_folder(str(self.legacy)))
        self.assertIsNotNone(pl.kept_folder(str(self.legacy)))
        self.assertIsNone(pl.kept_folder(str(self.legacy / "inner")))


if __name__ == "__main__":
    unittest.main()
