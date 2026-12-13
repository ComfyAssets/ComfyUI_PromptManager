"""An existing custom local thumbnail folder keeps working (#685 round 7).

Maintainer ruling 2026-12-13: a folder already in config.json that is not
the default or inside a listed root, and is a local path, stays in force
after the upgrade (the "kept folder"): thumbnails are read from it and
written to it as before. A network folder stays refused, and no request can
name the kept folder, or return to it once the setting moved away.
"""

import asyncio
import dataclasses
import json
import os
import shutil
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.modules.setdefault("server", MagicMock())

from py.api import preview_location as pl  # noqa: E402
from py.api import preview_store, thumbnail_roots  # noqa: E402
from py.api import thumbnail_move_files as files  # noqa: E402
from py.config import PromptManagerConfig  # noqa: E402

try:
    from tests.test_api_images import make_png
    from tests.test_thumbnail_rejected_folder import LegacyCase, PathSpy
    from tests.test_thumbnail_move import START
    from tests.test_thumbnail_round4 import link_dir, needs_symlinks
except ImportError:  # discovered with tests/ as the top-level directory
    from test_api_images import make_png
    from test_thumbnail_rejected_folder import LegacyCase, PathSpy
    from test_thumbnail_move import START
    from test_thumbnail_round4 import link_dir, needs_symlinks

RECREATE = "/prompt_manager/images/thumbnails/location/recreate"
ADOPT = "/prompt_manager/images/thumbnails/location/adopt"
WAIT = 10.0


class KeptCase(LegacyCase):
    def start(self):
        with patch.object(preview_store._probe, "start"):
            return self.use_legacy()

    async def wait_for(self, event):
        loop = asyncio.get_running_loop()
        self.assertTrue(await loop.run_in_executor(None, event.wait, WAIT))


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

    def test_an_old_source_entry_is_found_and_rewritten_hashed(self):
        """Review 6: a 3.8.0 marker entry for a gallery source is matched in
        the kept folder and rewritten with the three hashes."""
        source = str(self.output_dir)
        identity = os.path.normcase(os.path.realpath(source))
        dev_ino = list(pl.file_identity(source))
        marker_file = self.legacy / pl.MARKER_NAME
        raw = json.loads(marker_file.read_text(encoding="utf-8"))
        raw["keys"] = {
            "output-0123abcd": {
                "path": source,
                "identity": identity,
                "dev_ino": dev_ino,
                "install": "install-a",
            }
        }
        marker_file.write_text(json.dumps(raw), encoding="utf-8")
        self.start()
        store = preview_store.ensure_store(source)
        self.assertEqual(Path(store), self.legacy / "output-0123abcd")
        with preview_store.write_lock:
            pl.write_marker(str(self.legacy), lambda marker: None)
        text = marker_file.read_text(encoding="utf-8")
        self.assertNotIn(source, text)
        entry = json.loads(text)["keys"]["output-0123abcd"]
        self.assertEqual(entry, pl.marker_entry(source, identity, dev_ino, "install-a"))
        self.assertEqual(
            set(entry), {"path_hash", "identity_hash", "dev_ino_hash", "install"}
        )
        keys = pl.read_marker(str(self.legacy))["keys"]
        self.assertEqual(
            pl.find_key(keys, source, identity, tuple(dev_ino)), "output-0123abcd"
        )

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
    def test_it_is_unavailable_once_only_its_parent_resolves_elsewhere(self):
        """Review 6: the folder itself stays a real folder; only a parent
        link is pointed elsewhere, so only the resolution changes."""
        via = Path(self.tmpdir) / "via"
        link_dir(self, via, self.legacy.parent)
        spelled = via / self.legacy.name
        self.value = dict(self.value, path=str(spelled))
        location = self.start()
        self.assertEqual((location.available, location.problem), (True, None))
        other = Path(self.tmpdir) / "other"
        (other / self.legacy.name).mkdir(parents=True)
        via.unlink()
        link_dir(self, via, other)
        self.assertFalse(pl.is_link_like(str(spelled)))
        self.assertFalse(preview_store.refresh())
        self.assertEqual(preview_store.current().problem, "not-allowed")
        with self.assertRaises(pl.NotAllowed):
            pl.require_allowed(str(spelled))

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

    def test_a_device_path_or_a_refused_form_is_not_allowed_unlooked_at(self):
        """Review 6: every form the text rules refuse gets the same status."""
        for spelling in (
            "\\\\?\\C:\\thumbs",
            "//./C:/thumbs",
            "\\\\?\\UNC\\server\\share",
            "relative/thumbs",
        ):
            with self.subTest(spelling=spelling):
                self.value = dict(self.value, path=spelling)
                with PathSpy(spelling, os.path.abspath(spelling)) as spy:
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
        """Only the setting in force is kept, never a move's target: a plan
        that names it (here put in by hand, as no request can) is refused by
        the real start guard, and nothing is written there."""
        self.start()
        self.assertIsNotNone(pl.kept_folder(str(self.legacy)))
        status, plan = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual(status, 200, plan)
        token = plan["token"]
        reviewed = self.api._move_plans[token]
        self.api._move_plans[token] = dataclasses.replace(
            reviewed,
            target={**reviewed.target, "path": str(self.legacy)},
            target_resolved=os.path.realpath(self.legacy),
            target_default=False,
        )
        before = {p: p.read_bytes() for p in self.legacy.rglob("*") if p.is_file()}
        resp = await self.post(
            START, {"mode": "move", "token": token, "confirmed": True}
        )
        body = await resp.json()
        self.assertEqual((resp.status, body["code"]), (400, "location-not-allowed"))
        after = {p: p.read_bytes() for p in self.legacy.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertEqual(preview_store.setting().path, str(self.legacy))


class TestFolderActionsAndMovesTakeTurns(KeptCase):
    """Review 6 B1: Recreate folder and Use this folder take the move's
    admission from their first check to their publication, so neither can
    undo a move or be undone by one; a stale commit is refused."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.start()
        self.old_id = self.value["id"]

    def paused(self, name):
        """Pause ``self.api.<name>`` (run on a worker) until released."""
        entered, release = threading.Event(), threading.Event()
        real = getattr(self.api, name)

        def wrapper(*args, **kwargs):
            entered.set()
            release.wait(WAIT)
            return real(*args, **kwargs)

        patcher = patch.object(self.api, name, wrapper)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(release.set)
        return entered, release

    def assert_in_force(self, folder, marker_id, *, kept):
        stored = self.config()["thumbnails"]["location"]
        setting = preview_store.setting()
        self.assertEqual((stored["path"], stored["id"]), (str(folder), marker_id))
        self.assertEqual((setting.path, setting.id), (str(folder), marker_id))
        self.assertEqual(pl.read_marker(str(folder))["id"], marker_id)
        self.assertEqual(preview_store.is_kept(), kept)

    def make_missing(self):
        shutil.rmtree(self.legacy)
        self.assertFalse(preview_store.refresh())

    async def action_first(self, url):
        status, plan = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual(status, 200, plan)
        entered, release = self.paused("_startup_rules")
        action = asyncio.ensure_future(self.post(url))
        await self.wait_for(entered)
        resp = await self.post(
            START, {"mode": "move", "token": plan["token"], "confirmed": True}
        )
        self.assertEqual((resp.status, (await resp.json())["code"]), (409, "busy"))
        release.set()
        resp = await action
        self.assertEqual(resp.status, 200, await resp.text())
        return pl.read_marker(str(self.legacy))["id"]

    async def test_adopt_first_then_the_move_is_refused(self):
        marker_id = await self.action_first(ADOPT)
        self.assertEqual(marker_id, self.old_id)
        self.assert_in_force(self.legacy, self.old_id, kept=True)

    async def test_recreate_first_then_the_move_is_refused(self):
        self.make_missing()
        marker_id = await self.action_first(RECREATE)
        self.assertNotEqual(marker_id, self.old_id)
        self.assert_in_force(self.legacy, marker_id, kept=True)

    async def move_first(self, url):
        status, plan = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual(status, 200, plan)
        entered, release = self.paused("_move_switch")
        resp = await self.post(
            START, {"mode": "move", "token": plan["token"], "confirmed": True}
        )
        body = await resp.json()
        self.assertEqual(resp.status, 202, body)
        await self.wait_for(entered)
        refused = await self.post(url)
        self.assertEqual(
            (refused.status, (await refused.json())["code"]), (409, "busy")
        )
        release.set()
        job = self.api._jobs.get(body["job"]["id"])
        await job.task
        self.assertEqual(job.state, "finished", job.log)
        default = Path(str(pl.default_folder()))
        self.assert_in_force(default, pl.read_marker(str(default))["id"], kept=False)
        self.assertIsNone(pl.kept_folder(str(self.legacy)))

    async def test_a_move_first_refuses_adopt(self):
        await self.move_first(ADOPT)
        self.assertEqual(pl.read_marker(str(self.legacy))["id"], self.old_id)

    async def test_a_move_first_refuses_recreate(self):
        self.make_missing()
        await self.move_first(RECREATE)
        self.assertFalse(self.legacy.exists())

    async def test_an_unchanged_spelling_variant_is_not_stale(self):
        """Review 7: a stored folder with a trailing or a repeated separator
        is the same location as the parsed one (Recreate and Use this folder
        both save their id)."""
        legacy = str(self.legacy)
        head, tail = os.path.split(legacy)
        for spelling in (legacy + os.sep, head + os.sep + os.sep + tail):
            with self.subTest(spelling=spelling):
                self.value = dict(self.value, path=spelling)
                self.start()
                resp = await self.post(ADOPT)
                self.assertEqual(resp.status, 200, await resp.text())
                self.assertEqual(
                    self.config()["thumbnails"]["location"]["id"], self.old_id
                )
                self.make_missing()
                resp = await self.post(RECREATE)
                self.assertEqual(resp.status, 200, await resp.text())
                new_id = pl.read_marker(legacy)["id"]
                self.assertNotEqual(new_id, self.old_id)
                self.assertEqual(self.config()["thumbnails"]["location"]["id"], new_id)
                self.assertEqual(preview_store.setting().id, new_id)
                self.value = dict(self.value, id=new_id)
                self.old_id = new_id

    async def cancelled_while(self, paused_name, action_name):
        """Review 7 B2: cancel the handler's await while its worker is paused
        at *paused_name*; the turn is held until the worker exits."""
        status, plan = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual(status, 200, plan)
        entered, release = self.paused(paused_name)
        task = asyncio.ensure_future(
            self.api._folder_action("Folder action", getattr(self.api, action_name))
        )
        await self.wait_for(entered)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        status, body = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual((status, body["code"]), (409, "busy"))
        resp = await self.post(
            START, {"mode": "move", "token": plan["token"], "confirmed": True}
        )
        self.assertEqual((resp.status, (await resp.json())["code"]), (409, "busy"))
        release.set()
        for _ in range(int(WAIT / 0.01)):
            if self.api._jobs.active("thumbnails") is None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNone(self.api._jobs.active("thumbnails"))
        _plan, job = await self.move({"mode": "folder", "root": "default"})
        self.assertEqual(job.state, "finished", job.log)
        default = Path(str(pl.default_folder()))
        self.assert_in_force(default, pl.read_marker(str(default))["id"], kept=False)

    async def test_a_cancelled_recreate_holds_its_turn_before_mkdir(self):
        self.make_missing()
        await self.cancelled_while("_startup_rules", "_recreate_folder")
        # The worker finished after the cancel, before the move was admitted.
        self.assertTrue(self.legacy.is_dir())

    async def test_a_cancelled_recreate_holds_its_turn_before_commit(self):
        self.make_missing()
        await self.cancelled_while("_commit_location_id", "_recreate_folder")

    async def test_a_cancelled_adopt_holds_its_turn_before_commit(self):
        await self.cancelled_while("_commit_location_id", "_adopt_folder")

    def test_a_stale_commit_is_refused_and_keeps_the_cleanup(self):
        validated = preview_store.setting()
        self.folder.mkdir()
        marker_id = pl.init_folder(str(self.folder), created_by_pm=True)
        cleanup = [{"from": "folder", "folder": None, "stores": [], "install": "x"}]
        moved = {
            "mode": "folder",
            "path": str(self.folder),
            "id": marker_id,
            "install": "install-a",
            "cleanup": cleanup,
        }
        from py.config_store import get_config_store

        def mutate(config):
            config["thumbnails"] = {"location": moved}
            return config

        get_config_store().commit(mutate, expected_revision=None)
        preview_store.configure(moved)
        code = self.api._commit_location_id("stale-id", validated)
        self.assertEqual(code, "location-changed")
        self.assertEqual(self.config()["thumbnails"]["location"], moved)
        self.assertEqual(preview_store.setting().id, marker_id)
        # The one in force commits, with the cleanup on disk kept.
        self.assertIsNone(
            self.api._commit_location_id(marker_id, preview_store.setting())
        )
        self.assertEqual(self.config()["thumbnails"]["location"]["cleanup"], cleanup)


class TestStartupPublishesBeforeMoves(KeptCase):
    """Review 7 B1: the package's two startup paths (the startup thread and
    the server's startup hook) admit no move or folder action until the
    thread has put the configured location in force, so it can never
    publish an old setting over a move that finished meanwhile."""

    async def test_a_move_in_the_startup_window_is_refused_then_wins(self):
        from py.config_store import get_config_store

        PromptManagerConfig.THUMBNAIL_LOCATION = self.value

        def mutate(config):
            config["thumbnails"] = {"location": self.value}
            return config

        get_config_store().commit(mutate, expected_revision=None)
        self.api._move_recovered = False  # as the package starts
        self.api.use_preview_location()  # the import
        entered, release = threading.Event(), threading.Event()
        real = self.api._thumbnail_location_context

        def paused():
            if not entered.is_set():  # the startup thread's call only
                entered.set()
                release.wait(WAIT)
            return real()

        def startup():  # the package's startup thread
            self.api.start_preview_location()
            self.api.recover_thumbnail_move()

        loop = asyncio.get_running_loop()
        with (
            patch.object(self.api, "_thumbnail_location_context", paused),
            patch.object(preview_store._probe, "start"),
        ):
            thread = loop.run_in_executor(None, startup)
            await self.wait_for(entered)
            # The server's startup hook runs meanwhile.
            finishing = asyncio.ensure_future(self.api.finish_thumbnail_move())
            status, plan = await self.plan({"mode": "folder", "root": "default"})
            self.assertEqual(status, 200, plan)
            resp = await self.post(
                START, {"mode": "move", "token": plan["token"], "confirmed": True}
            )
            body = await resp.json()
            self.assertEqual((resp.status, body.get("code")), (409, "busy"), body)
            for url in (ADOPT, RECREATE):
                resp = await self.post(url)
                self.assertEqual(
                    (resp.status, (await resp.json())["code"]), (409, "busy"), url
                )
            release.set()
            await thread
            # The hook starts "Move thumbnails (finishing)" for the stored
            # cleanup entry and returns it; it ends on its own (as at a real
            # start). Wait for its end before the next move is planned.
            finishing_job = await finishing
            self.assertIsNotNone(finishing_job)
            await asyncio.wait_for(finishing_job.task, WAIT)
            self.assertEqual(finishing_job.state, "finished", finishing_job.log)
            self.assertEqual(preview_store.setting().path, str(self.legacy))
            self.assertTrue(preview_store.is_kept())
            _plan, job = await self.move({"mode": "folder", "root": "default"})
        self.assertEqual(job.state, "finished", job.log)
        default = Path(str(pl.default_folder()))
        marker_id = pl.read_marker(str(default))["id"]
        stored = self.config()["thumbnails"]["location"]
        setting = preview_store.setting()
        self.assertEqual((stored["path"], stored["id"]), (str(default), marker_id))
        self.assertEqual((setting.path, setting.id), (str(default), marker_id))
        self.assertFalse(preview_store.is_kept())
        self.assertIsNone(pl.kept_folder(str(self.legacy)))
        store = Path(preview_store.ensure_store(str(self.output_dir), create=True))
        self.assertEqual(store.parent, default)


if __name__ == "__main__":
    unittest.main()
