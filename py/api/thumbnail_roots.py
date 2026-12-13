"""The folders the operator allows to hold the thumbnail folder (#685).

``PROMPT_MANAGER_THUMBNAIL_ROOTS`` lists parent folders, ``os.pathsep``
separated like ``PROMPT_MANAGER_EXTRA_GALLERY_ROOTS``. The thumbnail folder
is the default folder or one folder directly inside a listed root; a request
names a root by its id and a folder name, never a path
(``preview_location.allowed_folder`` decides).

A listed root is usable when it is an absolute local path, exists as a real
folder (not a link) and resolves with ``os.path.realpath``. Thumbnails never
live on a network share, mapped drives included (``on_network_share``, the
one decision point). The list is read once, on
first use; an unusable entry is logged then and ignored.

This module imports nothing of the package, so the rules in
``preview_location`` can use it.
"""

import hashlib
import logging
import ntpath
import os
import posixpath
import re
import stat as stat_module
from dataclasses import dataclass

logger = logging.getLogger("prompt_manager.thumbnails")

ROOTS_ENV = "PROMPT_MANAGER_THUMBNAIL_ROOTS"
DEFAULT_ROOT = "default"
ROOT_ID_LENGTH = 12
# One folder name; long enough for any sensible name, short for Windows.
NAME_LIMIT = 64
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
DRIVE_REMOTE = 4  # GetDriveTypeW: a mapped network drive


# Windows device names, with the superscript digits and the console names
# it also reserves; spaces before the first extension still name the device
# (``NUL .txt``).
RESERVED = re.compile(
    r"^(con|prn|aux|nul|conin\$|conout\$|com[1-9\u00b9\u00b2\u00b3]"
    r"|lpt[1-9\u00b9\u00b2\u00b3]) *(\..*)?$",
    re.IGNORECASE,
)
# Python 3.13+: Windows' own rule, used beside ours (3.12 has none).
_isreserved = getattr(ntpath, "isreserved", None)


def is_device_name(name):
    """Whether the one path component *name* names a Windows device (on
    every OS): the name and the config checks share it."""
    if RESERVED.match(name):
        return True
    if _isreserved is not None and name not in (".", ".."):
        try:
            return bool(_isreserved(name))
        except (TypeError, ValueError):
            return False
    return False


BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_SEPARATORS = ("\\", "/")


@dataclass(frozen=True)
class Root:
    """A usable listed root: its id, its resolved path and the spelling the
    operator listed (absolute)."""

    id: str
    path: str
    spelling: str


def is_network_path(path):
    """A network (UNC) spelling, from the text alone on every OS: a drive
    part that starts with two separators in either direction, or the
    ``\\\\?\\UNC\\`` form."""
    if not isinstance(path, str):
        return False
    folded = path.replace("/", "\\").upper()
    if folded.startswith("\\\\?\\UNC\\") or folded.startswith("\\\\.\\UNC\\"):
        return True
    if folded.startswith(("\\\\?\\", "\\\\.\\")):
        return False  # a device path, refused as one
    drive = ntpath.splitdrive(path)[0]
    return len(drive) >= 2 and drive[0] in _SEPARATORS and drive[1] in _SEPARATORS


def is_device_path(path):
    """The ``\\\\?\\`` and ``\\\\.\\`` prefixes, in either slash direction."""
    return isinstance(path, str) and path.replace("/", "\\").startswith(
        ("\\\\?\\", "\\\\.\\")
    )


def name_problem(name):
    """Why *name* cannot be the thumbnail folder's name inside a root, or
    None: one folder name, no separator, not ``.`` or ``..``, a name Windows
    can hold (checked on every OS), at most NAME_LIMIT characters."""
    if not isinstance(name, str) or not name or len(name) > NAME_LIMIT:
        return "location-invalid-name"
    if name != name.lstrip() or name in (".", ".."):
        return "location-invalid-name"
    if any(separator in name for separator in _SEPARATORS):
        return "location-invalid-name"
    if is_device_name(name) or name.endswith((".", " ")) or BAD_CHARS.search(name):
        return "location-invalid-name"
    return None


def root_id(resolved):
    """The opaque id of a root: a short hash of its resolved path."""
    text = os.path.normcase(resolved)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:ROOT_ID_LENGTH]


def _is_link_like(path):
    info = os.lstat(path)
    if stat_module.S_ISLNK(info.st_mode):
        return True
    if getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    return bool(is_junction and is_junction(path))


def _root_problem(entry, *, windows=None):
    """Why a listed entry is not a usable root (a log reason), or None. The
    text and the drive type are checked before the folder is looked at."""
    if is_network_path(entry) or is_device_path(entry):
        return "a network or device path"
    if not is_absolute(entry, windows=windows):
        return "not an absolute path"
    if is_remote_drive(entry):
        return "on a network share (thumbnails cannot live on a network share)"
    try:
        if _is_link_like(entry):
            return "a link"
        if not stat_module.S_ISDIR(os.lstat(entry).st_mode):
            return "not a folder"
    except (OSError, ValueError):
        return "not an existing folder"
    resolved = os.path.realpath(entry)
    if on_network_share(entry, resolved):
        return "on a network share (thumbnails cannot live on a network share)"
    return None


def is_absolute(entry, *, windows=None):
    """Absolute with a drive on Windows: a root-relative ``\\x`` or ``/x``
    (relative to the current drive) is refused on every Python version."""
    windows = os.name == "nt" if windows is None else windows
    if windows:
        drive, rest = ntpath.splitdrive(entry)
        return bool(drive) and rest.startswith(_SEPARATORS)
    return os.path.isabs(entry)


def is_remote_drive(path):
    """Windows: whether *path* is on a mapped network drive (its drive type
    is remote). False elsewhere and when it cannot be told."""
    if os.name != "nt":
        return False
    drive = ntpath.splitdrive(os.path.abspath(path))[0]
    if len(drive) != 2 or drive[1] != ":":
        return False
    try:
        import ctypes

        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == DRIVE_REMOTE
    except (AttributeError, OSError):
        return False


def on_network_share(spelled, resolved):
    """THE decision point for network shares (maintainer ruling 2026-12-12,
    #685): thumbnails never live on one, mapped drives included. True when
    the spelling or its resolved form is a network or device path, or the
    spelling is on a remote (mapped) drive. Used for listed roots and for
    every thumbnail folder, the one in config.json included."""
    return (
        is_network_path(spelled)
        or is_network_path(resolved)
        or is_device_path(resolved)
        or is_remote_drive(spelled)
        or is_remote_drive(resolved)
    )


USABLE, OUTAGE, REFUSED = "usable", "outage", "refused"


def root_state(root):
    """``USABLE`` when a root is still the real folder it was at startup
    (its spelling is not a link and resolves to the same path), ``OUTAGE``
    when it cannot be looked at now (an unplugged drive: retried, #685
    review 4), else ``REFUSED``. A network drive is refused before the
    folder is looked at. Checked at each use."""
    if is_remote_drive(root.spelling):
        return REFUSED  # before the folder is looked at
    try:
        if _is_link_like(root.spelling):
            return REFUSED
        if not stat_module.S_ISDIR(os.lstat(root.spelling).st_mode):
            return REFUSED
        resolved = os.path.realpath(root.spelling)
    except ValueError:
        return REFUSED
    except OSError:
        return OUTAGE
    if on_network_share(root.spelling, resolved):
        return REFUSED
    if os.path.normcase(resolved) != os.path.normcase(root.path):
        return REFUSED
    return USABLE


def root_still_usable(root):
    """Whether a root is still usable now (``root_state``)."""
    return root_state(root) == USABLE


def _trimmed(entry, *, windows=None):
    """*entry* without trailing separators (#685 round 4: ``link/`` would
    be looked at through the link), a filesystem root (``/``, ``C:\\``)
    kept as it is."""
    windows = os.name == "nt" if windows is None else windows
    separators = _SEPARATORS if windows else ("/",)
    drive, rest = (ntpath if windows else posixpath).splitdrive(entry)
    while len(rest) > 1 and rest.endswith(separators):
        rest = rest[:-1]
    return drive + rest


def load_roots(environ=None):
    """The usable roots listed in *environ* (``os.environ`` by default), in
    listed order without repeats; each unusable entry is logged once."""
    environ = os.environ if environ is None else environ
    raw = environ.get(ROOTS_ENV, "") or ""
    found = {}
    for entry in raw.split(os.pathsep):
        entry = _trimmed(entry.strip())
        if not entry:
            continue
        problem = _root_problem(entry)
        if problem is not None:
            logger.warning(f'Ignoring {ROOTS_ENV} entry "{entry}": {problem}')
            continue
        resolved = os.path.realpath(entry)
        root = Root(root_id(resolved), resolved, os.path.abspath(entry))
        found.setdefault(root.id, root)
    return tuple(found.values())


_roots = None


def roots():
    """The usable roots, read from the environment once."""
    global _roots
    if _roots is None:
        _roots = load_roots()
    return _roots


def loaded_roots():
    """The roots if they were read already, else none (never reads)."""
    return _roots or ()


def reset_roots(environ=None):
    """Read the roots again from *environ* (startup and tests)."""
    global _roots
    _roots = load_roots(environ)
    return _roots


def set_roots(value):
    """Use *value* (a tuple of Root) as the roots (tests and the disposable
    page-test server)."""
    global _roots
    _roots = tuple(value)
    return _roots


def find_root(identifier, listed=None):
    """The root with id *identifier*, or None."""
    if not isinstance(identifier, str):
        return None
    for root in roots() if listed is None else listed:
        if root.id == identifier:
            return root
    return None
