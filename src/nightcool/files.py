"""Writing config.yaml and state.json without losing them, or access to them."""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def write_atomically(path: Path, text: str) -> None:
    """Write `text` to `path` via a temp file + rename, so a crash mid-write
    can't leave a half-written file behind.

    A new file is private to its owner: these files hold an address and may
    hold passwords. A file that exists keeps its permissions, except that a
    normal user's write closes it to everyone else.
    """
    path = Path(path)
    try:
        existing: os.stat_result | None = os.stat(path)
    except FileNotFoundError:
        existing = None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if existing is not None and os.name != "nt":
            mode = stat.S_IMODE(existing.st_mode)
            # As root, leave it exactly as it was: the service may be reading
            # it as somebody else.
            os.chmod(tmp, mode if _is_root() else mode & 0o770)
        hand_over(Path(tmp), like=existing)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def hand_over(path: Path, *, like: os.stat_result | None = None) -> None:
    """Give a file that root just made to whoever it should belong to: the
    owner in `like`, or else the owner of its folder.

    Otherwise one `sudo nightcool set-target 68` leaves the service with a
    file it can't read. Does nothing for a normal user.
    """
    if not _is_root():
        return
    owner = like if like is not None else os.stat(path.parent)
    os.chown(path, owner.st_uid, owner.st_gid)


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0
