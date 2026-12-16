"""Where previews live on disk (#320): the one resolver.

Every mapping between an image source (a "root"), one of its media files and
that file's preview on disk goes through this module. URL text stays in
``thumbnail_settings`` (``thumbnail_rel``: ``thumbnails/<rel>_thumb<ext>``,
the shape the serve route and ``inspection-state.mjs`` share);
this module answers where such a preview is on disk.

The store of a source is where its previews live. With the default location
(mode ``source``, "Inside each source") it is ``<source>/thumbnails``, exactly
the folder every caller joined by hand before, so nothing moves.

Writes and the switch: every preview writer takes ``write_guard`` when it
starts (it records the location's ``generation``); the final rename runs
under ``write_lock`` and only when the generation is unchanged and no hold
applies (``thumbnail_encode.replace_unless_held``). Changing the location
bumps the generation under the same lock, so no write that began before can
land in the old store afterwards. Nothing reads or commits config while
``write_lock`` is held. The hold check runs under it too, so hold checks take
no lock (the job registry's ``running()`` is a lock-free snapshot) and
``bump_generation`` is never called with a registry or config lock held.

All functions are blocking: call them off the event loop.
"""

import errno
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from . import preview_location, thumbnail_settings

try:
    from ...utils.media_folders import PREVIEW_FOLDER
except ImportError:  # tests import the package top-level
    from utils.media_folders import PREVIEW_FOLDER

logger = logging.getLogger("prompt_manager.thumbnails")

SOURCE_MODE = preview_location.SOURCE_MODE
FOLDER_MODE = preview_location.FOLDER_MODE
# The probe checks the folder this often, and a check (or a store call)
# taking longer than the budget marks it unreachable.
PROBE_INTERVAL = 5.0
IO_BUDGET = 2.0
PROBE_THREAD = "pm-preview-probe"
# The problem of a configured folder that may not hold thumbnails (#685).
NOT_ALLOWED = "not-allowed"


@dataclass(frozen=True)
class Location:
    """One snapshot of the thumbnail location (take one per request or job)."""

    mode: str = SOURCE_MODE
    path: str | None = None
    available: bool = True
    problem: str | None = None
    generation: int = 0


write_lock = threading.Lock()
_generation = 0
# The runtime location: the parsed setting, availability and the marker keys
# last read. Swapped as a whole; readers take one snapshot.
_state_lock = threading.Lock()
_parsed = preview_location.ParsedLocation()
_available = True
# Whether the folder in force passed the allowed-folder rule (#685).
_verified = False
# The startup check still owed by the folder in force (#685 round 4): None
# when none is owed, AWAITING_STARTUP until the package's startup supplies
# its context (the import is text only), else that context, kept until its
# full check has passed. A folder that owes one is never available.
AWAITING_STARTUP = object()
_startup = None
_problem = None
# Which ``configure`` put the setting in force (round 7): the kept-folder
# record of ``preview_location`` belongs to one epoch, so a check still
# running for a replaced setting records nothing usable.
_epoch = 0
_epochs = 0
# The newest check whose answer was published.
_published_order = 0
_keys = {}
_key_cache = {}
_clock = time.monotonic


def current():
    """The thumbnail location now."""
    with _state_lock:
        parsed, available, problem, generation_now = (
            _parsed,
            _available,
            _problem,
            _generation,
        )
    if parsed.mode == SOURCE_MODE:
        return Location(generation=generation_now)
    return Location(FOLDER_MODE, parsed.path, available, problem, generation_now)


def setting():
    """The parsed setting in use (``preview_location.ParsedLocation``)."""
    return _parsed


def generation():
    return _generation


def bump_generation():
    """Invalidate every write that started before (under ``write_lock``)."""
    global _generation
    with write_lock:
        _generation += 1
        return _generation


def _canonical(path):
    """Resolved and case-folded, so paths compare on every OS."""
    return Path(os.path.normcase(os.path.realpath(str(path))))


def _within(path, folder):
    return _canonical(path).is_relative_to(_canonical(folder))


# ── the setting and availability ─────────────────────────────────────


def configure(value, *, context=None, check=True, verify=True):
    """Use the ``thumbnails.location`` *value* (config.json) from now on.

    A folder location must be an allowed folder (#685): a network spelling
    is refused from its text; with *verify* the rule is applied at once on a
    bounded worker, else (the package's import: text only) the probe applies
    it before the folder is ever looked at. It is then validated against
    *context* (``startup`` rules: a problem other than an unreachable folder
    makes it ``invalid``) and checked once; the probe keeps checking it.
    Swapped under ``write_lock`` with a generation bump, so no write that
    started before lands.
    """
    global _parsed, _available, _problem, _generation, _verified, _startup
    global _epoch, _epochs
    # A kept folder is only ever the one put in force here (round 7).
    with _state_lock:
        _epochs += 1
        epoch = _epochs
    preview_location.forget_kept()
    parsed = not_allowed_checked(preview_location.parse_location(value))
    verified = False
    startup = None
    if parsed.mode == FOLDER_MODE and parsed.problem is None:
        # Owed until its full check passed: the import has no context yet,
        # and a check that does not finish is tried again (round 4).
        startup = context if verify else AWAITING_STARTUP
    if parsed.mode == FOLDER_MODE and parsed.problem is None and verify:
        parsed, verified = _verify(parsed, epoch)
    problem = parsed.problem
    if not verified and problem is None and parsed.mode == FOLDER_MODE:
        problem = "unreachable" if verify else None
    elif parsed.mode == FOLDER_MODE and problem is None and context is not None:
        parsed, problem, passed = _startup_verdict(parsed, context)
        if passed:
            startup = None
    if problem not in (None, "unreachable"):
        startup = None
    with write_lock:
        with _state_lock:
            _parsed = parsed
            _epoch = epoch
            _available = parsed.mode == SOURCE_MODE
            _problem = problem if parsed.mode == FOLDER_MODE else None
            _verified = verified
            _startup = startup
            _keys.clear()
            _key_cache.clear()
        _generation += 1
    if parsed.mode == FOLDER_MODE:
        if check and parsed.problem is None and verified and startup is None:
            refresh()
        _probe.start()
    else:
        _probe.stop()
    return current()


def _startup_verdict(parsed, context, timeout=None):
    """``(parsed, problem, passed)``: the startup rules for *parsed* (a
    folder that passed the allowed-folder rule) against *context*. A check
    that does not finish (no answer in time, an I/O error, the folder not
    there) is ``unreachable`` and not passed: it is owed again. A rule that
    fails sets the setting's problem (``not-allowed`` or ``invalid``)."""
    try:
        if timeout is None:
            code = preview_location.location_problem(
                parsed.path, purpose="startup", context=context
            )
        else:
            code = preview_location._timed(
                lambda: preview_location.location_problem(
                    parsed.path, purpose="startup", context=context
                ),
                timeout,
            )
    except (TimeoutError, OSError):
        return parsed, "unreachable", False
    if code == "location-unavailable":
        return parsed, "unreachable", False
    if code is None:
        return parsed, None, True
    problem = NOT_ALLOWED if code == "location-not-allowed" else "invalid"
    return replace(parsed, problem=problem), problem, False


def _owed_startup(parsed):
    """Run the startup check *parsed* still owes (the probe, a refresh);
    True when none is owed any more. Until then it is unavailable."""
    global _parsed, _available, _problem, _startup
    startup = _startup
    if startup is None:
        return True
    if startup is AWAITING_STARTUP:
        return False  # the startup has not supplied its context yet
    checked, problem, passed = _startup_verdict(
        parsed, startup, preview_location.VALIDATION_TIMEOUT
    )
    with _state_lock:
        if _parsed is not parsed or _startup is not startup:
            return False  # the setting changed meanwhile
        if passed:
            _startup = None
            return True
        _available, _problem = False, problem
        if checked.problem is not None:
            _parsed, _startup = checked, None
    return False


def not_allowed_checked(parsed):
    """*parsed* with problem ``not-allowed`` when its path is one the text
    rules refuse (a network or device path, a relative spelling, a name
    Windows cannot hold), from its text alone (#685; review 6: one status
    for every refused form). The full rule runs in ``_verify``."""
    if parsed.mode != FOLDER_MODE or not isinstance(parsed.path, str):
        return parsed
    if preview_location.form_problem(parsed.path) is not None:
        return replace(parsed, problem=NOT_ALLOWED)
    return parsed


def epoch():
    """The newest epoch (see ``_epoch``): the setting being put in force by
    ``configure``, or the one in force. Kept-folder records of an older
    epoch never count."""
    return _epochs


def _verify(parsed, epoch_now):
    """``(parsed, verified)``: the folder in *parsed* checked against the
    allowed folders on a bounded worker. Not allowed: problem
    ``not-allowed``, so nothing is ever read, written or removed there and
    originals are shown. No answer in time: not verified (the probe tries
    again)."""
    reason = []
    try:
        resolved = preview_location.allowed_folder_within(
            parsed.path, IO_BUDGET, reason=reason
        )
    except (TimeoutError, OSError):
        return parsed, False
    # The rule's own answer (review 4): a listed root that could not be
    # looked at is an outage the probe retries, never latched.
    if resolved is None and reason:
        return parsed, False
    # A local folder from config.json keeps working (maintainer ruling
    # 2026-12-13, round 7): no request can store a path any more. One that
    # was allowed at its first check and is not now is never kept.
    try:
        settled = preview_location._timed(
            lambda: preview_location.settle_in_force(parsed.path, resolved, epoch_now),
            IO_BUDGET,
        )
    except (TimeoutError, OSError):
        return parsed, False
    if settled is None:
        return replace(parsed, problem=NOT_ALLOWED), False
    return parsed, True


def is_kept():
    """Whether the folder in force is the kept folder: trusted, but outside
    the default and the listed roots (#685 round 7)."""
    trusted = trusted_folder()
    return bool(trusted) and preview_location.is_kept_spelling(trusted)


def trusted_folder():
    """The folder in use when it passed the allowed-folder rule, else None
    (nothing may compare against it on disk)."""
    parsed = _parsed
    if parsed.mode != FOLDER_MODE or parsed.problem is not None or not _verified:
        return None
    return parsed.path


def rejected_folder():
    """The folder in use when it is not (or not yet) trusted, as text."""
    parsed = _parsed
    if parsed.mode != FOLDER_MODE or not isinstance(parsed.path, str):
        return None
    return None if trusted_folder() else parsed.path


def refresh():
    """Check the folder now (bounded by IO_BUDGET); returns availability."""
    parsed = _parsed
    if parsed.mode != FOLDER_MODE or parsed.problem is not None:
        return parsed.mode == SOURCE_MODE
    # The rule again at every check (#685): a listed root that changed, or
    # a folder turned into a link, makes the folder unavailable.
    if not _verify_in_force(parsed) or not _owed_startup(parsed):
        return False
    try:
        (available, problem, marker), order = _probe.ordered_check(
            parsed.path, parsed.id
        )
    except (OSError, TimeoutError, RuntimeError):
        available, problem, marker = False, "unreachable", None
        order = _probe.latest_order()
    _set_state(parsed, available, problem, marker, order)
    return available


def in_thumbnail_folder(path, *, either_way=False):
    """Whether *path* lies in the thumbnail folder in use (or, with
    *either_way*, holds it). A folder that passed the rule is compared on
    disk; one that is not (or not yet) trusted by text only, so it is never
    resolved or looked at (#685)."""
    trusted = trusted_folder()
    if trusted:
        inside = preview_location._inside
        return inside(path, [trusted]) or (either_way and inside(trusted, [path]))
    rejected = rejected_folder()
    if not rejected:
        return False
    text_inside = preview_location._text_inside
    return text_inside(str(path), rejected) or (
        either_way and text_inside(rejected, str(path))
    )


def recheck():
    """Apply the allowed-folder rule to the folder in use again, bounded
    (before a prune or a move reads it); True when it still passes. A folder
    that fails is unavailable from now on."""
    parsed = _parsed
    if parsed.mode != FOLDER_MODE or parsed.problem is not None:
        return False
    return _verify_in_force(parsed)


def _verify_in_force(parsed):
    """Apply the allowed-folder rule to the setting in force (the probe, or
    a check after the package's text-only import); True when it passed."""
    global _parsed, _available, _problem, _verified
    with _state_lock:
        if _parsed is not parsed:
            return False  # the setting changed already
        epoch_now = _epoch
    checked, verified = _verify(parsed, epoch_now)
    with _state_lock:
        if _parsed is not parsed:
            return False  # the setting changed meanwhile
        if checked.problem is not None:
            _parsed, _available, _problem = checked, False, checked.problem
            logger.warning(
                "The thumbnail folder is not an allowed folder: originals are "
                "shown and nothing is written there"
            )
        elif not verified:
            _available, _problem = False, "unreachable"
        _verified = verified
    return verified


def _set_keys(parsed, marker):
    """Take the keys of a marker just written (availability unchanged). It
    claims a check order of its own, so a check that read the marker before
    this write never publishes its older keys over it."""
    global _published_order
    order = _probe.claim_order()
    with _state_lock:
        if _parsed is not parsed:
            return
        _published_order = max(_published_order, order)
        keys = dict((marker or {}).get("keys") or {})
        if keys != _keys:
            _keys.clear()
            _keys.update(keys)
            _key_cache.clear()


def set_cleanup(entries):
    """The setting's ``cleanup`` after a removal was committed."""
    global _parsed
    with _state_lock:
        _parsed = replace(_parsed, cleanup=tuple(entries))


def mark_invalid():
    """The setting cannot be used (a startup check that failed): folder
    mode stays in force, unavailable, so nothing is written anywhere."""
    global _parsed, _available, _problem
    with _state_lock:
        if _parsed.mode != FOLDER_MODE:
            _parsed = preview_location.ParsedLocation(
                mode=FOLDER_MODE, problem="invalid"
            )
        else:
            _parsed = replace(_parsed, problem="invalid")
        _available, _problem = False, "invalid"


def _set_state(parsed, available, problem, marker, order):
    """Publish a check's answer, unless a check that started later already
    published (two callers can finish out of order, #611)."""
    global _available, _problem, _published_order
    with _state_lock:
        if _parsed is not parsed:
            return  # the setting changed meanwhile
        if order < _published_order:
            return
        _published_order = order
        _available, _problem = available, problem
        keys = dict((marker or {}).get("keys") or {})
        if keys != _keys:
            _keys.clear()
            _keys.update(keys)
            _key_cache.clear()


def note_failure(parsed=None):
    """A store call failed or stalled: unreachable until the probe finds the
    folder again (requests do no store I/O meanwhile). *parsed* is the
    setting the call started under (#690): a failure from a setting no
    longer in force is ignored, so it never marks a newly configured folder
    unreachable."""
    global _available, _problem
    if parsed is None:
        parsed = _parsed
    if parsed.mode != FOLDER_MODE:
        return
    with _state_lock:
        if _parsed is not parsed:
            return  # the setting changed meanwhile
        _available, _problem = False, "unreachable"
    _probe.wake()


@contextmanager
def store_io():
    """Around a store call in folder mode: an I/O error (other than a file
    that is not there, or one already there) or a call over IO_BUDGET marks
    the folder unreachable. The call is bound to the setting it started
    under (#690)."""
    parsed = _parsed
    if parsed.mode != FOLDER_MODE:
        yield
        return
    started = _clock()
    try:
        yield
    except OSError as error:
        # An answer about one path, not a failing folder: a key folder
        # another writer already made raises FileExistsError (#685).
        if not isinstance(
            error, (FileNotFoundError, NotADirectoryError, FileExistsError)
        ):
            note_failure(parsed)
        raise
    finally:
        if _clock() - started > IO_BUDGET:
            note_failure(parsed)


class _Probe:
    """The background check of the thumbnail folder (one thread, one check
    at a time; a stuck check is left to finish on its own thread)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._checking = None
        self._order = 0

    def check(self, path, expected_id):
        """``folder_state`` within IO_BUDGET; see :meth:`ordered_check`."""
        return self.ordered_check(path, expected_id)[0]

    def claim_order(self):
        """A new order number for an answer published without a check (a
        marker just written): every check started before it is older."""
        with self._lock:
            self._order += 1
            return self._order

    def latest_order(self):
        """The order number of the check started last."""
        with self._lock:
            return self._order

    def ordered_check(self, path, expected_id):
        """``(folder_state, order)`` within IO_BUDGET; raises TimeoutError.

        ``order`` grows with each check started, so answers can be published
        in the order they looked. The answer comes from a check that started
        after this call: one already running may have looked before what the
        caller just did, so it is waited for (never run twice at once; a stuck
        one times out here) and followed by a new one."""
        key = (path, expected_id)
        with self._lock:
            earlier = self._running(key)
            pending = None if earlier else self._start_check(path, expected_id)
        if earlier:
            self._wait(earlier)
            with self._lock:
                # One another caller started meanwhile is new enough to join.
                pending = self._running(key) or self._start_check(path, expected_id)
        self._wait(pending)
        with self._lock:
            if self._checking is pending:
                self._checking = None
        if "error" in pending[2]:
            raise pending[2]["error"]
        return pending[2]["value"], pending[2]["order"]

    def _running(self, key):
        """The check of *key* still running (lock held), else None."""
        pending = self._checking
        if pending is None or pending[0] != key or pending[1].is_set():
            return None
        return pending

    @staticmethod
    def _wait(pending):
        if not pending[1].wait(IO_BUDGET):
            raise TimeoutError("the thumbnail folder did not answer in time")

    def _start_check(self, path, expected_id):
        """Start one check on its own thread (lock held)."""
        self._order += 1
        result = {"order": self._order}
        done = threading.Event()

        def run():
            try:
                result["value"] = preview_location.folder_state(path, expected_id)
            except BaseException as error:  # check() re-raises it in the caller
                result["error"] = error
            finally:
                done.set()

        pending = ((path, expected_id), done, result)
        self._checking = pending
        threading.Thread(target=run, name=PROBE_THREAD + "-check", daemon=True).start()
        return pending

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            # Each thread has its own stop: a stopped one never resumes.
            stop = self._stop = threading.Event()
            thread = threading.Thread(
                target=self._run, args=(stop,), name=PROBE_THREAD, daemon=True
            )
            try:
                thread.start()
            except RuntimeError:
                return  # refused at interpreter exit: no probe
            self._thread = thread

    def _run(self, stop):
        while not stop.is_set():
            self._wake.wait(PROBE_INTERVAL)
            self._wake.clear()
            if stop.is_set():
                return
            try:
                refresh()
            except Exception:  # one failed check never stops the probe
                logger.debug("Thumbnail folder check failed", exc_info=True)

    def wake(self):
        self._wake.set()

    def stop(self, timeout=2.0):
        """Stop the probe; True when its thread ended."""
        with self._lock:
            thread, self._thread = self._thread, None
        self._stop.set()
        self._wake.set()
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout)
        return not thread.is_alive()


_probe = _Probe()


def stop_probe(timeout=2.0):
    """Stop the folder probe (the package teardown, tests)."""
    return _probe.stop(timeout)


# ── stores ───────────────────────────────────────────────────────────


def source_folder(root):
    """``<source>/thumbnails``: the store in source mode, a leftover in
    folder mode."""
    return Path(root) / PREVIEW_FOLDER


def store_container(root, location=None):
    """The folder a store of *root* must stay inside: the source itself, or
    the thumbnail folder in folder mode."""
    location = location or current()
    if location.mode == FOLDER_MODE:
        return Path(location.path) if location.path else None
    return Path(root)


def _identity(root):
    return os.path.normcase(os.path.realpath(str(root)))


def _lookup_key(root):
    spelling = str(root)
    with _state_lock:
        if spelling in _key_cache:
            return _key_cache[spelling]
        keys = dict(_keys)
    key = preview_location.find_key(
        keys,
        spelling,
        _identity(root),
        preview_location.file_identity(root),
    )
    if key is not None:
        with _state_lock:
            _key_cache[spelling] = key
    return key


def store_dir(root, location=None):
    """The store of *root*: ``<source>/thumbnails``, or in folder mode
    ``<folder>/<key>`` (None while the folder is unavailable or before the
    source has a key: a reader then finds no preview)."""
    location = location or current()
    if location.mode == SOURCE_MODE:
        return Path(root) / PREVIEW_FOLDER
    if not location.available or not location.path:
        return None
    key = _lookup_key(root)
    return None if key is None else _key_folder(location.path, key)


def _key_folder(folder, key):
    """``<folder>/<key>``, only for a key that is one folder name directly
    below the thumbnail folder (a marker is data, never a path)."""
    if not preview_location.valid_key(key):
        return None
    store = Path(folder) / key
    if store.parent != Path(folder) or store.name != key:
        return None
    return store


def ensure_store(root, location=None, *, create=False):
    """``store_dir`` for a writer: in folder mode a source without a key gets
    one (recorded in the marker); with *create* its key folder is made (never
    the thumbnail folder itself). None while the folder is unavailable, and
    for a key folder that is a link, junction or reparse point: nothing is
    planned, written or removed through it."""
    location = location or current()
    store = store_dir(root, location)
    if location.mode == SOURCE_MODE or (store is None and not location.available):
        return store
    if store is None:
        store = _assign_key(root, location)
        if store is None:
            return None
    try:
        with store_io():
            linked = preview_location.is_link_like(store)
    except OSError:
        return None
    if linked:
        logger.warning(f"Skipping the thumbnail folder {store}: it is a link")
        return None
    if create:
        try:
            with store_io():
                os.mkdir(store)
        except FileExistsError:
            pass  # already there: another writer made the key folder
        except OSError:
            return None
    return store


def _assign_key(root, location):
    parsed = _parsed
    if location.path != parsed.path:
        return None
    spelling = str(root)
    identity = _identity(root)
    dev_ino = preview_location.file_identity(root)
    assigned = {}

    def add(marker):
        if marker.get("id") != parsed.id:
            raise ValueError("another folder's marker")  # marker-mismatch
        keys = marker["keys"]
        key = preview_location.find_key(keys, spelling, identity, dev_ino)
        if key is None:
            taken = {
                k: preview_location.entry_identity_hash(v) for k, v in keys.items()
            }
            key = preview_location.source_key(spelling, identity, taken)
            keys[key] = preview_location.marker_entry(
                spelling, identity, dev_ino, parsed.install
            )
        assigned["key"] = key

    try:
        with write_lock, store_io():
            marker = preview_location.write_marker(location.path, add)
    except (OSError, ValueError):
        return None
    _set_keys(parsed, marker)
    return _key_folder(location.path, assigned["key"])


def may_write(path, location=None):
    """The one ownership check every preview write and delete passes.

    Source mode: True (the callers' own root rules apply, as before). Folder
    mode: *path* lies below a source key folder of the thumbnail folder,
    lexically and resolved, and no link, junction or reparse point sits
    anywhere from the key folder down to it (the file itself included).
    """
    parsed = _parsed
    location = location or current()
    if location.mode == SOURCE_MODE:
        return True
    if not location.path:
        return False
    folder = Path(os.path.abspath(location.path))
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(folder)
    except ValueError:
        return False
    if len(relative.parts) < 2 or ".." in relative.parts:
        return False
    store = _key_folder(folder, relative.parts[0])
    if store is None or not _within(path, folder):
        return False
    try:
        return _no_link_below(store, path)
    except OSError:
        note_failure(parsed)
        return False


def make_parent(dst, location=None):
    """Make the folders a preview *dst* is written into. In folder mode only
    folders below the thumbnail folder are made, never the folder itself,
    and only while it holds this install's marker (an unplugged drive or an
    unmounted mount point raises FileNotFoundError); a *dst* that does not
    pass ``may_write`` raises PermissionError."""
    parsed = _parsed
    location = location or current()
    dst = Path(dst)
    if location.mode == SOURCE_MODE or not location.path:
        if location.mode != SOURCE_MODE:
            raise FileNotFoundError(errno.ENOENT, "thumbnail folder unavailable")
        dst.parent.mkdir(parents=True, exist_ok=True)
        return
    folder = Path(os.path.abspath(location.path))
    with store_io():
        if not location.available or not folder.is_dir():
            raise FileNotFoundError(errno.ENOENT, "thumbnail folder unavailable")
        try:
            marker = preview_location.read_marker(str(folder))
        except preview_location.NotAllowed:
            marker = None
        if marker is None or marker.get("id") != parsed.id:
            note_failure(parsed)
            raise FileNotFoundError(errno.ENOENT, "thumbnail folder unavailable")
        if not may_write(dst, location):
            raise PermissionError(errno.EACCES, "outside the thumbnail folder")
        current_folder = folder
        for part in Path(os.path.abspath(dst.parent)).relative_to(folder).parts:
            current_folder = current_folder / part
            try:
                os.mkdir(current_folder)
            except FileExistsError:
                pass  # already there: another writer made this folder
            if preview_location.is_link_like(current_folder):
                raise PermissionError(errno.EACCES, "a link in the thumbnail folder")


def store_is_link(store, location=None):
    """Whether a store folder is a link (a junction or reparse point too in
    folder mode): it is skipped by sweeps and refused by clears."""
    location = location or current()
    if location.mode == SOURCE_MODE:
        return Path(store).is_symlink()
    return preview_location.is_link_like(store)


def given_store(root, store):
    """A caller's explicit store argument: the default spelling
    (``<root>/thumbnails``) means the resolver's store; another folder (only
    tests pass one) is used as given."""
    store = Path(store)
    if store == Path(root) / PREVIEW_FOLDER:
        return store_dir(root)
    return store


def preview_path(root, media_rel, ext=None, location=None, *, create=False):
    """Where the preview of *media_rel* (relative to *root*) is, or is to be
    written (*create*: a writer, which gives a new source its key), in *ext*
    (the extension written now when None)."""
    if create:
        store = ensure_store(root, location)
    else:
        store = store_dir(root, location)
    if store is None:
        return None
    if ext is None:
        from .thumbnail_encode import writer_settings

        ext = writer_settings().extension
    return store / (thumbnail_settings.preview_stem(media_rel) + ext)


def request_path(root, parts, location=None):
    """The disk path of the URL parts ``("thumbnails", ...)``, or None when
    *parts* is not under an exact ``thumbnails`` first part or the store has
    no place for it. The text is checked before (``is_preview_text``)."""
    parts = tuple(parts)
    if len(parts) < 2 or parts[0] != PREVIEW_FOLDER:
        return None
    store = store_dir(root, location)
    if store is None:
        return None
    return store.joinpath(*parts[1:])


def _no_link_below(store, path):
    """No folder from *store* down to *path* (and *store* itself) is a link,
    junction or reparse point (lexical walk, one lstat each)."""
    store = Path(os.path.abspath(store))
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(store)
    except ValueError:
        return False
    current = store
    for part in ("",) + relative.parts:
        current = current / part if part else current
        if preview_location.is_link_like(current):
            return False
    return True


def owns(root, path, location=None):
    """Whether *path* lies inside the store of *root*, resolved: the store
    stays inside its container and no link takes *path* out of the store.
    In folder mode no link, junction or reparse point may sit anywhere from
    the store down to *path*."""
    location = location or current()
    store = store_dir(root, location)
    if store is None:
        return False
    container = store_container(root, location)
    if not (_within(store, container) and _within(path, store)):
        return False
    if location.mode == SOURCE_MODE:
        return True
    return may_write(path, location)


# ── preview text ─────────────────────────────────────────────────────


def is_preview_text(filepath):
    """URL text naming a preview: ``thumbnails/<...>/<name>_thumb<ext>``.

    Text only, before any join: no backslash (on Windows; on POSIX it is part
    of a name, #646), drive or stream colon, and no
    empty, ``.`` or ``..`` segment; ``thumbnails`` exactly as the first part
    and nowhere else among the folders; the extension, in any case, one a
    preview may carry (``X_thumb.JPG`` of an older release included).
    """
    if not filepath or ":" in filepath or (os.sep == "\\" and "\\" in filepath):
        return False
    parts = filepath.split("/")
    if len(parts) < 2 or parts[0] != PREVIEW_FOLDER:
        return False
    if any(part in ("", ".", "..") for part in parts):
        return False
    if PREVIEW_FOLDER in parts[1:-1]:
        return False
    stem, extension = os.path.splitext(parts[-1])
    return (
        stem.endswith(thumbnail_settings.THUMB_SUFFIX)
        and len(stem) > len(thumbnail_settings.THUMB_SUFFIX)
        and extension.lower() in thumbnail_settings.THUMBNAIL_EXTENSIONS
    )


# ── writes ───────────────────────────────────────────────────────────


class _WriteGuard:
    """``guard()`` for one preview write: true while the location has not
    changed since the write started and *hold* (if any) allows it."""

    __slots__ = ("generation", "_hold")

    def __init__(self, hold=None):
        self.generation = _generation
        self._hold = hold

    def __call__(self):
        if self.generation != _generation:
            return False
        return self._hold is None or bool(self._hold())


def write_guard(hold=None):
    """Take when a preview write starts; hand to its final rename."""
    if isinstance(hold, _WriteGuard):
        return hold
    return _WriteGuard(hold)


@contextmanager
def committed(guard=None):
    """Around a preview's final rename: holds ``write_lock`` and yields
    whether the write may land (``guard()``, re-checked under the lock)."""
    with write_lock:
        yield guard is None or bool(guard())
