"""Write files the agent edits without breaking them or their permissions."""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
from pathlib import Path


def read_text(path: Path) -> str:
    # newline="" keeps CRLF line endings exactly as they are
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def write_text_preserving(path: Path, text: str, *, new_mode: int = 0o644) -> None:
    """Replace a file's content atomically, keeping its owner and mode.

    Writes a temporary file next to it, copies the mode and owner, then
    renames it over the original, so a crash never leaves a half-written
    compose or env file. If the owner can't be copied (the agent is not root
    and the file belongs to someone else), it rewrites the file in place
    instead, which keeps the owner.
    """
    path = Path(path).resolve()
    try:
        st = path.stat()
    except FileNotFoundError:
        st = None

    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if st is None:
            os.chmod(tmp, new_mode)
        else:
            os.chmod(tmp, stat.S_IMODE(st.st_mode))
            if (st.st_uid, st.st_gid) != (os.geteuid(), os.getegid()):
                try:
                    os.chown(tmp, st.st_uid, st.st_gid)
                except PermissionError:
                    os.unlink(tmp)
                    _write_in_place(path, text)
                    return
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _write_in_place(path: Path, text: str) -> None:
    with open(path, "r+", encoding="utf-8", newline="") as f:
        f.write(text)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read (0600), for backups of env files."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.chmod(path, 0o600)
