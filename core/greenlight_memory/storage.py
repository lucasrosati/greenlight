"""Private Checkpoint Storage compatibility. Session notes only, with no mutable cursor."""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from greenlight_core import strictjson


class Refused(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _binding(checkout, project):
    # Same key as checkpoint where. The registered checkout is the main worktree,
    # so its own .git is the common directory even for work done in a linked tree.
    common = checkout / ".git"
    mount = next(p for p in (common, *common.parents) if os.path.ismount(p))
    key = hashlib.sha256(f"{mount}\0{common.stat().st_ino}".encode()).hexdigest()[:12]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,59}-" + key, project):
        raise Refused("identity")


def _private(st, links=1):
    if st.st_uid != os.geteuid() or st.st_mode & 0o077 or not stat.S_ISREG(st.st_mode) or st.st_nlink != links:
        raise Refused("unsafe_file")


def _file(directory, name, maximum, links=1):
    st = os.stat(name, dir_fd=directory, follow_symlinks=False)
    _private(st, links)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        opened = os.fstat(fd)
        # A concurrent personal save can atomically replace project.json.
        if name == "project.json" and (not opened.st_nlink or not os.path.samestat(st, opened)):
            raise Refused("busy")
        _private(opened, links)
        if not os.path.samestat(st, opened) or opened.st_size > maximum:
            raise Refused("conflict")
        return os.read(fd, maximum + 1)
    finally:
        os.close(fd)


_MARKERS = (".git", ".stfolder", ".obsidian")


def _check_directory(fd, private):
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or st.st_mode & (0o077 if private else 0o022):
        raise Refused("unsafe_directory")
    for marker in _MARKERS:
        try:
            os.stat(marker, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise Refused("not_private")


@contextlib.contextmanager
def _directory(parent, name, private=True):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _check_directory(fd, private)
        yield fd
    finally:
        os.close(fd)


def _lock(directory, saving):
    deadline = time.monotonic() + 5
    while True:
        try:
            fcntl.flock(directory, (fcntl.LOCK_EX if saving else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise Refused("busy") from None
            time.sleep(0.025)


def _outside_sync(path):
    if any(p in ("Mobile Documents", "CloudStorage", "iCloud Drive") for p in path.parts):
        raise Refused("not_private")
    for parent in (path, *path.parents):
        for marker in _MARKERS:
            try:
                (parent / marker).lstat()
            except FileNotFoundError:
                continue
            raise Refused("not_private")


def location(env, roots, home, temporary):
    """Check the destination AND the scratch space before copying a registry."""
    user = Path(env["HOME"])
    store = user / ".local/share/session-checkpoints"
    if not user.is_absolute() or user.resolve() != user or env.get("CHECKPOINT_HOME", str(store)) != str(store):
        raise Refused("not_private")
    vault = Path(env.get("VAULT_DIR") or user / "ObsidianVault").resolve()
    separated = [home, *roots, vault, user / "ObsidianVault", user / "Desktop", user / "Documents"]
    if any(store.is_relative_to(p) or p.is_relative_to(store) for p in separated):
        raise Refused("not_private")
    if any(temporary.is_relative_to(p) for p in [*separated, store]):
        raise Refused("not_private")
    _outside_sync(temporary)
    _outside_sync(user)
    return user


@contextlib.contextmanager
def session(user, checkout, project, journal_id, saving):
    _binding(checkout, project)
    store = user / ".local/share/session-checkpoints"
    with contextlib.ExitStack() as stack:
        base = stack.enter_context(_directory(None, user, False))
        local = stack.enter_context(_directory(base, ".local", False))
        share = stack.enter_context(_directory(local, "share", False))
        private = stack.enter_context(_directory(share, "session-checkpoints"))
        projects = stack.enter_context(_directory(private, "projects"))

        # The private tool keeps the prefix across renames. A second directory
        # with this key would make delivery depend on directory enumeration.
        def unique():
            if [n for n in os.listdir(projects) if n.endswith(project[-13:])] != [project]:
                raise Refused("identity")

        unique()
        owner = stack.enter_context(_directory(projects, project))

        def bound():
            info = strictjson.loads(_file(owner, "project.json", 65536).decode("utf-8"))
            if info["project_id"] != project or info["root"] != str(checkout):
                raise Refused("identity")

        bound()
        sessions = stack.enter_context(_directory(owner, "sessions"))
        name = "greenlight-" + journal_id
        if saving:
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=sessions)
            os.fsync(sessions)
        target = stack.enter_context(_directory(sessions, name))
        _lock(target, saving)

        def current():
            _outside_sync(user)
            for fd in (base, local, share, private, projects, owner, sessions, target):
                _check_directory(fd, fd not in (base, local, share))
            path = store / "projects" / project / "sessions" / name
            if path.resolve(strict=True) != path or not os.path.samestat(path.stat(), os.fstat(target)):
                raise Refused("moved")
            _binding(checkout, project)
            unique()
            bound()

        current()
        yield lambda record: _confirm(target, project, record, saving, current)


def _render(project, record):
    day = record["recorded_at"][:10]
    session_id = "greenlight-" + record["journal_id"]
    return (f'---\ntitle: "Greenlight checkpoint"\ntags: [greenlight, auto-log]\ncreated: {day}\nupdated: {day}\n'
            f'type: log\nproject_id: {project}\nsession_id: {session_id}\n---\n\n'
            'Historical context only. Reconcile in Greenlight before any action.\n\n'
            '```json\n' + strictjson.dumps(record) + '\n```\n').encode("utf-8")


def _recover(directory, name, pending, expected):
    """Under the exclusive session lock, a dead writer may have left either
    a private prefix or two names of the same, completely written file.
    No final name is ever removed or overwritten.
    """
    try:
        temporary = os.stat(pending, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    if temporary.st_nlink == 2:
        final = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not os.path.samestat(final, temporary) or _file(directory, pending, len(expected), 2) != expected:
            raise Refused("conflict")
    elif not expected.startswith(_file(directory, pending, len(expected))):
        raise Refused("conflict")
    os.unlink(pending, dir_fd=directory)
    os.fsync(directory)


def _write(directory, name, pending, expected, current, at):
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(expected)
            f.flush()
            # The private listing dates undated names by mtime. Keep late
            # exports in historical order there. Only the event ID orders replay.
            stamp = datetime.datetime.fromisoformat(at).timestamp()
            os.utime(f.fileno(), (stamp, stamp))
            os.fsync(f.fileno())
        current()
        os.link(pending, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(pending, dir_fd=directory)


def _confirm(directory, project, record, saving, current):
    """Compare with bytes generated from the validated chain. Never interpret a note."""
    name = f"event-{record['event_id']}.md"
    expected = _render(project, record)
    # Reserve the same temporary suffix excluded by the private tool.
    pending = f".syncthing.greenlight-{name}.tmp"
    if saving:
        _recover(directory, name, pending, expected)
    created = False
    try:
        found = _file(directory, name, len(expected))
    except FileNotFoundError:
        if not saving:
            raise Refused("missing") from None
        _write(directory, name, pending, expected, current, record["recorded_at"])
        created = True
    else:
        if found != expected:
            raise Refused("conflict")
    if saving:
        os.fsync(directory)
    current()
    if _file(directory, name, len(expected)) != expected:
        raise Refused("conflict")
    return created
