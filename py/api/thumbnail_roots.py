"""The folders the operator allows to hold the thumbnail folder (#685).

``PROMPT_MANAGER_THUMBNAIL_ROOTS`` lists parent folders, ``os.pathsep``
separated like ``PROMPT_MANAGER_EXTRA_GALLERY_ROOTS``. The thumbnail folder
is the default folder or one folder directly inside a listed root; a request
names a root by its id and a folder name, never a path
(``preview_location.allowed_folder`` decides).

A listed root is usable when it is spelled as an absolute local or mapped
drive path (no network or device form), exists as a real folder (not a
link) and resolves with ``os.path.realpath``. The list is read once, on
first use; an unusable entry is logged then and ignored.

This module imports nothing of the package, so the rules in
``preview_location`` can use it.
"""

import hashlib
import logging
import ntpath
import os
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

RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.IGNORECASE)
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
    if RESERVED.match(name) or name.endswith((".", " ")) or BAD_CHARS.search(name):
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


def _root_problem(entry):
    """Why a listed entry is not a usable root (a log reason), or None."""
    if is_network_path(entry) or is_device_path(entry):
        return "a network or device path"
    if not os.path.isabs(entry):
        return "not an absolute path"
    try:
        if _is_link_like(entry):
            return "a link"
        if not stat_module.S_ISDIR(os.lstat(entry).st_mode):
            return "not a folder"
    except (OSError, ValueError):
        return "not an existing folder"
    # A mapped drive resolves to its share on Windows: that is the operator's
    # choice, so the resolved form is not checked here. A thumbnail folder
    # must then resolve inside it (preview_location.allowed_folder).
    return None


def load_roots(environ=None):
    """The usable roots listed in *environ* (``os.environ`` by default), in
    listed order without repeats; each unusable entry is logged once."""
    environ = os.environ if environ is None else environ
    raw = environ.get(ROOTS_ENV, "") or ""
    found = {}
    for entry in raw.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        problem = _root_problem(entry)
        if problem is not None:
            logger.warning(f"Ignoring {ROOTS_ENV} entry {entry!r}: {problem}")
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
