"""Greenlight's own state files: regular files of GREENLIGHT_HOME, nothing else (ADR-0003).

SQLite, chmod and open() follow symlinks, so a link named greenlight.db could make Greenlight write to
(or change the mode of) a file inside a repository. Every state file is therefore checked with lstat
before anything opens it: a symlink (dangling or not), a non-regular file, or a file with another hard
link is refused. GREENLIGHT_HOME itself is already a realpath and private (0700); a same-user swap
between this check and SQLite's own open() is outside what P1 can detect.
"""
from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import stat

DB_SUFFIXES = ("", "-wal", "-shm", "-journal", ".init.lock")
SPARE = 10 << 30  # bytes that Greenlight always leaves free on a disk


class StateError(RuntimeError):
    """The state directory is not safe to use (exit code 2)."""


def of_the_computer(e) -> bool:
    """Whether an error, or the one that it was made of, is about a disk or a limit of this computer, and not about what is there. Then nothing is known, and it can be asked again."""
    while e is not None:
        if isinstance(e, OSError) and e.errno in (errno.EIO, errno.ENOSPC, errno.EDQUOT, errno.ENFILE, errno.EMFILE, errno.ENOMEM):
            return True
        e = e.__cause__ or e.__context__
    return False


def _refuse(path, st):
    if stat.S_ISLNK(st.st_mode):
        why = "is a symlink"
    elif not stat.S_ISREG(st.st_mode):
        why = "is not a regular file"
    elif st.st_nlink > 1:  # 0 is a -wal/-shm being deleted by its last user, not a link
        why = "has another hard link"
    else:
        return
    raise StateError(f"state file {path} {why}; Greenlight only uses regular files of its own directory")


def check(path) -> os.stat_result | None:
    """lstat of a safe state file, or None when nothing (not even a dangling link) has that name."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise StateError(f"state file {path} could not be inspected ({e.strerror})") from None
    _refuse(path, st)
    return st


def check_database(db) -> os.stat_result | None:
    """Check the database and all its companions; the database's own lstat, or None if it does not exist."""
    db = pathlib.Path(db)
    return [check(db.with_name(db.name + s)) for s in DB_SUFFIXES][0]


def open_checked(path, flags) -> int:
    """os.open that never follows a symlink, never blocks on a FIFO, and checks what it opened."""
    check(path)
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise StateError(f"state file {path} could not be opened ({e.strerror})") from None
    try:
        _refuse(path, os.fstat(fd))
    except StateError:
        os.close(fd)
        raise
    return fd


def free(place) -> int:
    """How many bytes this user can still write on the disk of a path or a descriptor."""
    st = os.statvfs(place)
    return st.f_bavail * st.f_frsize


def places(env) -> list[str]:
    """Where a program with this environment is expected to write, besides where it is started: its home, and what is said for temporary files, or /tmp if that cannot be used."""
    home, tmp = (p if p.startswith("/") and os.path.isdir(p) else None for p in (env.get(k, "") for k in ("HOME", "TMPDIR")))
    return [p for p in (home, tmp if tmp and os.access(tmp, os.W_OK | os.X_OK) else "/tmp") if p]


def directory(path):
    """Make a private directory of Greenlight's own, or accept the one that is there: never a link, nor of another user."""
    try:
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, 0o700)
        st = os.lstat(path)
    except OSError as e:
        raise StateError(f"state directory {path} could not be made ({e.strerror})") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise StateError(f"state directory {path} is not a directory of this user; Greenlight only uses its own")


def read(path) -> bytes:
    """The content of a state file (FileNotFoundError when it does not exist)."""
    with os.fdopen(open_checked(path, os.O_RDONLY), "rb") as f:
        try:
            return f.read()
        except OSError as e:  # also "no such file": it was there
            raise StateError(f"state file {path} could not be read ({e.strerror})") from None
