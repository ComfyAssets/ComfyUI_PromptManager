"""The thumbnail location setting (#320): parsing, validation, source keys
and the thumbnail folder's marker.

``preview_store`` holds the runtime state and maps paths; this module holds
the rules it applies. Nothing here keeps state.

Schema (config.json ``thumbnails.location``)::

    {"mode": "folder", "path": "D:\\\\Thumbs", "id": "<uuid4>",
     "install": "<uuid4>", "cleanup": []}

The default (and a missing key) is ``{"mode": "source"}``: previews inside
each source. An invalid value never falls back to the sources: it parses as
a folder location with problem ``invalid``, so nothing is written anywhere.

Layout in folder mode: ``<folder>/<source key>/<rel dir>/<stem>_thumb<ext>``.
A source key is a readable slug plus a short hash of the source's identity
(``output-3f9a2c1b``), assigned once and stored in the marker
``.promptmanager-thumbnails.json`` with the identity it belongs to.
"""

import errno
import hashlib
import json
import logging
import ntpath
import os
import posixpath
import re
import stat as stat_module
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import thumbnail_roots

try:
    from ...utils import library_location
except ImportError:  # tests import the package top-level
    from utils import library_location

logger = logging.getLogger("prompt_manager.thumbnails")

SOURCE_MODE = "source"
FOLDER_MODE = "folder"
MARKER_NAME = ".promptmanager-thumbnails.json"
MARKER_VERSION = 1
# Beside the marker while one process re-reads, changes and replaces it.
MARKER_LOCK_NAME = ".promptmanager-thumbnails.lock"
# A source's own preview folder (``preview_store.PREVIEW_FOLDER``).
SOURCE_STORE_NAME = "thumbnails"
MARKER_LOCK_TIMEOUT = 1.5  # a writer waits this long (under preview_store.IO_BUDGET)
MARKER_LOCK_STALE = 30.0  # a lock this old was left by a writer that died
MARKER_LOCK_POLL = 0.02
# A source key: one folder name, a slug and a 8-16 hex hash (``source_key``).
KEY_PATTERN = re.compile(r"^[a-z0-9_-]{1,24}-[0-9a-f]{8,16}$")
# A marker is a few keys; anything larger is not ours.
MAX_MARKER_BYTES = 4 * 2**20
# OS metadata files a folder may hold and still count as empty.
OS_METADATA = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
KEY_HASH_LENGTHS = (8, 12, 16)
SLUG_LENGTH = 24
# Folder + the longest key (24 + 1 + 16) + this margin must fit (Windows).
WINDOWS_FOLDER_LIMIT = 247
LONGEST_KEY = SLUG_LENGTH + 1 + KEY_HASH_LENGTHS[-1]
PATH_MARGIN = 40
# A validation stat on a share that does not answer in time is unavailable.
VALIDATION_TIMEOUT = 5.0
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

_HASH = re.compile(r"[0-9a-f]{64}")

_BAD_CHARS = thumbnail_roots.BAD_CHARS

# Problem codes, their HTTP status and the text the UI shows (no path).
MESSAGES = {
    "location-not-absolute": (
        400,
        "Enter a full folder path, such as D:\\Thumbnails or /mnt/fast/thumbnails.",
    ),
    "location-device-path": (
        400,
        "Enter the folder as a drive letter path, without \\\\?\\.",
    ),
    "location-network-path": (
        400,
        "Thumbnails can't be kept on a network share. Use the default folder or "
        "a folder on a local drive listed in PROMPT_MANAGER_THUMBNAIL_ROOTS.",
    ),
    "location-not-allowed": (
        400,
        "Choose the default folder or a folder name under one of the folders "
        "listed in PROMPT_MANAGER_THUMBNAIL_ROOTS.",
    ),
    "location-invalid-name": (
        400,
        "This folder name can't be used on Windows. Choose another name.",
    ),
    "location-too-broad": (
        400,
        "Choose a folder inside a drive or share, not the drive itself.",
    ),
    "location-served": (
        400,
        "Choose a folder outside your image sources and ComfyUI's output, input "
        "and temp folders.",
    ),
    "location-node-folder": (
        400,
        "Choose a folder outside the Prompt Manager node folder.",
    ),
    "location-contains-source": (
        400,
        "This folder contains an image source. Choose a folder beside it instead.",
    ),
    "location-same": (400, "Thumbnails are already stored here."),
    "location-changed": (
        409,
        "A thumbnail folder changed since the review. Review the move again.",
    ),
    "location-linked-store": (
        409,
        "A folder Prompt Manager would use inside it is a link. Remove the link "
        "or choose another folder.",
    ),
    "location-inside-current": (
        400,
        "This folder is inside the thumbnail folder in use. Choose a folder "
        "outside it.",
    ),
    "location-parent-missing": (
        400,
        "The folder that would hold it doesn't exist. Check the path and that its "
        "drive is connected.",
    ),
    "location-unavailable": (
        409,
        "This folder can't be reached right now. Check that its drive or share is "
        "connected.",
    ),
    "location-not-empty": (
        409,
        "This folder already holds other files. Choose an empty folder or one "
        "Prompt Manager used before.",
    ),
    "location-not-writable": (
        409,
        "Prompt Manager can't write to this folder. Check its permissions.",
    ),
    "location-path-too-long": (
        400,
        "This path is too long for Windows. Choose a shorter folder path.",
    ),
    "insufficient-space": (
        507,
        "There is not enough space for the thumbnails. Free some space or choose "
        "another folder.",
    ),
    "location-needs-move": (
        409,
        "Use Move thumbnails in System › Sources & scans.",
    ),
}
HOLDS_THUMBNAILS_REASON = "This folder holds Prompt Manager's thumbnails."


def message(code):
    """``(status, text)`` of a problem code."""
    return MESSAGES[code]


# ── parsing ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ParsedLocation:
    """A ``thumbnails.location`` value, checked as data (no filesystem)."""

    mode: str = SOURCE_MODE
    path: str | None = None
    id: str | None = None
    install: str | None = None
    cleanup: tuple = field(default_factory=tuple)
    problem: str | None = None

    def to_config(self):
        """The config.json form (``invalid`` values are never written)."""
        if self.mode == SOURCE_MODE:
            value = {"mode": SOURCE_MODE}
        else:
            value = {"mode": FOLDER_MODE, "path": self.path, "id": self.id}
        if self.install:
            value["install"] = self.install
        value["cleanup"] = list(self.cleanup)
        return value


def _cleanup(value):
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, dict))


def parse_location(value, *, flavor=os.path):
    """The location a ``thumbnails.location`` value names.

    Missing: inside each source. Anything else that is not a well-formed
    location (an unknown mode, a relative path, a missing id) becomes a
    folder location with problem ``invalid``: never a silent fall-back.
    """
    if value is None:
        return ParsedLocation()
    if not isinstance(value, dict):
        return ParsedLocation(mode=FOLDER_MODE, problem="invalid")
    mode = value.get("mode", SOURCE_MODE)
    install = value.get("install") if isinstance(value.get("install"), str) else None
    cleanup = _cleanup(value.get("cleanup"))
    if mode == SOURCE_MODE:
        return ParsedLocation(install=install, cleanup=cleanup)
    if mode != FOLDER_MODE:
        return ParsedLocation(mode=FOLDER_MODE, problem="invalid", cleanup=cleanup)
    path, marker_id = value.get("path"), value.get("id")
    if (
        not isinstance(path, str)
        or form_problem(path, flavor=flavor) is not None
        or not isinstance(marker_id, str)
        or not marker_id.strip()
    ):
        return ParsedLocation(
            mode=FOLDER_MODE,
            path=path if isinstance(path, str) else None,
            problem="invalid",
            cleanup=cleanup,
        )
    return ParsedLocation(
        mode=FOLDER_MODE,
        path=flavor.abspath(path),
        id=marker_id,
        install=install,
        cleanup=cleanup,
    )


# ── form (text only) ─────────────────────────────────────────────────


def _is_windows(flavor):
    return flavor is ntpath or getattr(flavor, "__name__", "") == "ntpath"


def form_problem(path, *, flavor=os.path):
    """The text-only problem of *path*, or None (no filesystem access).

    ``\\\\?\\`` and ``\\\\.\\`` prefixes, relative, drive-relative (``C:x``)
    and root-relative (``\\x``) spellings, and names Windows cannot hold
    (checked on every OS: the folder may be moved to Windows).
    """
    if not isinstance(path, str) or not path.strip() or path != path.lstrip():
        return "location-not-absolute"
    if thumbnail_roots.is_network_path(path):
        return "location-network-path"
    if thumbnail_roots.is_device_path(path):
        return "location-device-path"
    if _is_windows(flavor):
        drive, rest = ntpath.splitdrive(path)
        if not drive or not rest.startswith(("\\", "/")):
            return "location-not-absolute"
    elif not posixpath.isabs(path):
        return "location-not-absolute"
    drive, rest = flavor.splitdrive(path)
    for part in re.split(r"[\\/]+", rest):
        if not part:
            continue
        if (
            thumbnail_roots.is_device_name(part)
            or part.endswith((".", " "))
            or _BAD_CHARS.search(part)
        ):
            return "location-invalid-name"
    return None


def is_too_broad(path, *, home=None, flavor=os.path):
    """A filesystem or share root, or the home folder itself."""
    normalized = flavor.normpath(path)
    drive, rest = flavor.splitdrive(normalized)
    if rest in ("", "\\", "/"):
        return True
    home = home if home is not None else os.path.expanduser("~")
    return bool(home) and flavor.normcase(normalized) == flavor.normcase(
        flavor.normpath(home)
    )


def too_long_for_windows(path, long_paths=None):
    """Folder + the longest key + a margin over the folder limit (Windows
    without long paths; *long_paths* injects the registry answer)."""
    if long_paths is None:
        long_paths = long_paths_enabled()
    if long_paths:
        return False
    return len(path) + 1 + LONGEST_KEY + PATH_MARGIN > WINDOWS_FOLDER_LIMIT


def long_paths_enabled():
    """``LongPathsEnabled`` on Windows (True on other systems)."""
    if os.name != "nt":
        return True
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\FileSystem",
        ) as key:
            return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        return False


# ── links ────────────────────────────────────────────────────────────


def is_link_like(path):
    """A symlink, a junction or any reparse point (one lstat), or missing.

    Raises OSError other than "not found" (an unreachable share).
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat_module.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    if attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction and is_junction(path))


def walk_down(base, path):
    """``(deepest, linked)`` on the way from the trusted folder *base* down
    to *path* (#685 round 4), never through a link: one lstat per component
    below *base*, top down, so no component is looked up through a link
    above it. ``deepest`` is the last existing component checked (*base*
    when none below it exists); ``linked`` the first that is a link, a
    junction or cannot be checked (a link back inside the folder too), else
    None. A *path* not below *base* by its text counts as linked."""
    base_text = os.path.abspath(str(base))
    path_text = os.path.abspath(str(path))
    try:
        relative = os.path.relpath(path_text, base_text)
    except ValueError:  # another drive
        return Path(base_text), Path(path_text)
    if relative == os.curdir:
        return Path(base_text), None
    parts = Path(relative).parts
    if not parts or parts[0] == os.pardir or os.path.isabs(relative):
        return Path(base_text), Path(path_text)
    current = Path(base_text)
    for part in parts:
        below = current / part
        try:
            if is_link_like(below):
                return current, below
            info = os.lstat(below)
        except FileNotFoundError:
            return current, None
        except (OSError, ValueError):
            return current, below
        current = below
        if not stat_module.S_ISDIR(info.st_mode):
            break
    return current, None


def _entry_linked(entry):
    """A DirEntry that is a link, a junction or a reparse point, told
    without following it (its own lstat data only)."""
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None and is_junction():
        return True
    if os.name == "nt":
        info = entry.stat(follow_symlinks=False)
        return bool(
            getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
        )
    return False


def walk_no_follow(top):
    """``os.walk(top)`` (top down) that never follows a link (#685 review
    4): each entry is classified without following before anything else
    asks about it, and only real folders are descended into. A link, a
    junction or a reparse point is listed with the files (the callers'
    own link checks skip it); an entry that cannot be checked is left out.
    Callers may prune *dirs* in place, as with ``os.walk``."""
    pending = [str(top)]
    while pending:
        folder = pending.pop()
        dirs, files = [], []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if _entry_linked(entry):
                            files.append(entry.name)
                        elif entry.is_dir(follow_symlinks=False):
                            dirs.append(entry.name)
                        else:
                            files.append(entry.name)
                    except OSError:
                        continue
        except OSError:
            continue
        yield folder, dirs, files
        pending.extend(os.path.join(folder, name) for name in reversed(dirs))


def first_link(base, path):
    """The first link (or uncheckable component) below *base* on the way
    to *path*, else None; see :func:`walk_down`."""
    return walk_down(base, path)[1]


# ── confinement (#685) ───────────────────────────────────────────────


class NotAllowed(ValueError):
    """A folder that may not hold thumbnails, or a path outside it."""


def default_folder():
    """``<data folder>/data/thumbnails`` (D7B), or None when unknown."""
    try:
        return library_location.cache_dir("thumbnails")
    except Exception:  # no data folder can be decided: no default
        return None


def _folded(path):
    return os.path.normcase(os.path.normpath(path))


def _linked(path):
    """A link, junction or reparse point (missing is not); an unreachable
    path counts as linked: it is never followed."""
    try:
        return is_link_like(path)
    except (OSError, ValueError):
        return True


def _anchored_default(default):
    """Where the default folder must resolve: ``<data folder>/data/
    thumbnails`` with the data folder resolved, or None when *default* does
    not have those components (#685: an anchor independent of the default
    itself)."""
    absolute = os.path.abspath(default)
    data = os.path.dirname(absolute)
    if os.path.basename(absolute) != SOURCE_STORE_NAME:
        return None
    if os.path.basename(data) != "data":
        return None
    anchor = os.path.dirname(data)
    return os.path.join(os.path.realpath(anchor), "data", SOURCE_STORE_NAME)


def _allowed_default(absolute, default):
    if thumbnail_roots.is_remote_drive(absolute):
        return None  # the drive type first, before the folder is looked at
    expected = _anchored_default(default)
    if expected is None:
        return None
    # Never through a link: the data/ folder holding the default, then the
    # default itself, are real folders (or still missing, to be made).
    if _linked(os.path.dirname(absolute)) or _linked(absolute):
        return None
    resolved = os.path.realpath(absolute)
    if thumbnail_roots.on_network_share(absolute, resolved):
        return None
    return resolved if _folded(resolved) == _folded(expected) else None


def _lexical_root(path, listed):
    """The listed root whose spelling is *path*'s parent, by text alone."""
    parent = _folded(os.path.dirname(path))
    for root in listed:
        if parent in (_folded(root.path), _folded(root.spelling)):
            return root
    return None


def allowed_folder(path, *, roots=None, default=library_location._UNSET, reason=None):
    """The resolved thumbnail folder *path* names when it may hold
    thumbnails, else None. The one rule every caller uses.

    Allowed: the default folder, or a folder directly inside a listed root
    (``thumbnail_roots``), named by the name rules. The text is checked first
    (form, network and device spellings, a listed parent): anything else is
    refused without touching the filesystem. Only then are root and folder
    resolved with ``os.path.realpath``: the result must stay directly inside
    the resolved root (``commonpath``) under the same name, and so is
    anything that resolves to another place. Nothing on a network share is
    allowed, mapped drives included (``thumbnail_roots.on_network_share``).

    The folder itself is never a link, junction or reparse point; the root
    is checked again (still the real folder it was at startup); the default
    must resolve to ``data/thumbnails`` in the resolved data folder.
    Filesystem calls here are not bounded: use ``allowed_folder_within``
    where a share that does not answer must not hold up the caller.
    """
    if not isinstance(path, str) or form_problem(path) is not None:
        return None
    listed = thumbnail_roots.roots() if roots is None else tuple(roots)
    if default is library_location._UNSET:
        default = default_folder()
    absolute = os.path.abspath(path)
    if default and _folded(absolute) == _folded(os.path.abspath(default)):
        return _allowed_default(absolute, default)
    name = os.path.basename(absolute)
    if thumbnail_roots.name_problem(name) is not None:
        return None
    root = _lexical_root(absolute, listed)
    if root is None:
        return None
    if thumbnail_roots.is_remote_drive(absolute):
        return None  # the drive type first, before the folder is looked at
    state = thumbnail_roots.root_state(root)
    if state == thumbnail_roots.OUTAGE and reason is not None:
        reason.append(thumbnail_roots.OUTAGE)  # retried, never latched
    if state != thumbnail_roots.USABLE or _linked(absolute):
        return None
    resolved = os.path.realpath(absolute)
    if thumbnail_roots.on_network_share(absolute, resolved):
        return None
    folded_root, folded = _folded(root.path), _folded(resolved)
    try:
        if os.path.commonpath([folded_root, folded]) != folded_root:
            return None
    except ValueError:  # another drive
        return None
    if os.path.dirname(folded) != folded_root:
        return None
    if os.path.basename(folded) != os.path.normcase(name):
        return None
    return resolved


def allowed_folder_within(path, timeout=None, **kwargs):
    """``allowed_folder`` on a worker thread; raises TimeoutError past
    *timeout* (VALIDATION_TIMEOUT by default): a share that does not answer
    never holds up the caller."""
    return _timed(
        lambda: allowed_folder(path, **kwargs),
        VALIDATION_TIMEOUT if timeout is None else timeout,
    )


def folder_for_request(location, *, roots=None, default=library_location._UNSET):
    """The folder a request's ``{"mode": "folder", "root", "name"}`` names,
    built here from the root as the operator spelled it (``allowed_folder``
    resolves it); None for anything else (a ``path``, an unknown root id, a
    bad name). No filesystem access."""
    if not isinstance(location, dict) or "path" in location:
        return None
    root_value, name = location.get("root"), location.get("name")
    if root_value == thumbnail_roots.DEFAULT_ROOT:
        if name is not None:
            return None
        if default is library_location._UNSET:
            default = default_folder()
        return os.path.abspath(default) if default else None
    listed = thumbnail_roots.roots() if roots is None else tuple(roots)
    root = thumbnail_roots.find_root(root_value, listed)
    if root is None or thumbnail_roots.name_problem(name) is not None:
        return None
    return os.path.join(root.spelling, name)


def describe_folder(path, *, roots=None, default=library_location._UNSET):
    """``(root id or "default", name)`` of an allowed *path* by its text,
    else ``(None, None)``. No filesystem access."""
    if not isinstance(path, str) or form_problem(path) is not None:
        return None, None
    if default is library_location._UNSET:
        default = default_folder()
    absolute = os.path.abspath(path)
    if default and _folded(absolute) == _folded(os.path.abspath(default)):
        return thumbnail_roots.DEFAULT_ROOT, None
    listed = thumbnail_roots.roots() if roots is None else tuple(roots)
    root = _lexical_root(absolute, listed)
    if root is None:
        return None, None
    return root.id, os.path.basename(absolute)


# The kept folder (#685 round 7, maintainer ruling 2026-12-13): a local
# folder already in config.json that is not allowed keeps working. The
# setting in force is recorded at its first check, never a request's value:
# its folded spelling, where it resolved, and whether it was kept (an
# allowed folder that stops being allowed later is never kept). Records are
# kept per setting epoch (``preview_store.epoch``), and only the one in
# force counts, so a check still running for a setting that was replaced
# records nothing usable.
_kept_lock = threading.Lock()
_records = {}


def _keepable(path):
    """Where *path* resolves when it may be kept, else None: a local path
    whose text passes the form rules, that is no network share or mapped
    drive (spelling and resolved path) and is no link itself. The drive type
    and the text are checked before the folder is looked at."""
    if not isinstance(path, str) or form_problem(path) is not None:
        return None
    absolute = os.path.abspath(path)
    if thumbnail_roots.is_remote_drive(absolute) or _linked(absolute):
        return None
    resolved = os.path.realpath(absolute)
    if thumbnail_roots.on_network_share(absolute, resolved):
        return None
    return resolved


def _in_force():
    """The epoch of the setting in force, imported late: ``preview_store``
    imports this module."""
    from . import preview_store

    return preview_store.epoch()


def _record(owner=None):
    """``(spelling, resolved, kept)`` recorded for the epoch *owner* (the
    one in force by default), else None."""
    owner = _in_force() if owner is None else owner
    with _kept_lock:
        return _records.get(owner)


def settle_in_force(path, allowed, owner):
    """Where the folder of the setting of epoch *owner* (``preview_store``
    only; its
    *path* comes from config.json) may be used, given *allowed*, its
    ``allowed_folder`` answer; None when it may not. Its first check records
    it: an allowed folder as allowed, a local folder that is not as the kept
    folder. Later checks keep that verdict, and a kept folder must keep
    resolving where it did."""
    spelled = _folded(os.path.abspath(path))
    record = _record(owner)
    if record is not None and record[0] == spelled:
        if allowed is not None:
            if record[2]:  # allowed now: judged by the rule from now on
                _store(owner, spelled, allowed, False)
            return allowed
        return _kept_answer(path, record)
    if allowed is not None:
        resolved, kept = allowed, False
    else:
        resolved, kept = _keepable(path), True
        if resolved is None:
            return None
    _store(owner, spelled, resolved, kept)
    return resolved


def _store(owner, spelled, resolved, kept):
    with _kept_lock:
        _records[owner] = (spelled, resolved, kept)


def forget_kept():
    """Nothing recorded from now on (the setting in force changes)."""
    with _kept_lock:
        _records.clear()


def is_kept_spelling(path):
    """Whether *path* spells the kept folder in force, by text alone."""
    record = _record()
    if record is None or not record[2] or not isinstance(path, str):
        return False
    return _folded(os.path.abspath(path)) == record[0]


def _kept_answer(path, record):
    if not record[2] or _folded(os.path.abspath(path)) != record[0]:
        return None
    resolved = _keepable(path)
    if resolved is None or _folded(resolved) != _folded(record[1]):
        return None
    return resolved


def kept_folder(path):
    """The resolved kept folder in force when *path* spells it and it still
    resolves where it did when it was put in force, else None."""
    record = _record()
    if record is None or not isinstance(path, str):
        return None
    return _kept_answer(path, record)


def usable_folder(path):
    """The resolved *path* when thumbnails may be read and written there:
    an allowed folder, or the kept folder in force. Deleting in a folder
    being moved away from still needs ``allowed_folder``."""
    return allowed_folder(path) or kept_folder(path)


def require_allowed(folder):
    """The resolved *folder*; raises NotAllowed when it may not hold
    thumbnails (the second line of defense of every writer): an allowed
    folder or the kept folder in force (``usable_folder``)."""
    resolved = usable_folder(folder)
    if resolved is None:
        raise NotAllowed("not an allowed thumbnail folder")
    return resolved


def is_inside(path, folder):
    """Whether *path* resolves inside (or to) *folder* (both resolved)."""
    try:
        base = _folded(os.path.realpath(folder))
        target = _folded(os.path.realpath(path))
        return os.path.commonpath([base, target]) == base
    except ValueError:  # another drive
        return False


def require_inside(path, folder):
    """Raise NotAllowed unless *path* resolves inside *folder*."""
    if not is_inside(path, folder):
        raise NotAllowed("outside the thumbnail folder")


# ── source keys ──────────────────────────────────────────────────────


def slug(name):
    """``NFKD`` to ASCII, lower case, runs outside ``[a-z0-9_]`` as ``-``,
    trimmed and cut to 24 characters; empty becomes ``source``."""
    text = unicodedata.normalize("NFKD", str(name))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    text = re.sub(r"[^a-z0-9_]+", "-", text).strip("-")
    text = text[:SLUG_LENGTH].strip("-")
    return text or "source"


def source_key(spelling, identity, taken):
    """The key of a source: ``slug(basename) + "-" + sha256(identity)[:n]``.

    *taken* maps existing keys to their identity hash (``value_hash``); a
    key taken by another identity grows its hash to 12, then 16 characters.
    """
    base = slug(ntpath.basename(str(spelling).rstrip("\\/")))
    digest = hashlib.sha256(str(identity).encode("utf-8")).hexdigest()
    for length in KEY_HASH_LENGTHS:
        key = f"{base}-{digest[:length]}"
        owner = taken.get(key)
        if owner is None or owner == digest:
            return key
    raise ValueError("no free source key")


def file_identity(path):
    """``[st_dev, st_ino]`` of an existing folder, or None (no file ids)."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    if not info.st_ino:
        return None
    return [info.st_dev, info.st_ino]


def value_hash(value):
    """sha256 of a marker value (a spelling, an identity or ``[dev, ino]``):
    the marker records hashes, never host paths or file ids (#685)."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = ":".join(str(part) for part in value)
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def marker_entry(spelling, identity, dev_ino, install):
    """A marker entry for a source, in hashed form."""
    return {
        "path_hash": value_hash(spelling),
        "identity_hash": value_hash(identity),
        "dev_ino_hash": value_hash(list(dev_ino) if dev_ino else None),
        "install": install,
    }


def _entry_hash(entry, name):
    """An entry's ``<name>_hash``, or the hash of an old plain value."""
    hashed = entry.get(f"{name}_hash")
    if isinstance(hashed, str):
        return hashed
    plain = entry.get(name)
    if plain is None or plain == []:
        return None
    return value_hash(plain)


def entry_identity_hash(entry):
    """The identity hash of a marker entry (old plain entries included)."""
    return _entry_hash(entry, "identity") if isinstance(entry, dict) else None


def hashed_entry(entry):
    """*entry* as it is written: only the three hashes and the install
    (#685). An old entry's plain ``path``, ``identity`` and ``dev_ino`` become
    hashes; any other field (old or foreign) is dropped."""
    install = entry.get("install")
    kept = {
        f"{name}_hash": _clean_hash(_entry_hash(entry, name))
        for name in ("path", "identity", "dev_ino")
    }
    kept["install"] = install if isinstance(install, str) else None
    return kept


def _clean_hash(value):
    return value if isinstance(value, str) and _HASH.fullmatch(value) else None


def find_key(keys, spelling, identity, dev_ino):
    """The marker key of a source: the same configured spelling, then the
    same identity text, then the same file id; or None. Entries hold hashes;
    an old entry with plain values still matches."""
    keys = {k: v for k, v in keys.items() if valid_key(k) and isinstance(v, dict)}
    wanted = value_hash(spelling)
    for key, entry in keys.items():
        if _entry_hash(entry, "path") == wanted:
            return key
    wanted = value_hash(identity)
    for key, entry in keys.items():
        if _entry_hash(entry, "identity") == wanted:
            return key
    if dev_ino:
        wanted = value_hash(list(dev_ino))
        for key, entry in keys.items():
            if _entry_hash(entry, "dev_ino") == wanted:
                return key
    return None


# ── the marker ───────────────────────────────────────────────────────


def marker_path(folder):
    return os.path.join(folder, MARKER_NAME)


def read_marker(folder):
    """The marker in *folder* as a dict, or None (absent or unreadable as
    ours). OSError other than "not found" propagates (an unreachable share).
    A marker that is a link, junction or reparse point raises NotAllowed
    before anything is read through it (#685)."""
    if _linked(marker_path(folder)):
        raise NotAllowed("a linked marker")
    try:
        with open(marker_path(folder), "r", encoding="utf-8") as handle:
            text = handle.read(MAX_MARKER_BYTES + 1)
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeDecodeError):
        return None
    if len(text) > MAX_MARKER_BYTES:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str):
        return None
    data["keys"] = valid_keys(data.get("keys"))
    return data


def valid_key(key):
    """Whether *key* can name a source's folder: one folder name of the
    ``source_key`` form, never a separator, ``..`` or a drive."""
    return isinstance(key, str) and KEY_PATTERN.fullmatch(key) is not None


def valid_keys(keys):
    """The marker's keys that are safe to join onto the folder; a hand-edited
    or foreign entry that is not is dropped (and logged), never followed."""
    if not isinstance(keys, dict):
        return {}
    kept = {}
    for key, entry in keys.items():
        if valid_key(key) and isinstance(entry, dict):
            kept[key] = entry
        else:
            logger.warning(
                "Ignoring a thumbnail folder marker entry that is not a source " "key"
            )
    return kept


@contextmanager
def _marker_lock(folder):
    """Hold the folder's marker lock: a file made with ``O_CREAT | O_EXCL``
    (atomic on local disks and SMB/NFS shares, unlike ``flock``), so installs
    sharing the folder change the marker one at a time. A lock older than
    MARKER_LOCK_STALE was left by a writer that died and is taken over;
    waiting longer than MARKER_LOCK_TIMEOUT raises TimeoutError.

    On Windows a lock another writer just unlinked stays delete-pending while
    any handle to it is open, and creating it then answers "access denied"
    instead of "exists" (#674). That is waited out like a held lock; a folder
    that stays denied until the timeout reports its PermissionError."""
    require_allowed(folder)
    lock = os.path.join(folder, MARKER_LOCK_NAME)
    deadline = time.monotonic() + MARKER_LOCK_TIMEOUT
    while True:
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(MARKER_LOCK_POLL)
            continue
        except FileExistsError:
            _break_stale_lock(lock)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    errno.ETIMEDOUT, "the thumbnail folder marker is locked", lock
                )
            time.sleep(MARKER_LOCK_POLL)
            continue
        try:
            os.write(handle, f"{os.getpid()}\n".encode("ascii"))
        finally:
            os.close(handle)  # closed before any unlink (Windows)
        break
    try:
        yield
    finally:
        try:
            os.unlink(lock)
        except FileNotFoundError:
            pass  # taken over as stale by another writer: nothing to release


def _break_stale_lock(lock):
    """Remove *lock* when it is older than MARKER_LOCK_STALE (its writer
    died); a lock that changed since it was looked at is left alone."""
    try:
        before = os.lstat(lock)  # never through a link (#685)
    except FileNotFoundError:
        return
    if time.time() - before.st_mtime < MARKER_LOCK_STALE:
        return
    logger.warning(f"Taking over a stale thumbnail folder lock: {lock}")
    try:
        after = os.lstat(lock)
        if (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns):
            os.unlink(lock)
    except FileNotFoundError:
        pass  # another writer took it over first


def write_marker(folder, mutate):
    """Re-read the marker, apply ``mutate(marker)`` and write it atomically
    (a temp sibling renamed over it), all under the folder's marker lock so a
    second install sharing the folder never drops this one's change (and
    the other way round). Callers hold ``preview_store.write_lock`` (threads
    of this process). Returns the marker written; TimeoutError when another
    writer holds the lock too long. Raises NotAllowed for a folder that may
    not hold thumbnails (#685). Old plain entries are written hashed."""
    require_allowed(folder)
    with _marker_lock(folder):
        return _write_marker_locked(folder, mutate)


def _write_marker_locked(folder, mutate):
    current = read_marker(folder) or {}
    marker = {
        "version": MARKER_VERSION,
        "id": current.get("id"),
        "created_by_pm": bool(current.get("created_by_pm", False)),
        "keys": dict(current.get("keys") or {}),
    }
    mutate(marker)
    marker["keys"] = {
        key: hashed_entry(entry) if isinstance(entry, dict) else entry
        for key, entry in marker["keys"].items()
    }
    if not marker.get("id"):
        raise ValueError("a marker needs an id")
    target = marker_path(folder)
    temp = os.path.join(folder, f".{MARKER_NAME}.{uuid.uuid4().hex}.tmp")
    created = False
    try:
        # A new file of our own (never through a file or link already there),
        # closed before the rename (Windows).
        with _exclusive(temp, "w", encoding="utf-8") as handle:
            created = True
            json.dump(marker, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        # Checked again just before the rename (#685).
        require_allowed(folder)
        if is_link_like(temp) or is_link_like(target):
            raise NotAllowed("a link in the thumbnail folder")
        os.replace(temp, target)
    finally:
        if created:
            try:
                os.unlink(temp)
            except OSError:
                pass  # gone with the rename; a leftover is swept with the temps
    return marker


def _exclusive(path, mode, **kwargs):
    """Open a file that does not exist yet (``O_CREAT | O_EXCL``): never one
    already there, nor through a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(path, flags, 0o644), mode, **kwargs)


def new_id():
    return str(uuid.uuid4())


def init_folder(folder, *, created_by_pm=False):
    """The marker id of *folder*: an existing marker is adopted; a folder
    without one gets a new marker (new id, no keys). Raises NotAllowed for
    a folder that may not hold thumbnails, before reading it."""
    require_allowed(folder)
    existing = read_marker(folder)
    if existing is not None:
        return existing["id"]

    def create(marker):
        if not marker.get("id"):
            marker["id"] = new_id()
            marker["created_by_pm"] = created_by_pm

    return write_marker(folder, create)["id"]


def folder_state(path, expected_id):
    """``(available, problem, marker)`` of a configured thumbnail folder.

    Available: the folder exists, is a directory and not a link, junction or
    reparse point, and holds our marker with *expected_id*. Raises OSError
    when the folder cannot be reached (an I/O error other than not found).
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, "missing", None
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR):
            return False, "missing", None
        raise
    if is_link_like(path):
        return False, "invalid", None
    if not stat_module.S_ISDIR(info.st_mode):
        return False, "invalid", None
    try:
        marker = read_marker(path)
    except NotAllowed:
        return False, "invalid", None
    if marker is None:
        return False, "missing", None
    if marker["id"] != expected_id:
        return False, "marker-mismatch", marker
    return True, None, marker


def holds_only_metadata(path):
    """Whether an existing folder is empty but for OS metadata files."""
    with os.scandir(path) as entries:
        for entry in entries:
            name = entry.name.lower()
            if name in OS_METADATA or name.startswith("._"):
                continue
            return False
    return True


# ── validation ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Context:
    """What a location is checked against (gathered by the caller)."""

    roots: tuple = ()  # every image source of every root list
    contained: tuple = ()  # ComfyUI output/input/temp and the library folder
    node_folder: str | None = None
    default_path: str | None = None
    current_path: str | None = None  # the folder in use (folder mode)
    home: str | None = None
    flavor: object = os.path
    long_paths: bool | None = None
    environ: object = None
    # ComfyUI's folder_paths module (None: none; unset: imported).
    folder_paths: object = library_location._UNSET
    # The listed thumbnail roots (None: ``thumbnail_roots.roots()``).
    allowed_roots: tuple | None = None
    # The folder in use when it is not allowed (#685): compared by text
    # only, never resolved or looked at (``current_path`` is then None).
    rejected_path: str | None = None


def _timed(func, timeout):
    """``func()`` on a daemon thread; raises TimeoutError past *timeout*.
    A stuck call is left to finish on its own thread."""
    result = {}
    done = threading.Event()

    def run():
        try:
            result["value"] = func()
        except BaseException as error:  # _timed() re-raises it in the caller
            result["error"] = error
        finally:
            done.set()

    threading.Thread(target=run, name="pm-preview-stat", daemon=True).start()
    if not done.wait(timeout):
        raise TimeoutError("the folder did not answer in time")
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _inside(path, folders):
    return library_location._inside_any(path, folders)


def _same(first, second):
    return library_location.same_folder(first, second) or os.path.normcase(
        os.path.realpath(first)
    ) == os.path.normcase(os.path.realpath(second))


def _served(path, context):
    environ = os.environ if context.environ is None else context.environ
    return (
        library_location.data_dir_problem(
            path,
            folder_paths=context.folder_paths,
            environ=environ,
            gallery_roots=list(context.roots),
        )
        == "data-dir-served"
    )


def _probe_write(path):
    """Create and delete a probe file in *path*; False when refused (and
    for a folder that may not hold thumbnails)."""
    if usable_folder(path) is None:
        return False
    probe = os.path.join(path, f".pm-probe-{uuid.uuid4().hex}.tmp")
    try:
        with _exclusive(probe, "wb") as handle:
            handle.write(b"")
    except OSError:
        return False
    try:
        if is_link_like(probe):
            return False  # not the file just made: left alone
        os.unlink(probe)

    except OSError:
        return False
    return True


def location_problem(path, *, purpose, context, timeout=VALIDATION_TIMEOUT):
    """Why *path* cannot be the thumbnail folder, as a code, or None.

    *purpose*: ``move`` (every rule), ``startup`` (no ``same``, ``empty``,
    ``writable`` or parent rules: availability covers them) or ``recreate``
    (the folder is missing and is made again).
    """
    flavor = context.flavor
    code = form_problem(path, flavor=flavor)
    if code is not None:
        return code
    # A move only: at startup the folder in use is the one being checked.
    code = rejected_overlap(path, context.rejected_path) if purpose == "move" else None
    if code is not None:
        return code
    path = flavor.abspath(path)
    default = bool(context.default_path) and flavor.normcase(path) == flavor.normcase(
        flavor.abspath(context.default_path)
    )
    if is_too_broad(path, home=context.home, flavor=flavor):
        return "location-too-broad"
    try:
        return _timed(
            lambda: _checked_problem(path, purpose, context, default), timeout
        )
    except NotAllowed:
        return "location-not-allowed"  # a linked marker inside (#685)
    except (TimeoutError, OSError):
        return "location-unavailable"


def _checked_problem(path, purpose, context, default):
    if context.flavor is os.path:
        # Anything not allowed is refused first, with one code whatever is
        # there (#685); allowed_folder reads nothing for a path whose text
        # is not allowed.
        resolved = allowed_folder(
            path, roots=context.allowed_roots, default=context.default_path
        )
        # The kept folder in force passes for its own checks (startup,
        # recreate), never as a move's target (#685 round 7).
        if resolved is None and (purpose == "move" or kept_folder(path) is None):
            return "location-not-allowed"
    return _filesystem_problem(path, purpose, context, default)


def _text_inside(path, folder):
    """Whether *path* is *folder* or below it, by text alone."""
    try:
        base, target = _folded(folder), _folded(path)
        return os.path.commonpath([base, target]) == base
    except ValueError:  # another drive
        return False


def rejected_overlap(path, rejected):
    """A target that overlaps the folder in use when that folder is not
    allowed (*rejected*, #685): decided by text, never by looking at it."""
    if not rejected or not isinstance(rejected, str):

        return None
    if _folded(os.path.abspath(path)) == _folded(rejected):
        return "location-same"
    if _text_inside(os.path.abspath(path), rejected):
        return "location-inside-current"
    if _text_inside(rejected, os.path.abspath(path)):
        return "location-not-empty"
    return None


def _filesystem_problem(path, purpose, context, default):
    if _served(path, context):
        return "location-served"
    if context.node_folder and not default and _inside(path, [context.node_folder]):
        return "location-node-folder"
    inner = list(context.roots) + list(context.contained)
    if any(folder and _inside(folder, [path]) for folder in inner):
        if not default:
            return "location-contains-source"
    if (
        purpose == "move"
        and context.current_path
        and (
            os.path.normcase(path) == os.path.normcase(context.current_path)
            or (os.path.isdir(path) and _same(path, context.current_path))
        )
    ):
        return "location-same"
    if (
        purpose == "move"
        and context.current_path
        and _inside(path, [context.current_path])
    ):
        # The old key folders are removed after the move, and with them a
        # target nested inside one of them.
        return "location-inside-current"
    # Windows, or a test injecting its limit (``long_paths=False``).
    if os.name == "nt" or context.long_paths is False:
        if too_long_for_windows(path, context.long_paths):
            return "location-path-too-long"
    if purpose == "startup":
        return None
    if is_link_like(path):
        # Never through a link: the folder itself must be a real folder.
        return "location-not-empty"
    exists = os.path.isdir(path)
    if not exists:
        if os.path.lexists(path):
            return "location-not-empty"
        if not default and not os.path.isdir(os.path.dirname(path)):
            return "location-parent-missing"
        return None
    if read_marker(path) is None and not holds_only_metadata(path):
        return "location-not-empty"
    if not _probe_write(path):
        return "location-not-writable"
    return None
