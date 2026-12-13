"""Move thumbnails after a restart and the unavailable folder's actions
(#320 Parts 3 and 4): undo an interrupted copy, finish a removal that
waited, Recreate folder and Use this folder."""

import asyncio
import os
import threading
from pathlib import Path

from aiohttp import web

from . import preview_location, preview_store
from . import thumbnail_move_files as files
from .job_routes import busy_response
from .jobs import THUMBNAILS_JOB_KIND, JobBusy
from .thumbnail_move_plan import (
    FINISHING_TITLE,
    MOVE_GROUPS,
    _read_json,
    _refusal,
    _remove,
    request_refusal,
)
from . import thumbnail_move_plan as move_plan

# How often the finishing job looks whether startup put the location in force.
STARTUP_POLL = 0.05


class ThumbnailMoveRecoveryMixin:
    """Startup recovery, the finishing job, Recreate and Use this folder."""

    _move_recover_lock = threading.Lock()
    # Per API: True from the package's import (``use_preview_location``)
    # until the startup thread put the configured location in force
    # (``start_preview_location``). Meanwhile no move or folder action is
    # admitted and the finishing job waits (review 7 B1): the startup's
    # publication can never land over one.
    _location_pending = False
    # Per API: set once recover_thumbnail_move has run (a move waits for it).
    _move_recovered = False

    # ── startup ───────────────────────────────────────────────────────

    def recover_thumbnail_move(self):
        """Startup (B4): undo an interrupted copy, or forget a journal the
        switch already made true. Idempotent; the move start waits for it."""
        with self._move_recover_lock:
            if self._move_recovered:
                return
            try:
                self._recover_journal()
            except Exception:
                self.logger.warning(
                    "The interrupted thumbnail move check failed", exc_info=True
                )
            self._move_recovered = True

    def _recover_journal(self):
        path = move_plan.journal_path()
        journal = _read_json(path)
        if journal is None:
            return
        setting = preview_store.setting()
        target = journal.get("to") or {}
        now = setting.path if setting.mode == preview_store.FOLDER_MODE else None
        if setting.mode == target.get("mode") and (
            now is None
            or os.path.normcase(now) == os.path.normcase(target.get("path") or "")
        ):
            _remove(path)  # the switch happened; only the journal was left
            return
        folder = target.get("path") if target.get("mode") == "folder" else None
        if folder and not self._cleanup_folder_allowed(folder):
            # Never written to or removed from (#685); the journal stays.
            self.logger.warning(
                "An interrupted thumbnail move named a folder that is not "
                "allowed: it is left as it is and the recovery is incomplete"
            )
            return
        complete = True
        for store in journal.get("stores") or []:
            root = self._journal_store_root(store, folder)
            if root is None or _linked_store(store, root):
                complete = False  # not a store this move could have made
                continue
            if not files._confined(store, root):
                complete = False  # refused: the journal stays (review 4)
                continue
            if not os.path.isdir(store):
                continue
            if not self._remove_named(store, root, files.MOVE_TEMP.search):
                complete = False
        for created in reversed(journal.get("created_dirs") or []):
            root = self._journal_store_root(created, folder)
            if root is None or _linked_store(created, root):
                complete = False
                continue
            if not files._confined(created, root):
                complete = False
                continue
            if not os.path.isdir(created):
                continue
            if not self._remove_named(
                created,
                root,
                lambda name: files._preview_parts(name) or files.is_temp_name(name),
            ):
                complete = False
            files.remove_empty_folders(created, within=root)
        if journal.get("created_folder") and folder and os.path.isdir(folder):
            root = files.StoreRoot.folder(folder)
            names = set(os.listdir(folder))
            marker = preview_location.marker_path(folder)
            if names <= {preview_location.MARKER_NAME}:
                if files._confined(marker, root):
                    _remove(marker)
                    files.remove_empty_folders(folder, within=root)
                else:
                    complete = False  # refused: the journal stays (review 5)
        if not complete:
            self.logger.warning(
                "An interrupted thumbnail move named folders that are not its "
                "own; they are left as they are and the recovery is incomplete"
            )
            return
        _remove(path)
        self.logger.info("An interrupted thumbnail move was undone; nothing changed")

    def _journal_store_root(self, store, folder):
        """The store root of a store a journal names, decided by text before
        anything is looked at (#685): a key folder directly in the folder it
        moved to, or the own ``thumbnails`` folder of a listed source."""
        if not isinstance(store, str):
            return None
        # Only the one spelling a move writes (review 4): no trailing
        # separator or other form that would be looked up differently.
        if not os.path.isabs(store) or store != os.path.normpath(store):
            return None
        return self._store_root(Path(store), folder)

    @staticmethod
    def _remove_named(top, root, wanted):
        """Remove the files below *top* whose name *wanted* accepts, never
        through a link and each checked against *root* first. False when one
        was refused (the recovery is then incomplete, review 5)."""
        complete = True
        for current, dirs, names in preview_location.walk_no_follow(top):
            dirs[:] = [
                d for d in dirs if not preview_location.is_link_like(Path(current) / d)
            ]
            for name in names:
                path = Path(current) / name
                if not wanted(name):
                    continue
                if files._confined(path, root):
                    files.remove_file(path)
                else:
                    complete = False
        return complete

    def _cleanup_reachable(self, entry):
        folder = entry.get("folder")
        if folder and not self._cleanup_folder_allowed(folder):
            return True  # forgotten without being touched (_cleanup_entry)
        if folder:
            return os.path.isdir(folder)
        return True

    def _startup_busy(self):
        """409 busy while startup has not finished checking an earlier move
        or putting the configured location in force."""
        blocker = self._jobs.active(THUMBNAILS_JOB_KIND)
        return web.json_response(
            {
                "success": False,
                "code": "busy",
                "error": "Prompt Manager is still checking an earlier move. "
                "Try again in a moment.",
                "running": None if blocker is None else {"id": blocker.id},
            },
            status=409,
        )

    async def finish_thumbnail_move(self, _app=None):
        """Startup: recover, then start "Move thumbnails (finishing)" when old
        copies wait and every one is reachable (on the server's loop). It
        waits for the startup thread to put the location in force first."""
        while self._location_pending:
            await asyncio.sleep(STARTUP_POLL)
        await self._run_in_executor(self.recover_thumbnail_move)
        cleanup = list(preview_store.setting().cleanup)
        if not cleanup:
            return None
        reachable = await self._run_in_executor(
            lambda: all(self._cleanup_reachable(entry) for entry in cleanup)
        )
        if not reachable:
            return None
        try:
            return self._jobs.start(
                THUMBNAILS_JOB_KIND,
                FINISHING_TITLE,
                admission="guarded",
                cancellable=False,
                scope={"mode": "move", "phase": "remove"},
                groups=MOVE_GROUPS,
                runner=self._run_finishing,
            )
        except JobBusy:
            return None

    async def _run_finishing(self, job):
        await self._remove_old_copies(job, None)
        left = len(preview_store.setting().cleanup)
        self._end_move(
            job,
            "finished",
            (
                "Old thumbnails removed."
                if not left
                else (
                    "Some old thumbnails are still in use; they are removed at "
                    "the next start."
                )
            ),
        )

    # ── Recreate and Use this folder (Part 4) ─────────────────────────

    async def recreate_thumbnail_folder(self, request):
        refused = request_refusal(request)
        if refused is not None:
            return refused
        try:
            code = await self._folder_action(
                "Recreate the thumbnail folder", self._recreate_folder
            )
        except _StartupPending:
            return self._startup_busy()
        except JobBusy as busy:
            return busy_response(busy)
        if code is not None:
            status = (
                409
                if code
                in ("location-has-marker", "location-not-empty", "location-changed")
                else 400
            )
            if code == "location-has-marker":
                return web.json_response(
                    {
                        "success": False,
                        "code": code,
                        "error": "The folder is back with its thumbnails. Nothing "
                        "was recreated.",
                    },
                    status=status,
                )
            return _refusal(code, status=status)
        return web.json_response(
            {
                "success": True,
                "location": self._thumbnail_location_payload(with_path=True),
            }
        )

    async def _folder_action(self, title, action):
        """Run *action* (blocking) holding the move's admission, from its
        first check through its publication (review 6 B1): one folder action
        or move at a time, a second one refused with JobBusy, never queued;
        none before startup put the location in force.
        The setting it validated goes with it to the commit. The turn ends
        when the worker has finished, also when this await is cancelled
        (review 7 B2): the worker cannot be stopped, so it keeps the turn."""
        if self._location_pending or not self._move_recovered:
            raise _StartupPending()
        job = await self._jobs.hold(
            THUMBNAILS_JOB_KIND, title, admission="guarded"
        ).__aenter__()
        work = asyncio.ensure_future(
            self._run_in_executor(action, preview_store.setting())
        )

        def release(done):
            if not job.running:
                return
            failed = done.cancelled() or done.exception() is not None
            job.finish("failed" if failed else "finished")

        work.add_done_callback(release)
        return await asyncio.shield(work)

    def _recreate_folder(self, setting):
        if setting.mode != preview_store.FOLDER_MODE or not setting.path:
            return "location-same"
        folder = setting.path
        if not _may_touch(setting):
            return "location-not-allowed"
        code = self._startup_rules(folder)
        if code is not None:
            return code
        if os.path.isdir(folder):
            try:
                marker = preview_location.read_marker(folder)
            except preview_location.NotAllowed:
                return "location-not-allowed"
            if marker is not None:
                return "location-has-marker"
            if not preview_location.holds_only_metadata(folder):
                return "location-not-empty"
        elif not os.path.isdir(os.path.dirname(folder)):
            return "location-parent-missing"
        else:
            try:
                os.mkdir(folder)
            except OSError:
                return "location-not-writable"
        try:
            marker_id = preview_location.init_folder(folder, created_by_pm=True)
        except preview_location.NotAllowed:
            return "location-not-allowed"
        except OSError:
            return "location-not-writable"
        return self._commit_location_id(marker_id, setting)

    async def adopt_thumbnail_folder(self, request):
        refused = request_refusal(request)
        if refused is not None:
            return refused
        try:
            code = await self._folder_action(
                "Use this thumbnail folder", self._adopt_folder
            )
        except _StartupPending:
            return self._startup_busy()
        except JobBusy as busy:
            return busy_response(busy)
        if code is not None:
            return _refusal(code)
        return web.json_response(
            {
                "success": True,
                "location": self._thumbnail_location_payload(with_path=True),
            }
        )

    def _adopt_folder(self, setting):
        if setting.mode != preview_store.FOLDER_MODE or not setting.path:
            return "location-same"
        if not _may_touch(setting):
            return "location-not-allowed"
        code = self._startup_rules(setting.path)
        if code is not None:
            return code
        try:
            marker = preview_location.read_marker(setting.path)
        except preview_location.NotAllowed:
            return "location-not-allowed"
        except OSError:
            return "location-unavailable"
        if marker is None:
            return "location-unavailable"
        return self._commit_location_id(marker["id"], setting)

    def _startup_rules(self, folder):
        """Every rule a folder in use must meet (served, node folder, holds a
        source and so on), applied before Recreate or Use this folder changes
        or publishes anything (#685); None when it meets them."""
        context = self._thumbnail_location_context()
        return preview_location.location_problem(
            folder, purpose="startup", context=context
        )

    def _commit_location_id(self, marker_id, validated):
        """Give the folder of the *validated* setting the id *marker_id*.
        Under the config lock, a location that is no longer the one stored
        is refused (``location-changed``) before anything changes; the
        stored location is kept as it is (its cleanup list included) but for
        the id (review 6 B1)."""
        from ..config import PromptManagerConfig
        from ..config_store import get_config_store

        def mutate(config):
            section = config.get("thumbnails")
            if not isinstance(section, dict):
                section = {}
            stored = section.get("location")
            if not _same_location(stored, validated):
                raise _Stale()
            value = dict(stored)
            value["id"] = marker_id
            section["location"] = value
            config["thumbnails"] = section
            return config

        def publish(config):
            value = config["thumbnails"]["location"]
            PromptManagerConfig.THUMBNAIL_LOCATION = value
            preview_store.configure(value, check=False)

        try:
            get_config_store().commit(mutate, expected_revision=None, publish=publish)
        except _Stale:
            return "location-changed"
        except Exception:
            self.logger.exception("The thumbnail folder could not be saved")
            return "location-not-writable"
        preview_store.refresh()
        return None


class _StartupPending(Exception):
    """Startup has not put the configured location in force yet."""


class _Stale(Exception):
    """The stored location is no longer the one a folder action checked."""


def _same_location(stored, validated):
    """Whether the stored location (config.json) is still *validated*'s: the
    same mode, the same folder as the parser spells it (review 7: a trailing
    or repeated separator is the same folder) and the same marker id."""
    if not isinstance(stored, dict):
        return False
    parsed = preview_location.parse_location(stored)
    if parsed.mode != validated.mode or parsed.id != validated.id:
        return False
    if not isinstance(parsed.path, str) or not isinstance(validated.path, str):
        return False
    return os.path.normcase(os.path.abspath(parsed.path)) == os.path.normcase(
        os.path.abspath(validated.path)
    )


def _may_touch(setting):
    """Recreate folder and Use this folder: the same rule as the move (#685),
    and never a folder in use that was found not allowed (nothing looked at)."""
    if setting.problem == preview_store.NOT_ALLOWED:
        return False
    return preview_location.usable_folder(setting.path) is not None


def _linked_store(store, root):
    """Whether a store a journal names is a link (or cannot be checked) or
    has one below its store root, looked at with lstat only, before isdir
    or a walk (#685 round 4): a link is never walked, even one back inside
    the folder."""
    try:
        if preview_location.first_link(root.base, store) is not None:
            return True
        return preview_location.is_link_like(store)
    except (OSError, ValueError):
        return True
