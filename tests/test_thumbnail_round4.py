"""Thumbnail folder confinement, review round 4 (#685).

- A startup check that did not finish keeps the folder pending: the full
  startup rules run again before it is ever available.
- A key folder that is a link is refused before anything follows it.
- Recovery never walks through a link a journal names.
- The move copies only regular files, and checks the old store root again
  when it starts.
- A rejected folder setting and an allowed folder holding its marker are
  the same store: never "left in place".
- Windows device names: console names and spaces before the extension.
- A listed root with a trailing separator; a listed root that is missing
  for a while is an outage, not a refusal.
"""

import json
import ntpath
import os
import posixpath
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.modules.setdefault("server", MagicMock())

from py.api import preview_location as pl  # noqa: E402
from py.api import preview_store, thumbnail_roots  # noqa: E402
from py.config import PromptManagerConfig  # noqa: E402

try:
    from tests.test_api_images import make_png
    from tests.test_thumbnail_move import START, MoveCase
    from tests.test_thumbnail_rejected_folder import (
        LegacyCase,
        PathSpy,
        on_mapped_drive,
    )
    from tests.thumbnail_roots_fixture import allow_thumbnail_parents
except ImportError:  # discovered with tests/ as the top-level directory
    from test_api_images import make_png
    from test_thumbnail_move import START, MoveCase
    from test_thumbnail_rejected_folder import LegacyCase, PathSpy, on_mapped_drive
    from thumbnail_roots_fixture import allow_thumbnail_parents

needs_symlinks = unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")


class FollowSpy(PathSpy):
    """Every call that follows *link* (anything but an lstat of the link
    itself, anything below it) or reaches one of *targets*."""

    def __init__(self, link, *targets):
        super().__init__(link, *targets)
        self.link = os.path.normcase(str(link))
        if hasattr(os, "statvfs"):  # shutil.disk_usage on POSIX
            self._stack.enter_context(
                patch.object(os, "statvfs", self._wrap("os.statvfs", os.statvfs))
            )

    def following(self):
        return [
            (name, path)
            for name, path in self.calls
            if not (name == "os.lstat" and os.path.normcase(path) == self.link)
        ]


def link_dir(case, link, target):
    try:
        Path(link).symlink_to(target, target_is_directory=True)
    except OSError:
        case.skipTest("symlinks not permitted")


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


class TestWalkDown(unittest.TestCase):
    @needs_symlinks
    def test_nothing_below_a_link_is_looked_up(self):
        import tempfile

        base = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, base)
        (base / "real" / "sub").mkdir(parents=True)
        elsewhere = base.parent / (base.name + "-elsewhere")
        elsewhere.mkdir()
        self.addCleanup(elsewhere.rmdir)
        link_dir(self, base / "key", elsewhere)
        with FollowSpy(base / "key", elsewhere) as spy:
            deepest, linked = pl.walk_down(base, base / "key" / "a" / "b")
        self.assertEqual((deepest, linked), (base, base / "key"))
        self.assertEqual(spy.following(), [])
        self.assertEqual(
            pl.walk_down(base, base / "real" / "sub" / "x"),
            (base / "real" / "sub", None),
        )
        self.assertEqual(pl.walk_down(base, base / "missing" / "x"), (base, None))
        self.assertEqual(pl.first_link(base, base.parent / "x"), base.parent / "x")


class TestALinkedKeyFolderIsRefused(MoveCase):
    """Item 2: a key folder already there as a link is refused before
    anything follows it, at the review and again at the start."""

    async def key_of_the_move(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        self.folder.mkdir(exist_ok=True)
        pl.init_folder(str(self.folder), created_by_pm=True)
        return self.folder / plan["sources"][0]["key"]

    @needs_symlinks
    async def test_the_review_refuses_a_linked_key_without_following_it(self):
        key = await self.key_of_the_move()
        for name in ("elsewhere", "inside"):
            with self.subTest(target=name):
                # A link back inside the thumbnail folder is refused too.
                target = (
                    Path(self.tmpdir) / "elsewhere"
                    if name == "elsewhere"
                    else self.folder / "inside"
                )
                target.mkdir()
                make_png(target / "a_thumb.webp", size=(4, 4))
                link_dir(self, key, target)
                with FollowSpy(key, target) as spy:
                    status, body = await self.plan(self.at(self.folder))
                self.assertEqual((status, body["code"]), (409, "location-linked-store"))
                self.assertEqual(spy.following(), [])
                key.unlink()

    @needs_symlinks
    async def test_a_link_planted_after_the_review_is_refused_at_the_start(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        self.folder.mkdir(exist_ok=True)
        key = self.folder / plan["sources"][0]["key"]
        elsewhere = Path(self.tmpdir) / "elsewhere"
        elsewhere.mkdir()
        link_dir(self, key, elsewhere)
        with FollowSpy(key, elsewhere) as spy:
            resp = await self.post(
                START, {"mode": "move", "token": plan["token"], "confirmed": True}
            )
            body = await resp.json()
        self.assertEqual((resp.status, body["code"]), (409, "location-linked-store"))
        self.assertEqual(spy.following(), [])
        # Nothing was committed: the old previews are all still there.
        self.assertTrue((self.old_store / "a_thumb.webp").is_file())
        self.assertTrue((self.old_store / "sub" / "b_thumb.webp").is_file())
        self.assertEqual(list(elsewhere.iterdir()), [])

    @needs_symlinks
    async def test_a_linked_source_store_is_refused_on_the_way_back(self):
        _plan, job = await self.move(self.at(self.folder))
        self.assertEqual(job.state, "finished", job.log)
        store = self.output_dir / "thumbnails"
        if store.exists():
            __import__("shutil").rmtree(store)
        elsewhere = Path(self.tmpdir) / "elsewhere"
        elsewhere.mkdir()
        link_dir(self, store, elsewhere)
        with FollowSpy(store, elsewhere) as spy:
            status, body = await self.plan({"mode": "source"})
        self.assertEqual((status, body["code"]), (409, "location-linked-store"))
        self.assertEqual(spy.following(), [])

    @needs_symlinks
    def test_prune_and_cleanup_never_follow_a_linked_key(self):
        from py.api.thumbnail_prune import ThumbnailPruneMixin

        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        elsewhere = Path(self.tmpdir) / "elsewhere"
        elsewhere.mkdir()
        make_png(elsewhere / "a_thumb.webp", size=(4, 4))
        key = self.folder / "output-0123abcd"
        link_dir(self, key, elsewhere)
        with FollowSpy(key, elsewhere) as spy:
            self.assertEqual(ThumbnailPruneMixin._prune_store(key), (0, 0))
            self.api._remove_store(key, str(self.folder), job=None)
            ThumbnailPruneMixin._forget_key(str(self.folder), "output-0123abcd", key)
        self.assertEqual(spy.following(), [])
        self.assertTrue((elsewhere / "a_thumb.webp").is_file())


class TestRecoveryNeverWalksThroughALink(MoveCase):
    """Item 3: a store or created folder a journal names that is a link is
    refused before isdir or a walk; the recovery stays incomplete."""

    def recover(self, target, entry, *watched, link=None):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal.write_text(
            json.dumps(
                {
                    "state": "copying",
                    "to": target,
                    "stores": [str(entry)],
                    "created_dirs": [str(entry)],
                }
            ),
            encoding="utf-8",
        )
        self.api._move_recovered = False
        with FollowSpy(link or entry, *watched) as spy:
            with self.assertLogs(self.api.logger, "WARNING") as logs:
                self.api.recover_thumbnail_move()
        self.assertEqual(spy.following(), [])
        self.assertTrue(any("incomplete" in line for line in logs.output))
        self.assertTrue(self.journal.exists())

    @needs_symlinks
    def test_a_linked_key_folder_is_refused(self):
        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        sibling = self.folder / "other-0123abcd"
        make_png(sibling / "a_thumb.webp", size=(4, 4))
        (sibling / "a.pm-move-0123abcd.tmp").write_bytes(b"t")
        key = self.folder / "output-0123abcd"
        link_dir(self, key, sibling)
        self.recover({"mode": "folder", "path": str(self.folder)}, key, sibling)
        self.assertTrue((sibling / "a_thumb.webp").is_file())
        self.assertTrue((sibling / "a.pm-move-0123abcd.tmp").is_file())

    @needs_symlinks
    def test_a_linked_source_store_is_refused(self):
        import shutil

        shutil.rmtree(self.old_store)
        elsewhere = Path(self.tmpdir) / "elsewhere"
        make_png(elsewhere / "a_thumb.webp", size=(4, 4))
        (elsewhere / "a.pm-move-0123abcd.tmp").write_bytes(b"t")
        link_dir(self, self.old_store, elsewhere)
        # The switch to the folder happened: the journal is not yet true.
        preview_store.configure(
            {"mode": "folder", "path": str(self.folder), "id": "x"}, check=False
        )
        self.recover({"mode": "source", "path": None}, self.old_store, elsewhere)
        self.assertTrue((elsewhere / "a_thumb.webp").is_file())
        self.assertTrue((elsewhere / "a.pm-move-0123abcd.tmp").is_file())

    @needs_symlinks
    def test_a_non_canonical_spelling_is_refused(self):
        # Review 4: a trailing separator made lstat follow the link.
        import shutil

        shutil.rmtree(self.old_store)
        elsewhere = Path(self.tmpdir) / "elsewhere"
        (elsewhere / "a.pm-move-0123abcd.tmp").parent.mkdir(parents=True)
        (elsewhere / "a.pm-move-0123abcd.tmp").write_bytes(b"t")
        link_dir(self, self.old_store, elsewhere)
        preview_store.configure(
            {"mode": "folder", "path": str(self.folder), "id": "x"}, check=False
        )
        self.recover(
            {"mode": "source", "path": None},
            str(self.old_store) + os.sep,
            elsewhere,
        )
        self.assertTrue((elsewhere / "a.pm-move-0123abcd.tmp").is_file())

    @needs_symlinks
    def test_a_refused_entry_below_a_valid_store_keeps_the_journal(self):
        # Review 5: a linked temp below a real key is refused, and the
        # recovery is incomplete (the journal stays).
        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        key = self.folder / "output-0123abcd"
        key.mkdir()
        outside = Path(self.tmpdir) / "outside.bin"
        outside.write_bytes(b"theirs")
        temp = key / "a.pm-move-0123abcd.tmp"
        temp.symlink_to(outside)
        self.recover(
            {"mode": "folder", "path": str(self.folder)}, key, outside, link=temp
        )
        self.assertTrue(os.path.lexists(temp))
        self.assertEqual(outside.read_bytes(), b"theirs")

    def test_a_refused_marker_keeps_the_journal(self):
        from py.api import thumbnail_move_files as files

        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        marker = self.folder / pl.MARKER_NAME
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal.write_text(
            json.dumps(
                {
                    "state": "copying",
                    "to": {"mode": "folder", "path": str(self.folder)},
                    "stores": [],
                    "created_dirs": [],
                    "created_folder": True,
                }
            ),
            encoding="utf-8",
        )
        self.api._move_recovered = False
        real = files._confined
        with patch.object(
            files,
            "_confined",
            lambda path, root: False if Path(path) == marker else real(path, root),
        ):
            with self.assertLogs(self.api.logger, "WARNING") as logs:
                self.api.recover_thumbnail_move()
        self.assertTrue(any("incomplete" in line for line in logs.output))
        self.assertTrue(self.journal.exists())
        self.assertTrue(marker.exists())

    def test_a_confinement_failure_keeps_the_journal(self):
        from py.api import thumbnail_move_files as files

        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        key = self.folder / "output-0123abcd"
        key.mkdir()
        with patch.object(files, "_confined", lambda *_a, **_k: False):
            self.recover({"mode": "folder", "path": str(self.folder)}, key)


class TestTheCopyInputIsARealFile(MoveCase):
    """Item 4: ``copy_one`` refuses a source that is a link or not a
    regular file, without following it; the old store root is checked again
    at the start in both directions."""

    async def start(self, plan):
        resp = await self.post(
            START, {"mode": "move", "token": plan["token"], "confirmed": True}
        )
        return resp.status, await resp.json()

    @needs_symlinks
    async def test_a_preview_swapped_for_a_link_is_never_read(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        preview = self.old_store / "a_thumb.webp"
        sample = Path(self.tmpdir) / "unrelated.bin"
        sample.write_bytes(b"S" * preview.stat().st_size)
        preview.unlink()
        preview.symlink_to(sample)
        with FollowSpy(preview, sample) as spy:
            status, body = await self.start(plan)
            self.assertEqual(status, 202, body)
            job = self.api._jobs.get(body["job"]["id"])
            await job.task
        self.assertEqual(spy.following(), [])
        copied = self.folder / plan["sources"][0]["key"] / "a_thumb.webp"
        self.assertFalse(copied.exists())
        self.assertTrue(sample.read_bytes().startswith(b"S"))

    def test_copy_one_refuses_a_link_or_a_special_file(self):
        from py.api import thumbnail_move_files as files

        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        within = files.StoreRoot.folder(str(self.folder))
        destination = self.folder / "output-0123abcd" / "a_thumb.webp"
        destination.parent.mkdir()
        cases = {"a folder": self.old_store / "sub"}
        if hasattr(os, "symlink"):
            link = self.old_store / "link_thumb.webp"
            link.symlink_to(self.old_store / "a_thumb.webp")
            cases["a link"] = link
        if hasattr(os, "mkfifo"):
            fifo = self.old_store / "fifo_thumb.webp"
            os.mkfifo(fifo)
            cases["a fifo"] = fifo
        for name, source in cases.items():
            with self.subTest(source=name):
                # The size the link's target has: only the link check stops it.
                size = source.stat().st_size if name == "a link" else 1
                with self.assertRaises(files.CopyFailed):
                    files.copy_one(source, destination, size, 0, [], within=within)
                self.assertFalse(destination.exists())

    @needs_symlinks
    async def test_an_old_source_store_swapped_for_a_link_is_refused(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        moved = Path(self.tmpdir) / "moved-store"
        self.old_store.rename(moved)
        link_dir(self, self.old_store, moved)
        status, body = await self.start(plan)
        self.assertEqual((status, body["code"]), (409, "location-changed"))

    @needs_symlinks
    async def test_an_old_key_folder_swapped_for_a_link_is_refused(self):
        there, job = await self.move(self.at(self.folder))
        self.assertEqual(job.state, "finished", job.log)
        status, plan = await self.plan({"mode": "source"})
        self.assertEqual(status, 200, plan)
        key = self.folder / there["sources"][0]["key"]
        moved = Path(self.tmpdir) / "moved-key"
        key.rename(moved)
        link_dir(self, key, moved)
        status, body = await self.start(plan)
        self.assertEqual((status, body["code"]), (409, "location-changed"))


class TestTheSameStoreUnderAnotherSpelling(MoveCase):
    """Item 5: the folder in use is rejected under one spelling, and the
    allowed folder chosen holds its marker under another: the same store."""

    @needs_symlinks
    async def test_it_is_refused_as_the_same_store_without_resolving_the_old(self):
        actual = Path(self.tmpdir) / "actual" / "cache"
        (actual / "thumbs").mkdir(parents=True)
        alias = Path(self.tmpdir) / "alias"
        link_dir(self, alias, Path(self.tmpdir) / "actual")
        self.roots = allow_thumbnail_parents(self, self.tmpdir, self.output_dir, actual)
        marker_id = pl.init_folder(str(actual / "thumbs"), created_by_pm=True)
        rejected = alias / "cache" / "thumbs"
        # Round 7: a local one is kept; this one is on a network drive.
        on_mapped_drive(self, rejected)
        value = {"mode": "folder", "path": str(rejected), "id": marker_id}
        patcher = patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value)
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(preview_store._probe, "start"):
            self.api.use_preview_location()
            location = self.api.start_preview_location()
        self.assertEqual(location.problem, "not-allowed")
        marker = (actual / "thumbs" / pl.MARKER_NAME).read_bytes()
        probes = []
        real_probe = pl._probe_write
        with (
            PathSpy(alias) as spy,
            patch.object(
                pl, "_probe_write", lambda p: probes.append(p) or real_probe(p)
            ),
        ):
            status, body = await self.plan(self.at(actual / "thumbs"))
        self.assertEqual((status, body["code"]), (400, "location-same"))
        self.assertEqual(spy.calls, [])
        self.assertEqual((actual / "thumbs" / pl.MARKER_NAME).read_bytes(), marker)
        # Review 4: the ids are compared before the write probe runs.
        self.assertEqual(probes, [])

    @needs_symlinks
    async def test_a_kept_folder_is_refused_as_the_same_store(self):
        """Round 7: the kept folder, through a linked parent, is the same
        store as the allowed folder it resolves to."""
        actual = Path(self.tmpdir) / "actual" / "cache"
        (actual / "thumbs").mkdir(parents=True)
        alias = Path(self.tmpdir) / "alias"
        link_dir(self, alias, Path(self.tmpdir) / "actual")
        self.roots = allow_thumbnail_parents(self, self.tmpdir, self.output_dir, actual)
        marker_id = pl.init_folder(str(actual / "thumbs"), created_by_pm=True)
        kept = alias / "cache" / "thumbs"
        value = {"mode": "folder", "path": str(kept), "id": marker_id}
        patcher = patch.object(PromptManagerConfig, "THUMBNAIL_LOCATION", value)
        patcher.start()
        self.addCleanup(patcher.stop)
        with patch.object(preview_store._probe, "start"):
            self.api.use_preview_location()
            location = self.api.start_preview_location()
        self.assertEqual((location.available, location.problem), (True, None))
        marker = (actual / "thumbs" / pl.MARKER_NAME).read_bytes()
        status, body = await self.plan(self.at(actual / "thumbs"))
        self.assertEqual((status, body["code"]), (400, "location-same"))
        self.assertEqual((actual / "thumbs" / pl.MARKER_NAME).read_bytes(), marker)


DEVICE_NAMES = ("CONIN$", "conout$", "NUL .txt", "COM1 .jpg", "aux  .x", "LPT\u00b9 .a")


class TestDeviceNames(unittest.TestCase):
    """Item 6: one predicate for the name and the config checks, with a
    fallback where ``ntpath.isreserved`` is missing."""

    def assert_refused(self):
        for name in DEVICE_NAMES:
            with self.subTest(name=name):
                self.assertEqual(
                    thumbnail_roots.name_problem(name), "location-invalid-name"
                )
                for flavor, path in (
                    (ntpath, "D:\\Thumbs\\" + name),
                    (posixpath, "/mnt/" + name + "/thumbs"),
                ):
                    self.assertEqual(
                        pl.form_problem(path, flavor=flavor), "location-invalid-name"
                    )
        for name in ("console", "nul-thumbs", "com10", "conin", "CON$"):
            with self.subTest(allowed=name):
                self.assertIsNone(thumbnail_roots.name_problem(name))

    def test_device_names_are_refused(self):
        self.assert_refused()

    def test_without_ntpath_isreserved(self):
        with patch.object(thumbnail_roots, "_isreserved", None):
            self.assert_refused()


class TestRootSpellingAndOutages(MoveCase):
    """Item 7."""

    def test_a_trailing_separator_is_stripped_before_the_root_is_checked(self):
        real = Path(self.tmpdir) / "real-root"
        real.mkdir()
        roots = thumbnail_roots.load_roots(
            {thumbnail_roots.ROOTS_ENV: str(real) + os.sep}
        )
        self.assertEqual([r.spelling for r in roots], [str(real)])
        self.assertTrue(thumbnail_roots.root_still_usable(roots[0]))
        self.assertEqual(thumbnail_roots._trimmed(os.sep), os.sep)
        self.assertEqual(thumbnail_roots._trimmed("C:\\", windows=True), "C:\\")
        self.assertEqual(
            thumbnail_roots._trimmed("D:\\Fast\\\\", windows=True), "D:\\Fast"
        )

    @needs_symlinks
    def test_a_linked_root_with_a_trailing_separator_is_refused(self):
        real = Path(self.tmpdir) / "real-root"
        real.mkdir()
        link_dir(self, Path(self.tmpdir) / "root-link", real)
        with self.assertLogs("prompt_manager.thumbnails", "WARNING"):
            roots = thumbnail_roots.load_roots(
                {thumbnail_roots.ROOTS_ENV: str(Path(self.tmpdir) / "root-link") + "/"}
            )
        self.assertEqual(roots, ())

    async def test_a_missing_root_is_retried_not_refused(self):
        parent = Path(self.tmpdir) / "fast"
        parent.mkdir()
        self.roots = allow_thumbnail_parents(self, self.tmpdir, self.output_dir, parent)
        _plan, job = await self.move(self.at(parent / "thumbs"))
        self.assertEqual(job.state, "finished", job.log)
        self.assertTrue(preview_store.refresh())
        away = Path(self.tmpdir) / "fast-unplugged"
        parent.rename(away)
        self.assertFalse(preview_store.refresh())
        location = preview_store.current()
        self.assertEqual((location.available, location.problem), (False, "unreachable"))
        self.assertIsNone(preview_store.setting().problem)
        away.rename(parent)
        self.assertTrue(preview_store.refresh())


class TestLibraryMoveNamesTheDefaultThumbnailFolder(MoveCase):
    """Item 8: the library move review says when the thumbnail folder in use
    is the default one under the data folder that moves."""

    def test_the_default_folder_is_flagged_by_text(self):
        from py.api import library_location

        self.assertFalse(library_location._thumbnail_folder_is_default())
        default = pl.default_folder()
        preview_store.configure(
            {"mode": "folder", "path": default, "id": "x"}, check=False
        )
        self.assertTrue(library_location._thumbnail_folder_is_default())
        preview_store.configure(
            {"mode": "folder", "path": str(self.folder), "id": "x"}, check=False
        )
        self.assertFalse(library_location._thumbnail_folder_is_default())


class TestTheCompletionLogGivesNoRemovalAdvice(LegacyCase):
    """Review 4: leaving a rejected folder never advises removing it (it
    may be the folder moved to under another spelling)."""

    network = True

    async def test_moving_away_from_a_rejected_folder(self):
        self.use_legacy()
        _plan, job = await self.move({"mode": "source"})
        self.assertEqual(job.state, "finished", job.log)
        text = " ".join(str(line) for line in job.log)
        self.assertIn("left as it is", text)
        self.assertNotIn("remove the folder", text)


class TestALinkBelowTheKeyFailsTheWholeMove(MoveCase):
    """Review 4 blocker 1: a link in a destination subfolder or at the
    destination leaf fails the move: rolled back, the setting kept and every
    old preview kept."""

    async def assert_move_fails(self, make_link):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        key = self.folder / plan["sources"][0]["key"]
        key.mkdir()
        link, target = make_link(key)
        before = sorted(p.name for p in target.parent.rglob("*"))
        with FollowSpy(link, target) as spy:
            _plan, job = await self.move(self.at(self.folder))
        self.assertEqual(job.state, "failed", job.log)
        self.assertEqual(preview_store.setting().mode, "source")
        self.assertTrue((self.old_store / "a_thumb.webp").is_file())
        self.assertTrue((self.old_store / "sub" / "b_thumb.webp").is_file())
        self.assertEqual(sorted(p.name for p in target.parent.rglob("*")), before)
        self.assertEqual(spy.following(), [])

    @needs_symlinks
    async def test_a_linked_subfolder(self):
        def make_link(key):
            scratch = Path(self.tmpdir) / "scratch" / "dir"
            scratch.mkdir(parents=True)
            link_dir(self, key / "sub", scratch)
            return key / "sub", scratch

        await self.assert_move_fails(make_link)

    @needs_symlinks
    async def test_a_linked_destination_leaf(self):
        def make_link(key):
            scratch = Path(self.tmpdir) / "scratch" / "file.webp"
            scratch.parent.mkdir()
            scratch.write_bytes(b"theirs")
            (key / "a_thumb.webp").symlink_to(scratch)
            return key / "a_thumb.webp", scratch

        await self.assert_move_fails(make_link)


class EntrySpy:
    """Wraps ``os.scandir`` so every DirEntry call that follows a link (an
    ``is_dir``/``is_file``/``stat`` with following on an entry that is a
    link) is recorded (review 4 blocker 2: PathSpy misses DirEntry calls)."""

    def __init__(self):
        self.following = []
        self._patch = None

    def __enter__(self):
        real = os.scandir
        spy = self

        class Entry:
            def __init__(self, entry):
                self._entry = entry
                self.name, self.path = entry.name, entry.path

            def _check(self, call, follow):
                if follow and self._entry.is_symlink():
                    spy.following.append((call, self.path))

            def is_dir(self, *, follow_symlinks=True):
                self._check("is_dir", follow_symlinks)
                return self._entry.is_dir(follow_symlinks=follow_symlinks)

            def is_file(self, *, follow_symlinks=True):
                self._check("is_file", follow_symlinks)
                return self._entry.is_file(follow_symlinks=follow_symlinks)

            def stat(self, *, follow_symlinks=True):
                self._check("stat", follow_symlinks)
                return self._entry.stat(follow_symlinks=follow_symlinks)

            def __getattr__(self, name):
                return getattr(self._entry, name)

        class Iterator:
            def __init__(self, inner):
                self._inner = inner

            def __iter__(self):
                return self

            def __next__(self):
                # os.walk calls next() directly (review 5).
                return Entry(next(self._inner))

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._inner.close()

            def close(self):
                self._inner.close()

        self._patch = patch.object(os, "scandir", lambda p=".": Iterator(real(p)))
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


class TestAFailedMoveSaysWhatItKept(MoveCase):
    """Review 5: a link refusal after an earlier copy replaced a preview in
    the new location keeps the setting and the old location; the replaced
    copy in the new location is not restored, and the message says so."""

    @needs_symlinks
    async def test_an_earlier_overwrite_then_a_link_refusal(self):
        from py.api import thumbnail_move_files as files

        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        key = self.folder / plan["sources"][0]["key"]
        order = [
            item[0] for item in files.scan_store(self.old_store, self.output_dir).copy
        ]
        first, second = key.joinpath(*order[0]), key.joinpath(*order[1])
        first.parent.mkdir(parents=True, exist_ok=True)
        first.write_bytes(b"an earlier copy")
        second.parent.mkdir(parents=True, exist_ok=True)
        scratch = Path(self.tmpdir) / "scratch.webp"
        scratch.write_bytes(b"theirs")
        second.symlink_to(scratch)
        with patch.object(type(self.api), "_move_workers", lambda _self: 1):
            _plan, job = await self.move(self.at(self.folder))
        self.assertEqual(job.state, "failed", job.log)
        line = job.summary().get("status_line") or ""
        self.assertIn("The thumbnail setting and the old thumbnails were kept", line)
        self.assertNotIn("nothing changed", line)
        self.assertEqual(preview_store.setting().mode, "source")
        for item in order:
            self.assertTrue(self.old_store.joinpath(*item).is_file())
        # The real behaviour: the copy that replaced the earlier preview is
        # rolled back, and the earlier preview is not restored.
        self.assertFalse(first.exists())
        self.assertEqual(scratch.read_bytes(), b"theirs")


class TestOneWalkerNeverFollows(MoveCase):
    """Review 4 blocker 2: prune, cleanup, recovery and empty-folder removal
    classify each entry without following before any descent."""

    @needs_symlinks
    def test_no_walker_follows_a_nested_link(self):
        from py.api import thumbnail_move_files as files
        from py.api.thumbnail_prune import ThumbnailPruneMixin

        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        key = self.folder / "output-0123abcd"
        make_png(key / "a_thumb.webp", size=(4, 4))
        elsewhere = Path(self.tmpdir) / "elsewhere"
        make_png(elsewhere / "x_thumb.webp", size=(4, 4))
        link_dir(self, key / "sub", elsewhere)
        root = files.StoreRoot.folder(str(self.folder))
        with EntrySpy() as spy:
            ThumbnailPruneMixin._prune_store(key)
            make_png(key / "a_thumb.webp", size=(4, 4))
            self.api._remove_store(key, str(self.folder), job=None)
            make_png(key / "a_thumb.webp", size=(4, 4))
            self.api._remove_named(key, root, lambda name: True)
            files.remove_empty_folders(key, within=root)
        self.assertEqual(spy.following, [])
        self.assertTrue((elsewhere / "x_thumb.webp").is_file())

    @needs_symlinks
    def test_the_gallery_lookup_never_enters_a_linked_subfolder(self):
        from py.api import thumbnail_move_files as files

        elsewhere = Path(self.tmpdir) / "elsewhere"
        make_png(elsewhere / "c.png", size=(4, 4))
        link_dir(self, self.output_dir / "linked", elsewhere)
        with PathSpy(elsewhere, self.output_dir / "linked") as spy:
            found = files._has_original(self.output_dir, ("linked",), "c", ".webp")
        self.assertFalse(found)
        self.assertEqual([c for c in spy.calls if c[0] != "os.lstat"], [])


class TestTheRootCheckKeepsItsReason(MoveCase):
    """Review 4: the first root check's own answer decides; an outage is
    retried, a network-policy refusal does no filesystem I/O on the root."""

    async def moved_under_a_root(self):
        parent = Path(self.tmpdir) / "fast"
        parent.mkdir()
        self.roots = allow_thumbnail_parents(self, self.tmpdir, self.output_dir, parent)
        _plan, job = await self.move(self.at(parent / "thumbs"))
        self.assertEqual(job.state, "finished", job.log)
        self.assertTrue(preview_store.refresh())
        return parent

    async def test_a_brief_outage_is_never_latched(self):
        parent = await self.moved_under_a_root()
        real = os.lstat
        calls = []

        def flaky(path, *args, **kwargs):
            if os.fspath(path) == str(parent) and not calls:
                calls.append(path)
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        with patch.object(os, "lstat", flaky):
            self.assertFalse(preview_store.refresh())
        self.assertEqual(calls, [str(parent)])
        self.assertIsNone(preview_store.setting().problem)
        self.assertTrue(preview_store.refresh())

    async def test_a_drive_now_mapped_is_refused_without_looking_at_it(self):
        parent = await self.moved_under_a_root()
        with (
            patch.object(thumbnail_roots, "is_remote_drive", lambda _p: True),
            PathSpy(parent) as spy,
        ):
            self.assertFalse(preview_store.refresh())
        self.assertEqual(preview_store.setting().problem, "not-allowed")
        self.assertEqual(spy.calls, [])


class TestTheMarkerIsReadOnlyForARejectedId(MoveCase):
    """Review 5: the plan reads an existing target's marker early only when
    a rejected folder setting has an id to compare."""

    async def test_no_early_marker_read_without_a_rejected_setting(self):
        from py.api import thumbnail_move_plan as move_plan

        self.folder.mkdir()
        pl.init_folder(str(self.folder), created_by_pm=True)
        with patch.object(
            move_plan, "_existing_marker", side_effect=AssertionError("read")
        ):
            status, body = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, body)


if __name__ == "__main__":
    unittest.main()
