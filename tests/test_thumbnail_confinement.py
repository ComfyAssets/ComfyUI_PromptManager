"""The thumbnail folder is confined to allowed folders (#685).

A request never names the thumbnail folder: it picks the default folder or
a folder name inside a root the operator listed in
``PROMPT_MANAGER_THUMBNAIL_ROOTS``, and the server builds and resolves the
path. One rule decides (``preview_location.allowed_folder``); the routes
refuse anything else with one code before touching the filesystem, every
writer checks again, network paths are refused from their text, the marker
holds hashes, and the routes take the same-origin JSON checks.
"""

import json
import ntpath
import os
import posixpath
import sys
import tempfile
import unittest
from contextlib import ExitStack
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
    from tests.test_thumbnail_move import PLAN, START, MoveCase
    from tests.thumbnail_roots_fixture import allow_thumbnail_parents, roots_for
except ImportError:  # discovered with tests/ as the top-level directory
    from test_api_images import make_png
    from test_thumbnail_move import PLAN, START, MoveCase
    from thumbnail_roots_fixture import allow_thumbnail_parents, roots_for

RECREATE = "/prompt_manager/images/thumbnails/location/recreate"
ADOPT = "/prompt_manager/images/thumbnails/location/adopt"
NETWORK_SPELLINGS = (
    "\\\\server\\share\\thumbs",
    "//server/share/thumbs",
    "\\/server/share/thumbs",
    "/\\server\\share\\thumbs",
    "\\\\?\\UNC\\server\\share\\thumbs",
    "//?/UNC/server/share/thumbs",
    "\\\\server",
)
# Every call that would reach the filesystem (or a share) on any OS.
FILESYSTEM_CALLS = (
    "os.lstat",
    "os.stat",
    "os.scandir",
    "os.listdir",
    "os.mkdir",
    "os.makedirs",
    "os.open",
    "os.path.realpath",
    "os.path.isdir",
    "os.path.exists",
    "os.path.lexists",
)


def no_filesystem(case):
    """Patch every filesystem call to fail the test if it runs."""
    stack = ExitStack()
    for name in FILESYSTEM_CALLS:
        stack.enter_context(
            patch(name, side_effect=AssertionError(f"{name} was called"))
        )
    stack.enter_context(
        patch("builtins.open", side_effect=AssertionError("open was called"))
    )
    return stack


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = os.path.realpath(self._tmp.name)
        self.root = os.path.join(self.base, "root")
        self.outside = os.path.join(self.base, "outside")
        os.mkdir(self.root)
        os.mkdir(self.outside)
        self.default = os.path.join(self.base, "data", "thumbnails")
        self.roots = allow_thumbnail_parents(self, self.root)
        patcher = patch.object(pl, "default_folder", lambda: self.default)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestNetworkPaths(unittest.TestCase):
    """Finding 3: network paths are refused from their text alone."""

    def test_network_spellings_are_refused_on_every_os_without_touching_them(self):
        for flavor in (ntpath, posixpath):
            for path in NETWORK_SPELLINGS:
                with self.subTest(flavor=flavor.__name__, path=path):
                    with no_filesystem(self):
                        code = pl.form_problem(path, flavor=flavor)
                    self.assertEqual(code, "location-network-path")

    def test_device_paths_stay_device_paths(self):
        for path in ("\\\\?\\D:\\thumbs", "\\\\.\\D:\\thumbs", "//?/D:/thumbs"):
            with self.subTest(path=path):
                self.assertEqual(
                    pl.form_problem(path, flavor=ntpath), "location-device-path"
                )

    def test_a_network_root_is_never_listed_or_touched(self):
        for path in NETWORK_SPELLINGS:
            with self.subTest(path=path):
                with (
                    no_filesystem(self),
                    self.assertLogs("prompt_manager.thumbnails", "WARNING"),
                ):
                    roots = thumbnail_roots.load_roots(
                        {thumbnail_roots.ROOTS_ENV: path}
                    )
                self.assertEqual(roots, ())

    def test_a_network_location_in_config_is_not_allowed_without_touching_it(self):
        self.addCleanup(preview_store.configure, None)
        for path in NETWORK_SPELLINGS:
            with self.subTest(path=path):
                value = {"mode": "folder", "path": path, "id": "x"}
                with no_filesystem(self):
                    location = preview_store.configure(value, check=False)
                    preview_store.refresh()
                self.assertEqual(
                    (location.available, location.problem), (False, "not-allowed")
                )
                preview_store.configure(None)


class TestRoots(TempCase):
    def test_usable_roots_and_the_entries_ignored(self):
        link = os.path.join(self.base, "link")
        afile = os.path.join(self.base, "file")
        Path(afile).write_text("x", encoding="utf-8")
        entries = [self.root, "relative", os.path.join(self.base, "missing"), afile]
        if hasattr(os, "symlink"):
            try:
                os.symlink(self.outside, link, target_is_directory=True)
                entries.append(link)
            except OSError:
                pass  # symlinks not permitted here: the rest still runs
        with self.assertLogs("prompt_manager.thumbnails", "WARNING") as logs:
            roots = thumbnail_roots.load_roots(
                {thumbnail_roots.ROOTS_ENV: os.pathsep.join(entries + [self.root])}
            )
        self.assertEqual([root.path for root in roots], [self.root])
        self.assertRegex(roots[0].id, r"^[0-9a-f]{12}$")
        self.assertEqual(len(logs.output), len(entries) - 1)

    def test_names_are_one_folder_name_windows_can_hold(self):
        for name in ("thumbs", "Thumbs 2", "a.b", "x" * thumbnail_roots.NAME_LIMIT):
            with self.subTest(name=name):
                self.assertIsNone(thumbnail_roots.name_problem(name))
        bad = (
            "",
            ".",
            "..",
            "a/b",
            "a\\b",
            "CON",
            "com1.txt",
            "x.",
            "x ",
            " x",
            "a:b",
            "a?b",
            "x" * (thumbnail_roots.NAME_LIMIT + 1),
            None,
            7,
        )
        for name in bad:
            with self.subTest(name=name):
                self.assertEqual(
                    thumbnail_roots.name_problem(name), "location-invalid-name"
                )


class TestTheRule(TempCase):
    """Finding 1: the one rule, the default or a direct child of a root."""

    def test_only_the_default_or_a_folder_directly_in_a_root_is_allowed(self):
        child = os.path.join(self.root, "thumbs")
        self.assertEqual(pl.allowed_folder(child), child)
        self.assertEqual(pl.allowed_folder(self.default), self.default)
        for path in (
            self.root,
            os.path.join(self.root, "a", "b"),
            os.path.join(self.root, "..", "outside"),
            os.path.join(self.root, "CON"),
            os.path.join(self.outside, "thumbs"),
            self.outside,
            os.path.join(self.default, "x"),
            "relative",
            None,
        ):
            with self.subTest(path=path):
                self.assertIsNone(pl.allowed_folder(path))

    def test_anything_outside_the_roots_is_refused_without_touching_it(self):
        for path in (
            os.path.join(self.outside, "thumbs"),
            "/etc/thumbs",
            os.path.join(self.root, "a", "b"),
            *NETWORK_SPELLINGS,
        ):
            with self.subTest(path=path):
                with no_filesystem(self):
                    self.assertIsNone(pl.allowed_folder(path))

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_a_link_in_place_of_the_folder_is_not_allowed(self):
        sibling = os.path.join(self.root, "sibling")
        os.mkdir(sibling)
        for name, target in (("out", self.outside), ("in", sibling)):
            link = os.path.join(self.root, name)
            try:
                os.symlink(target, link, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks not permitted")
            with self.subTest(target=target):
                self.assertIsNone(pl.allowed_folder(link))

    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    def test_a_root_that_resolves_elsewhere_keeps_its_spelling(self):
        # As a mapped drive resolves to its share on Windows: the folder is
        # built from the spelling and must resolve inside the resolved root.
        real = os.path.join(self.base, "real")
        os.makedirs(os.path.join(real, "root"))
        alias = os.path.join(self.base, "alias")
        try:
            os.symlink(real, alias, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks not permitted")
        (root,) = allow_thumbnail_parents(self, os.path.join(alias, "root"))
        self.assertEqual(root.path, os.path.join(real, "root"))
        built = pl.folder_for_request({"mode": "folder", "root": root.id, "name": "t"})
        self.assertEqual(built, os.path.join(alias, "root", "t"))
        self.assertEqual(pl.allowed_folder(built), os.path.join(real, "root", "t"))
        self.assertEqual(pl.describe_folder(built), (root.id, "t"))

    def test_a_request_location_is_built_from_a_root_id_and_a_name(self):
        root = self.roots[0]
        self.assertEqual(
            pl.folder_for_request({"mode": "folder", "root": root.id, "name": "t"}),
            os.path.join(root.path, "t"),
        )
        self.assertEqual(
            pl.folder_for_request({"mode": "folder", "root": "default"}),
            self.default,
        )

    def test_a_refused_request_location_touches_no_filesystem(self):
        root = self.roots[0]
        for location in (
            {"mode": "folder", "path": self.outside},
            {"mode": "folder", "root": root.id, "name": "t", "path": "/x"},
            {"mode": "folder", "root": "0123456789ab", "name": "t"},
            {"mode": "folder", "root": root.id, "name": ".."},
            {"mode": "folder", "root": root.id, "name": "a/b"},
            {"mode": "folder", "root": root.id},
            {"mode": "folder", "root": "default", "name": "x"},
            {"mode": "folder"},
        ):
            with self.subTest(location=location):
                with no_filesystem(self):
                    self.assertIsNone(pl.folder_for_request(location))


class TestWritersRefuseOtherFolders(TempCase):
    """Finding 2: every writer checks the folder and the path again."""

    def test_the_marker_writers_refuse_a_folder_that_is_not_allowed(self):
        for call in (
            lambda: pl.init_folder(self.outside),
            lambda: pl.write_marker(self.outside, lambda marker: None),
            lambda: pl._marker_lock(self.outside).__enter__(),
        ):
            with self.subTest(call=call):
                with self.assertRaises(pl.NotAllowed):
                    call()
        self.assertFalse(pl._probe_write(self.outside))
        self.assertEqual(os.listdir(self.outside), [])

    def test_the_file_helpers_refuse_paths_outside_their_folder(self):
        folder = os.path.join(self.root, "thumbs")
        os.mkdir(folder)
        victim = os.path.join(self.outside, "keep_thumb.webp")
        Path(victim).write_bytes(b"keep")
        source = os.path.join(self.base, "a_thumb.webp")
        Path(source).write_bytes(b"new")
        escape = os.path.join(folder, "..", "..", "outside", "keep_thumb.webp")
        with self.assertRaises(files.CopyFailed):
            files.copy_one(source, escape, 3, 0, [], within=folder)
        with self.assertRaises(files.CopyFailed):
            files.copy_one(source, victim, 3, 0, [], within=self.outside)
        with self.assertRaises(files.CopyFailed):
            files._make_folders(
                folder, ("..", "..", "outside", "made"), [], within=folder
            )
        self.assertFalse(files._unlink(victim, within=folder))
        empty = os.path.join(self.outside, "empty")
        os.mkdir(empty)
        self.assertEqual(
            files.remove_empty_folders(empty, within=folder), [Path(empty)]
        )
        self.assertEqual(
            files.remove_empty_folders(empty, within=self.outside), [Path(empty)]
        )
        self.assertEqual(Path(victim).read_bytes(), b"keep")
        self.assertEqual(sorted(os.listdir(self.outside)), ["empty", "keep_thumb.webp"])


class TestMarkerContents(TempCase):
    """Finding 5: the marker holds hashes, not host paths or file ids."""

    def test_entries_are_hashes_that_still_find_their_source(self):
        entry = pl.marker_entry("/data/out", "/data/out", [12, 34], "install-a")
        text = json.dumps(entry)
        for host in ("/data/out", "12", "34"):
            self.assertNotIn(f'"{host}"', text)
        self.assertEqual(
            set(entry), {"path_hash", "identity_hash", "dev_ino_hash", "install"}
        )
        keys = {"out-0123abcd": entry}
        self.assertEqual(pl.find_key(keys, "/data/out", "x", None), "out-0123abcd")
        self.assertEqual(pl.find_key(keys, "/y", "/data/out", None), "out-0123abcd")
        self.assertEqual(pl.find_key(keys, "/y", "/z", (12, 34)), "out-0123abcd")
        self.assertIsNone(pl.find_key(keys, "/y", "/z", (1, 2)))

    def test_an_old_plain_entry_is_matched_and_rewritten_hashed(self):
        folder = os.path.join(self.root, "thumbs")
        os.mkdir(folder)
        old = {
            "version": 1,
            "id": "marker-1",
            "keys": {
                "out-0123abcd": {
                    "path": "/data/out",
                    "identity": "/data/out",
                    "dev_ino": [12, 34],
                    "install": "install-a",
                }
            },
        }
        Path(folder, pl.MARKER_NAME).write_text(json.dumps(old), encoding="utf-8")
        keys = pl.read_marker(folder)["keys"]
        self.assertEqual(pl.find_key(keys, "/data/out", "x", None), "out-0123abcd")
        self.assertEqual(pl.find_key(keys, "/y", "/z", (12, 34)), "out-0123abcd")
        pl.write_marker(folder, lambda marker: None)
        text = Path(folder, pl.MARKER_NAME).read_text(encoding="utf-8")
        self.assertNotIn("/data/out", text)
        entry = json.loads(text)["keys"]["out-0123abcd"]
        self.assertEqual(
            entry, pl.marker_entry("/data/out", "/data/out", [12, 34], "install-a")
        )


class ConfinedMoveCase(MoveCase):
    async def refused(self, location):
        status, body = await self.plan(location)
        self.assertEqual((status, body["code"]), (400, "location-not-allowed"), body)
        return body


class TestRequestsNeverNameTheFolder(ConfinedMoveCase):
    """Findings 1 and 4: a request picks a root and a name; anything else is
    refused with one code, before the filesystem is touched."""

    async def test_a_path_in_the_request_is_refused_without_touching_it(self):
        outside = Path(self.tmpdir) / "outside"
        for location in (
            {"mode": "folder", "path": str(self.folder)},
            {"mode": "folder", "path": str(outside)},
            {"mode": "folder", "path": "\\\\server\\share\\thumbs"},
            {**self.at(self.folder), "path": str(outside)},
            {"mode": "source", "path": str(outside)},
        ):
            with self.subTest(location=location):
                with (
                    patch.object(
                        pl, "location_problem", side_effect=AssertionError("checked")
                    ),
                    patch("os.path.realpath", side_effect=AssertionError("resolved")),
                    patch("os.lstat", side_effect=AssertionError("stat")),
                ):
                    await self.refused(location)
        self.assertFalse(self.folder.exists())

    async def test_an_unknown_root_or_a_bad_name_is_refused_alike(self):
        before = sorted(os.listdir(self.tmpdir))
        bodies = []
        for location in (
            {"mode": "folder", "root": "0123456789ab", "name": "thumbs"},
            {**self.at(self.folder), "name": ".."},
            {**self.at(self.folder), "name": "a/b"},
            {**self.at(self.folder), "name": "CON"},
            {**self.at(self.folder), "name": "x."},
            {**self.at(self.folder), "name": "x" * 300},
        ):
            with self.subTest(location=location):
                bodies.append(await self.refused(location))
        self.assertEqual(len({json.dumps(body) for body in bodies}), 1)
        self.assertEqual(sorted(os.listdir(self.tmpdir)), before)

    async def test_what_is_at_a_path_outside_the_roots_is_never_disclosed(self):
        outside = Path(self.tmpdir) / "outside"
        (outside / "full").mkdir(parents=True)
        (outside / "full" / "photo.jpg").write_bytes(b"x")
        (outside / "file").write_bytes(b"x")
        bodies = []
        for path in ("full", "missing/child", "file", "empty-new"):
            with self.subTest(path=path):
                body = await self.refused(
                    {"mode": "folder", "path": str(outside / path)}
                )
                self.assertNotIn("exists", json.dumps(body))
                bodies.append(body)
        self.assertEqual(len({json.dumps(body) for body in bodies}), 1)

    async def test_a_folder_in_a_root_is_planned_at_the_path_built_from_it(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["to"]["path"], str(self.folder))
        self.assertFalse(self.folder.exists())

    async def test_the_default_folder_is_planned_by_name(self):
        status, plan = await self.plan({"mode": "folder", "root": "default"})
        self.assertEqual(status, 200, plan)
        self.assertTrue(plan["to"]["default"])


class TestTheStartChecksAgain(ConfinedMoveCase):
    @unittest.skipUnless(hasattr(os, "symlink"), "needs symlinks")
    async def test_a_link_swapped_in_after_the_review_fails_the_start(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        outside = Path(self.tmpdir) / "outside-swap"
        outside.mkdir()
        try:
            self.folder.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks not permitted")
        resp = await self.post(
            START, {"mode": "move", "token": plan["token"], "confirmed": True}
        )
        body = await resp.json()
        self.assertEqual((resp.status, body["code"]), (400, "location-not-allowed"))
        self.assertEqual(list(outside.iterdir()), [])
        self.assertIsNone(self.api._jobs.active("thumbnails"))
        self.assertEqual(preview_store.current().mode, "source")


class TestSameOriginJson(ConfinedMoveCase):
    """Hardening: the location routes take the "Show in folder" checks."""

    async def test_another_origin_or_a_non_json_body_is_refused(self):
        status, plan = await self.plan(self.at(self.folder))
        self.assertEqual(status, 200, plan)
        good = self.origin()
        cases = (
            (PLAN, {"mode": "move", "location": {"mode": "source"}}),
            (START, {"mode": "move", "token": plan["token"], "confirmed": True}),
            (START, {"mode": "prune"}),
            (RECREATE, {}),
            (ADOPT, {}),
        )
        for url, body in cases:
            with self.subTest(url=url, body=body):
                resp = await self.client.post(url, json=body)
                self.assertEqual(resp.status, 403)
                self.assertEqual((await resp.json())["code"], "not-same-origin")
                resp = await self.client.post(
                    url, json=body, headers={"Origin": "http://evil.example"}
                )
                self.assertEqual(resp.status, 403)
                resp = await self.client.post(
                    url,
                    data=json.dumps(body),
                    headers={**good, "Content-Type": "text/plain"},
                )
                self.assertEqual(resp.status, 415)
                self.assertEqual((await resp.json())["code"], "unsupported-media-type")
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.api._jobs.active("thumbnails"), None)


class TestFolderNotAllowedAtStartup(ConfinedMoveCase):
    """Existing installs: a configured folder outside the allowed folders is
    ``not-allowed``; switching away leaves it untouched."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.legacy = Path(self.tmpdir) / "legacy" / "thumbs"
        self.legacy.mkdir(parents=True)
        # Written as a 3.8.0 move would have: the marker and a preview.
        allow = roots_for(self.legacy.parent)
        with patch.object(thumbnail_roots, "_roots", allow):
            marker_id = pl.init_folder(str(self.legacy), created_by_pm=True)
        make_png(self.legacy / "output-0123abcd" / "a_thumb.webp", size=(4, 4))
        self.value = {
            "mode": "folder",
            "path": str(self.legacy),
            "id": marker_id,
            "install": "install-a",
            "cleanup": [{"from": "folder", "folder": str(self.legacy), "stores": []}],
        }
        self.snapshot = self.files_of(self.legacy)

    def files_of(self, folder):
        return {
            p.relative_to(folder).as_posix(): p.read_bytes()
            for p in folder.rglob("*")
            if p.is_file()
        }

    def start_with_legacy(self):
        PromptManagerConfig.THUMBNAIL_LOCATION = self.value
        from py.config_store import get_config_store

        def mutate(config):
            config["thumbnails"] = {"location": self.value}
            return config

        get_config_store().commit(mutate, expected_revision=None)
        return self.api.start_preview_location()

    async def test_the_folder_is_not_allowed_and_system_says_how_to_fix_it(self):
        with self.assertLogs("prompt_manager", "WARNING") as logs:
            location = self.start_with_legacy()
        self.assertEqual((location.available, location.problem), (False, "not-allowed"))
        self.assertTrue(
            any(thumbnail_roots.ROOTS_ENV in line for line in logs.output), logs
        )
        resp = await self.client.get("/prompt_manager/settings")
        payload = (await resp.json())["thumbnail_location"]
        self.assertEqual(payload["problem"], "not-allowed")
        self.assertIsNone(payload["root"])
        self.assertEqual(payload["path"], str(self.legacy))
        self.assertEqual(
            {root["id"] for root in payload["roots"]}, {r.id for r in self.roots}
        )
        resp = await self.post(RECREATE)
        self.assertEqual((await resp.json())["code"], "location-not-allowed")
        resp = await self.post(ADOPT)
        self.assertEqual((await resp.json())["code"], "location-not-allowed")
        self.assertEqual(self.files_of(self.legacy), self.snapshot)

    async def test_moving_away_writes_and_removes_nothing_in_the_old_folder(self):
        self.start_with_legacy()
        for target in ({"mode": "source"}, self.at(self.folder)):
            with self.subTest(target=target):
                _plan, job = await self.move(target)
                self.assertEqual(job.state, "finished", job.log)
                self.assertTrue(
                    any(str(self.legacy) in line for line in job.log), job.log
                )
                self.assertEqual(self.files_of(self.legacy), self.snapshot)
                cleanup = self.config()["thumbnails"]["location"]["cleanup"]
                self.assertEqual(cleanup, [])
                self.start_with_legacy()


class TestSettingsPayload(ConfinedMoveCase):
    async def test_the_roots_and_the_folder_in_use_by_root_and_name(self):
        await self.move(self.at(self.folder))
        resp = await self.client.get("/prompt_manager/settings")
        payload = (await resp.json())["thumbnail_location"]
        self.assertEqual(
            payload["roots"], [{"id": r.id, "path": r.spelling} for r in self.roots]
        )
        self.assertEqual(payload["roots_env"], thumbnail_roots.ROOTS_ENV)
        self.assertEqual(
            (payload["root"], payload["name"]),
            (self.at(self.folder)["root"], "thumbs"),
        )

    async def test_the_marker_of_a_move_holds_no_host_data(self):
        await self.move(self.at(self.folder))
        text = (self.folder / pl.MARKER_NAME).read_text(encoding="utf-8")
        self.assertNotIn(str(self.output_dir), text)
        self.assertNotIn(os.path.normcase(str(self.output_dir)), text)
        info = os.stat(self.output_dir)
        self.assertNotIn(f"{info.st_ino}", text)
        for entry in json.loads(text)["keys"].values():
            self.assertEqual(
                set(entry), {"path_hash", "identity_hash", "dev_ino_hash", "install"}
            )


if __name__ == "__main__":
    unittest.main()
