"""Allow test folders to hold the thumbnail folder (#685).

The thumbnail folder must be the default folder or a folder directly inside
a root listed in ``PROMPT_MANAGER_THUMBNAIL_ROOTS``. Tests list their own
temp folders as roots with :func:`allow_thumbnail_parents`; the roots in
force before are restored when the test ends.
"""

import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from py.api import thumbnail_roots  # noqa: E402


def roots_for(*parents):
    """The roots that list *parents* (each must exist)."""
    return thumbnail_roots.load_roots(
        {thumbnail_roots.ROOTS_ENV: os.pathsep.join(str(p) for p in parents)}
    )


def allow_thumbnail_parents(case, *parents):
    """List *parents* as thumbnail roots until *case* ends; returns them."""
    previous = thumbnail_roots._roots
    case.addCleanup(setattr, thumbnail_roots, "_roots", previous)
    return thumbnail_roots.set_roots(roots_for(*parents))


def same_origin(client):
    """The headers of a request from the server's own page (#685)."""
    return {"Origin": str(client.make_url("/")).rstrip("/")}


def on_mapped_drive(case, folder):
    """Report *folder* (that folder exactly) as on a mapped network drive
    until *case* ends: refused from its drive type, never looked at."""
    folded = os.path.normcase(os.path.abspath(folder))
    real = thumbnail_roots.is_remote_drive

    def remote(path):
        if os.path.normcase(os.path.abspath(path)) == folded:
            return True
        return real(path)

    patcher = patch.object(thumbnail_roots, "is_remote_drive", remote)
    patcher.start()
    case.addCleanup(patcher.stop)
