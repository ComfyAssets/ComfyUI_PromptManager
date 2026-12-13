"""What the server never looks at or touches (#685, review round 2).

- A configured thumbnail folder that is not allowed is never resolved,
  stat'ed, listed, read or written while moving away from it: path-specific
  spies count every filesystem call on it, reads included.
- Stores are named by their caller: a journal, a rollback or a cleanup
  never touches a folder that is not verifiably one of its stores.
- The package's import is text only, and a folder that does not answer
  never holds up the server loop.
- Every thumbnail job start needs a same-origin JSON request.
"""

import asyncio
import builtins
import json
import os
import sys
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.modules.setdefault("server", MagicMock())

from py.api import preview_location as pl  # noqa: E402
from py.api import preview_store, thumbnail_roots  # noqa: E402
from py.api import thumbnail_move_files as files  # noqa: E402
from py.config import PromptManagerConfig  # noqa: E402

try:
    from tests.test_api_images import make_png
    from tests.test_thumbnail_move import PLAN, START, MoveCase
    from tests.thumbnail_roots_fixture import on_mapped_drive, roots_for, same_origin
except ImportError:  # discovered with tests/ as the top-level directory
    from test_api_images import make_png
    from test_thumbnail_move import PLAN, START, MoveCase
    from thumbnail_roots_fixture import on_mapped_drive, roots_for, same_origin

WAIT = 10.0
WATCHED = (
    "os.lstat",
    "os.stat",
    "os.scandir",
    "os.listdir",
    "os.open",
    "os.mkdir",
    "os.makedirs",
    "os.rmdir",
    "os.unlink",
    "os.replace",
    "os.path.realpath",
)


class PathSpy:
    """Records every filesystem call whose path is *prefix* or below it."""

    def __init__(self, *prefixes):
        self.prefixes = [os.path.normcase(str(p)) for p in prefixes]
        self.calls = []
        self._stack = ExitStack()

    def _hit(self, value):
        try:
            text = os.path.normcase(os.fspath(value))
        except TypeError:
            return False
        if isinstance(text, bytes):
            return False
        return any(
            text == prefix or text.startswith(prefix + os.sep)
            for prefix in self.prefixes
        )

    def _wrap(self, name, real):
        def spy(*args, **kwargs):
            if args and self._hit(args[0]):
                self.calls.append((name, os.fspath(args[0])))
            return real(*args, **kwargs)

        return spy

    def __enter__(self):
        for name in WATCHED:
            module, attr = name.rsplit(".", 1)
            target = os.path if module == "os.path" else os
            real = getattr(target, attr)
            self._stack.enter_context(
                patch.object(target, attr, self._wrap(name, real))
            )
        self._stack.enter_context(
            patch.object(builtins, "open", self._wrap("open", builtins.open))
        )
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)


class LegacyCase(MoveCase):
    """A 3.8.0 move left the thumbnail folder outside the allowed folders.
    With *network*, that folder is on a mapped network drive: refused, not
    kept (#685 round 7: a local one keeps working)."""

    network = False

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.legacy = Path(self.tmpdir) / "legacy" / "thumbs"
        self.legacy.mkdir(parents=True)
        with patch.object(thumbnail_roots, "_roots", roots_for(self.legacy.parent)):
            marker_id = pl.init_folder(str(self.legacy), created_by_pm=True)
        make_png(self.legacy / "output-0123abcd" / "a_thumb.webp", size=(4, 4))
        self.value = {
            "mode": "folder",
            "path": str(self.legacy),
            "id": marker_id,
            "install": "install-a",
            "cleanup": [{"from": "folder", "folder": str(self.legacy), "stores": []}],
        }
        self.default = Path(pl.default_folder())
        if self.network:  # after it was written, as a 3.8.0 move did
            on_mapped_drive(self, self.legacy)

    def use_legacy(self):
        from py.config_store import get_config_store

        PromptManagerConfig.THUMBNAIL_LOCATION = self.value

        def mutate(config):
            config["thumbnails"] = {"location": self.value}
            return config

        get_config_store().commit(mutate, expected_revision=None)
        self.api.use_preview_location()
        return self.api.start_preview_location()


class TestNothingTouchesARejectedFolder(LegacyCase):
    """Review blocker 1 (round 2 item 1), for a network folder (round 7)."""

    network = True

    async def assert_untouched_move(self, target):
        with PathSpy(self.legacy) as spy:
            location = self.use_legacy()
            self.assertEqual(location.problem, "not-allowed")
            _plan, job = await self.move(target)
            self.assertEqual(job.state, "finished", job.log)
            await self.client.get("/prompt_manager/settings")
        self.assertEqual(spy.calls, [])

    async def test_moving_to_an_existing_default_never_looks_at_it(self):
        self.default.mkdir(parents=True)
        await self.assert_untouched_move({"mode": "folder", "root": "default"})

    async def test_moving_to_a_missing_default_never_looks_at_it(self):
        self.assertFalse(self.default.exists())
        await self.assert_untouched_move({"mode": "folder", "root": "default"})

    async def test_moving_to_a_listed_folder_never_looks_at_it(self):
        await self.assert_untouched_move(self.at(self.folder))

    async def test_moving_inside_each_source_never_looks_at_it(self):
        await self.assert_untouched_move({"mode": "source"})

    async def test_a_target_inside_it_is_refused_by_text_alone(self):
        inner = self.legacy / "inner"
        inner.mkdir()
        self.roots = allow = roots_for(self.tmpdir, self.output_dir, inner)
        with patch.object(thumbnail_roots, "_roots", allow):
            target = self.at(inner / "x")
            with PathSpy(self.legacy) as spy:
                self.use_legacy()
                status, body = await self.plan(target)
        self.assertEqual((status, body["code"]), (400, "location-inside-current"))
        self.assertEqual(spy.calls, [])


class TestStoresAreNamedByTheirCaller(MoveCase):
    """Review blocker 3 (round 2 item 3)."""

    def test_journal_entries_that_are_not_its_stores_are_left_and_kept(self):
        outside = Path(self.tmpdir) / "outside"
        make_png(outside / "x_thumb.webp", size=(4, 4))
        (outside / "a.pm-move-0123abcd.tmp").write_bytes(b"t")
        stray = Path(self.tmpdir) / "elsewhere" / "thumbnails"
        make_png(stray / "y_thumb.webp", size=(4, 4))
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal.write_text(
            json.dumps(
                {
                    "state": "copying",
                    "to": {"mode": "source", "path": None},
                    "stores": [str(outside), str(stray)],
                    "created_dirs": [str(outside), str(stray)],
                }
            ),
            encoding="utf-8",
        )
        preview_store.configure(
            {"mode": "folder", "path": str(self.folder), "id": "x"}, check=False
        )
        self.api._move_recovered = False
        with PathSpy(outside, stray) as spy:
            with self.assertLogs(self.api.logger, "WARNING") as logs:
                self.api.recover_thumbnail_move()
        self.assertEqual(spy.calls, [])
        self.assertTrue(any("incomplete" in line for line in logs.output))
        self.assertTrue(self.journal.exists())
        self.assertTrue((outside / "x_thumb.webp").exists())
        self.assertTrue((outside / "a.pm-move-0123abcd.tmp").exists())
        self.assertTrue((stray / "y_thumb.webp").exists())

    def test_a_rollback_removes_nothing_outside_its_stores(self):
        victim = Path(self.tmpdir) / "outside" / "a_thumb.webp"
        make_png(victim, size=(4, 4))
        empty = Path(self.tmpdir) / "outside" / "empty"
        empty.mkdir()
        plan = SimpleNamespace(to_folder=False, target={"mode": "source"})
        state = {
            "written": [(str(victim), files.StoreRoot.of_source(self.output_dir))],
            "created": [(str(empty), files.StoreRoot.of_source(self.output_dir))],
            "created_folder": False,
        }
        self.api._move_rollback(plan, state)
        self.assertTrue(victim.exists())
        self.assertTrue(empty.is_dir())

    def test_a_source_cleanup_touches_only_a_listed_sources_store(self):
        unlisted = Path(self.tmpdir) / "gone-source" / "thumbnails"
        make_png(unlisted / "z_thumb.webp", size=(4, 4))
        self.assertTrue(self.api._remove_store(unlisted, None, None))
        self.assertTrue((unlisted / "z_thumb.webp").exists())
        self.assertTrue(self.api._remove_store(self.old_store, None, None))
        self.assertFalse((self.old_store / "a_thumb.webp").exists())


class TestNeverOnTheLoopOrTheImport(MoveCase):
    """Round 2 item 5."""

    def test_the_import_reads_nothing_of_the_configured_folder(self):
        self.folder.mkdir()
        value = {"mode": "folder", "path": str(self.folder), "id": "x"}
        # The probe thread applies the rule later, off the import: held here
        # so the spy sees the import alone.
        with (
            patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value),
            patch.object(preview_store._probe, "start"),
        ):
            with PathSpy(self.folder) as spy:
                location = self.api.use_preview_location()
        self.assertEqual(spy.calls, [])
        self.assertEqual((location.mode, location.available), ("folder", False))

    async def test_a_folder_that_does_not_answer_never_holds_up_the_loop(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        release = threading.Event()
        self.addCleanup(release.set)
        real = os.path.realpath
        prefix = os.path.normcase(str(self.folder))

        def stuck(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)).startswith(prefix):
                release.wait(WAIT)
            return real(path, *args, **kwargs)

        with patch.object(os.path, "realpath", stuck):
            start = asyncio.ensure_future(
                self.post(
                    START, {"mode": "move", "token": plan["token"], "confirmed": True}
                )
            )
            await asyncio.sleep(0.1)
            self.assertFalse(start.done())
            other = await asyncio.wait_for(
                self.client.get("/prompt_manager/settings"), 2.0
            )
            self.assertEqual(other.status, 200)
            release.set()
            resp = await asyncio.wait_for(start, WAIT)
        self.assertEqual(resp.status, 202, await resp.text())
        await self.api._jobs.get((await resp.json())["job"]["id"]).task

    async def test_a_start_that_cannot_check_the_folder_in_time_is_refused(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        release = threading.Event()
        self.addCleanup(release.set)
        real = os.path.realpath
        prefix = os.path.normcase(str(self.folder))

        def stuck(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)).startswith(prefix):
                release.wait(WAIT)
            return real(path, *args, **kwargs)

        with (
            patch.object(os.path, "realpath", stuck),
            patch.object(pl, "VALIDATION_TIMEOUT", 0.2),
        ):
            resp = await self.post(
                START, {"mode": "move", "token": plan["token"], "confirmed": True}
            )
            release.set()
        body = await resp.json()
        self.assertEqual((resp.status, body["code"]), (409, "location-unavailable"))
        self.assertIsNone(self.api._jobs.active("thumbnails"))


class TestEveryThumbnailJobNeedsTheSameOrigin(MoveCase):
    """Round 2 item 7: checked at the route's entry, for every mode."""

    async def test_each_mode_is_refused_from_another_origin_or_as_text(self):
        for mode in ("missing", "rebuild", "convert", "prune", "move"):
            with self.subTest(mode=mode):
                body = {"mode": mode}
                resp = await self.client.post(START, json=body)
                self.assertEqual(resp.status, 403)
                resp = await self.client.post(
                    START, json=body, headers={"Origin": "http://evil.example"}
                )
                self.assertEqual(resp.status, 403)
                resp = await self.client.post(
                    START,
                    data="{not json",
                    headers={**same_origin(self.client), "Content-Type": "text/plain"},
                )
                self.assertEqual(resp.status, 415)
        self.assertIsNone(self.api._jobs.active("thumbnails"))

    async def test_the_pages_own_request_starts_a_job(self):
        resp = await self.post(START, {"mode": "missing"})
        self.assertEqual(resp.status, 202, await resp.text())
        await self.api._jobs.get((await resp.json())["job"]["id"]).task

    async def test_the_plan_route_is_checked_before_its_body(self):
        resp = await self.client.post(PLAN, data="{not json")
        self.assertEqual(resp.status, 403)


if __name__ == "__main__":
    unittest.main()


# ── review round 3 ────────────────────────────────────────────────────


class TestAValidFolderSurvivesStartup(MoveCase):
    """Round 3 item 1: import then the startup check, before any probe."""

    def start_with(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        marker_id = pl.init_folder(str(folder), created_by_pm=True)
        value = {"mode": "folder", "path": str(folder), "id": marker_id}
        with (
            patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value),
            patch.object(preview_store._probe, "start"),
        ):
            self.api.use_preview_location()
            return self.api.start_preview_location()

    def test_a_listed_folder_and_the_default_are_available(self):
        for folder in (self.folder, Path(pl.default_folder())):
            with self.subTest(folder=folder):
                location = self.start_with(folder)
                self.assertEqual((location.available, location.problem), (True, None))

    def test_an_unlisted_local_folder_is_kept(self):
        """Round 7: it keeps working (it was refused before the ruling)."""
        legacy = Path(self.tmpdir) / "legacy" / "thumbs"
        legacy.mkdir(parents=True)
        with patch.object(thumbnail_roots, "_roots", roots_for(legacy.parent)):
            marker_id = pl.init_folder(str(legacy), created_by_pm=True)
        value = {"mode": "folder", "path": str(legacy), "id": marker_id}
        with (
            patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value),
            patch.object(preview_store._probe, "start"),
        ):
            self.api.use_preview_location()
            location = self.api.start_preview_location()
        self.assertEqual((location.available, location.problem), (True, None))
        self.assertTrue(preview_store.is_kept())

    def test_an_unlisted_network_folder_is_not_allowed(self):
        legacy = Path(self.tmpdir) / "legacy" / "thumbs"
        legacy.mkdir(parents=True)
        on_mapped_drive(self, legacy)
        value = {"mode": "folder", "path": str(legacy), "id": "x"}
        with (
            patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value),
            patch.object(preview_store._probe, "start"),
        ):
            self.api.use_preview_location()
            location = self.api.start_preview_location()
        self.assertEqual((location.available, location.problem), (False, "not-allowed"))


class TestOtherValidatorsNeverLookAtIt(LegacyCase):
    """Round 3 item 2: source checks, source settings and Move library
    compare with a rejected (network) folder by text alone."""

    network = True

    async def test_source_and_library_checks_read_nothing_of_it(self):
        from py.api import library_location, sources

        self.use_legacy()
        with PathSpy(self.legacy) as spy:
            resp = await self.client.post(
                "/prompt_manager/settings/validate-source",
                json={"path": str(self.output_dir)},
            )
            self.assertEqual(resp.status, 200)
            self.assertIsNone(sources.source_problem(str(self.output_dir))[0])
            self.assertFalse(
                library_location._inside_thumbnail_folder(
                    str(Path(self.tmpdir) / "lib")
                )
            )
            # Overlaps are still found, by text.
            self.assertTrue(sources._holds_thumbnails(str(self.legacy / "x")))
            self.assertTrue(sources._holds_thumbnails(str(self.legacy.parent)))
            self.assertTrue(
                library_location._inside_thumbnail_folder(str(self.legacy / "lib"))
            )
        self.assertEqual(spy.calls, [])


class TestTheFolderInUseIsCheckedAgain(MoveCase):
    """Round 3 item 3: the rule runs again in the probe, before a prune and
    before a move reads the old stores."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.parent = Path(self.tmpdir) / "fast"
        self.parent.mkdir()
        self.roots = roots_for(self.tmpdir, self.output_dir, self.parent)
        patcher = patch.object(thumbnail_roots, "_roots", self.roots)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.inside = self.parent / "thumbs"

    def swap_parent_for_a_link(self):
        moved = Path(self.tmpdir) / "fast-real"
        self.parent.rename(moved)
        try:
            self.parent.symlink_to(moved, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks not permitted")
        return moved

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    async def test_a_root_turned_into_a_link_makes_the_folder_unavailable(self):
        _plan, job = await self.move(self.at(self.inside))
        self.assertEqual(job.state, "finished", job.log)
        self.assertTrue(preview_store.refresh())
        moved = self.swap_parent_for_a_link()
        self.assertFalse(preview_store.refresh())
        self.assertEqual(preview_store.current().problem, "not-allowed")
        self.assertEqual(self.api._prune_targets(), [])
        # Leaving it reads and removes nothing there.
        before = sorted(p.as_posix() for p in moved.rglob("*"))
        status, plan = await self.plan({"mode": "source"})
        self.assertEqual(status, 200, plan)
        self.assertTrue(plan["from"]["left_in_place"])
        _plan, job = await self.move({"mode": "source"})
        self.assertEqual(job.state, "finished", job.log)
        self.assertIn("the old folder was left in place", job.status_line)
        self.assertEqual(sorted(p.as_posix() for p in moved.rglob("*")), before)


class TestLinkedMetadataIsNeverFollowed(MoveCase):
    """Round 3 item 4."""

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    async def test_a_linked_marker_is_refused_without_reading_its_target(self):
        self.folder.mkdir()
        elsewhere = Path(self.tmpdir) / "elsewhere"
        elsewhere.mkdir()
        target = elsewhere / "marker.json"
        target.write_text(json.dumps({"id": "x", "keys": {}}), encoding="utf-8")
        try:
            (self.folder / pl.MARKER_NAME).symlink_to(target)
        except OSError:
            self.skipTest("symlinks not permitted")
        location = self.at(self.folder)
        with PathSpy(target) as spy:
            status, body = await self.plan(location)
            self.assertEqual(
                pl.folder_state(str(self.folder), "x")[:2], (False, "invalid")
            )
        self.assertEqual((status, body["code"]), (400, "location-not-allowed"))
        self.assertEqual(spy.calls, [])

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_free_space_is_never_measured_through_a_linked_key_folder(self):
        from py.api import thumbnail_move_plan as move_plan

        self.folder.mkdir()
        elsewhere = Path(self.tmpdir) / "other-disk"
        elsewhere.mkdir()
        key = self.folder / "output-0123abcd"
        try:
            key.symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks not permitted")
        # Round 4: the spy covers the link's own spelling and everything
        # below it, so a call that follows the link is caught too; only an
        # lstat of the link itself is allowed.
        statvfs = getattr(os, "statvfs", None)
        with PathSpy(elsewhere, key) as spy:
            with ExitStack() as stack:
                if statvfs is not None:  # shutil.disk_usage on POSIX
                    stack.enter_context(
                        patch.object(os, "statvfs", spy._wrap("os.statvfs", statvfs))
                    )
                for path in (key, key / "a"):
                    self.assertEqual(
                        move_plan._existing_real(path, self.folder), self.folder
                    )
                    move_plan._free(str(path), self.folder)
                    move_plan._volume(str(path), self.folder)
        following = [call for call in spy.calls if call != ("os.lstat", str(key))]
        self.assertEqual(following, [])

    def test_a_linked_lock_is_looked_at_with_lstat(self):
        self.folder.mkdir()
        lock = self.folder / pl.MARKER_LOCK_NAME
        lock.write_text("1", encoding="utf-8")
        with patch.object(os, "stat", side_effect=AssertionError("followed")):
            pl._break_stale_lock(str(lock))


class TestRecreateAndAdoptApplyEveryRule(MoveCase):
    """Round 3 item 5: a folder inside a source is refused by both."""

    async def test_a_served_folder_is_never_recreated_or_adopted(self):
        served = self.output_dir / "thumbs"
        served.mkdir()
        marker_id = pl.init_folder(str(served), created_by_pm=True)
        preview_store.configure(
            {"mode": "folder", "path": str(served), "id": marker_id}, check=False
        )
        served_marker = served / pl.MARKER_NAME
        served_marker.unlink()
        served.rmdir()
        resp = await self.post("/prompt_manager/images/thumbnails/location/recreate")
        self.assertEqual((await resp.json())["code"], "location-served")
        self.assertFalse(served.exists())
        served.mkdir()
        (served / pl.MARKER_NAME).write_text(
            json.dumps({"version": 1, "id": "other", "keys": {}}), encoding="utf-8"
        )
        resp = await self.post("/prompt_manager/images/thumbnails/location/adopt")
        self.assertEqual((await resp.json())["code"], "location-served")
        self.assertEqual(preview_store.setting().id, marker_id)


class TestCopyTemporaries(MoveCase):
    """Round 3 item 6: a temp name already taken is someone else's file."""

    def test_a_colliding_temp_name_is_left_as_it_is(self):
        self.folder.mkdir()
        source = Path(self.tmpdir) / "a_thumb.webp"
        source.write_bytes(b"new")
        destination = self.folder / "a_thumb.webp"
        taken = self.folder / "a_thumb.webp.pm-move-00000000.tmp"
        taken.write_bytes(b"theirs")
        with patch.object(files.secrets, "token_hex", lambda _n: "00000000"):
            with self.assertRaises(files.CopyFailed):
                files.copy_one(
                    source,
                    destination,
                    3,
                    0,
                    [],
                    within=files.StoreRoot.folder(self.folder),
                )
        self.assertEqual(taken.read_bytes(), b"theirs")
        self.assertFalse(destination.exists())


class TestNetworkChecksComeFirst(MoveCase):
    """Round 3 item 7."""

    def test_root_relative_windows_entries_are_refused(self):
        for entry in ("\\fast", "/fast", "\\\\?\\C:\\x"):
            with self.subTest(entry=entry):
                self.assertNotEqual(
                    thumbnail_roots._root_problem(entry, windows=True), None
                )
        self.assertEqual(
            thumbnail_roots._root_problem("\\fast", windows=True),
            "not an absolute path",
        )

    def test_the_drive_type_is_checked_before_the_folder(self):
        with patch.object(thumbnail_roots, "is_remote_drive", lambda _p: True):
            with PathSpy(self.tmpdir) as spy:
                with self.assertLogs("prompt_manager.thumbnails", "WARNING"):
                    roots = thumbnail_roots.load_roots(
                        {thumbnail_roots.ROOTS_ENV: str(self.tmpdir)}
                    )
                self.assertIsNone(pl.allowed_folder(str(self.folder)))
                self.assertIsNone(pl.allowed_folder(pl.default_folder()))
        self.assertEqual(roots, ())
        self.assertEqual(spy.calls, [])

    def test_a_resolved_remote_drive_is_refused(self):
        resolved = os.path.realpath(str(self.folder))
        with patch.object(thumbnail_roots, "is_remote_drive", lambda p: p == resolved):
            self.assertTrue(thumbnail_roots.on_network_share("C:\\x", resolved))


class TestSuperscriptDeviceNames(unittest.TestCase):
    """Round 3 item 9."""

    def test_superscript_device_digits_are_refused(self):
        for name in ("COM\u00b9", "lpt\u00b2", "com\u00b3.txt"):
            with self.subTest(name=name):
                self.assertEqual(
                    thumbnail_roots.name_problem(name), "location-invalid-name"
                )
        self.assertIsNone(thumbnail_roots.name_problem("com10"))
