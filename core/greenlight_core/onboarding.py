"""Carrying out a bootstrap plan, and undoing it (P4): the only module that writes inside a target repository.

A file is replaced by exchanging it, in one step, with a complete one written beside it. Whatever was there is
then in Greenlight's hands and is looked at *after* the exchange: if it is not what the plan expected, it goes
back. So a reader never sees half a file, and an edit made in the meantime is found instead of lost.

Every step is recorded in the Registry database before it is taken (`intent`, `staged`) and after (`done`). What
to do after an interruption follows from that record and from the digests of what is on the disk, never from
the record alone. A file in a state that Greenlight did not leave is not touched.
"""
from __future__ import annotations

import contextlib
import ctypes
import functools
import os
import sqlite3
import stat
import sys
import typing

from . import bootstrap, policy, registry

ARTIFACTS = ("AGENTS.md", "CLAUDE.md")
_MAC = sys.platform == "darwin"
_SWAP, _NEW_NAME = (2, 4) if _MAC else (2, 1)  # RENAME_SWAP, RENAME_EXCL; RENAME_EXCHANGE, RENAME_NOREPLACE
_ACL_AND_XATTR = 1 | 4  # COPYFILE_ACL | COPYFILE_XATTR
_DELETE_OK = 1 << 12  # access(2) on macOS: also asks the ACLs whether the file may be renamed or removed


class Interrupted(RuntimeError):
    """The disk or the database failed half way (exit code 2). The operation stays open, to finish or undo."""


class Step(typing.NamedTuple):
    """One file, from the content with digest `old` to the one with digest `new` (None: no file)."""
    path: str
    old: str | None
    new: str | None
    make: typing.Callable[[bytes | None], bytes | None]


# ------------------------------------------------------------------------------------------ system calls
def _libc(name, *args):
    call = getattr(ctypes.CDLL(None, use_errno=True), name)
    if call(*args):
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def _rename(fd, a, b, flag):
    """Exchange two names, or give `a` a name that must be free. Never replaces anything."""
    _libc("renameatx_np" if _MAC else "renameat2", fd, os.fsencode(a), fd, os.fsencode(b), ctypes.c_uint(flag))


def _copy_metadata(src, to):
    """Permissions, group, ACL and extended attributes: all that a new file does not get from its content."""
    st = os.fstat(src)
    if st.st_gid != os.fstat(to).st_gid:
        os.fchown(to, -1, st.st_gid)
    os.fchmod(to, stat.S_IMODE(st.st_mode))
    if _MAC:
        _libc("fcopyfile", src, to, None, ctypes.c_uint(_ACL_AND_XATTR))
    else:  # a POSIX ACL is one of the attributes
        for a in os.listxattr(src):
            os.setxattr(to, a, os.getxattr(src, a))


# ------------------------------------------------------------------------------------------ one file
def _sha256(data) -> str | None:
    return None if data is None else bootstrap.sha256(data)


def _digest(fd, name) -> str | None:
    """None when there is no such file. What is not a plain file has a reason instead, equal to no digest."""
    try:
        return _sha256(bootstrap._read(fd, name))
    except bootstrap._Unusable as e:
        return str(e)


def _refusal(fd, step) -> str | None:
    """Why the file of a step that is still to be taken could not be replaced with everything it has."""
    try:
        st = os.stat(step.path, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if st.st_uid != os.geteuid():
        return "belongs to another user"
    if getattr(st, "st_flags", 0) & (stat.UF_NODUMP | stat.UF_IMMUTABLE | stat.UF_APPEND | stat.UF_OPAQUE | stat.UF_HIDDEN
                                     | stat.SF_IMMUTABLE | stat.SF_APPEND):
        return "has file flags, which would be lost"
    if _MAC and not os.access(step.path, _DELETE_OK, dir_fd=fd):
        return "may not be replaced (its permissions or ACL)"
    return None


def _settle(fd, step, tmp, status):
    """Decide about the file beside the artifact, if there is one: remove what is Greenlight's, put back what is not."""
    there = _digest(fd, tmp)
    if there is None:
        return
    now = _digest(fd, step.path)
    if status != "staged" or there == step.new or there == step.old and (now is not None or step.new is None):
        pass  # not finished and never in place; or in place no more; or what was replaced, as expected
    elif now is None:
        _rename(fd, tmp, step.path, _NEW_NAME)
        return
    elif now == step.new:  # something else was replaced: an edit made in the meantime
        _rename(fd, tmp, step.path, _SWAP)
        there = _digest(fd, tmp)
        if there != step.new:
            raise bootstrap.BootstrapError(f"{step.path} is being edited; an edit of it is in {tmp}, to be compared by hand")
    else:
        raise bootstrap.BootstrapError(f"{step.path} changed twice; an earlier edit of it is in {tmp}, to be compared by hand")
    os.unlink(tmp, dir_fd=fd)
    os.fsync(fd)


def _write(fd, step, tmp, data, umask):
    """The complete new file, beside the artifact and with the metadata of the one it will replace."""
    with contextlib.ExitStack() as fds:
        src = None if step.old is None else os.open(step.path, bootstrap._FILE, dir_fd=fd)
        if src is not None:
            fds.callback(os.close, src)
        f = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        fds.callback(os.close, f)
        if src is None:
            os.fchmod(f, 0o666 & ~umask)
        else:
            _copy_metadata(src, f)
        while data:
            data = data[os.write(f, data):]
        os.fsync(f)


def _take(fd, step, tmp, data, umask, log):
    """One step. It may find that someone else was faster: the caller looks at the result."""
    log("intent")
    if data is None:
        source, target, flag = step.path, tmp, _NEW_NAME
    else:
        try:
            _write(fd, step, tmp, data, umask)
        except FileNotFoundError:  # the artifact was removed in the meantime, and nothing was created yet
            return
        source, target, flag = tmp, step.path, _NEW_NAME if step.old is None else _SWAP
    log("staged")
    with contextlib.suppress(FileExistsError, FileNotFoundError):  # created or removed in the meantime: seen below
        _rename(fd, source, target, flag)
    os.fsync(fd)
    _settle(fd, step, tmp, "staged")


# ------------------------------------------------------------------------------------------ one operation
def steps(manifest, undo=False) -> list[Step]:
    files = [f for f in manifest["plan"]["files"] if f["action"] in ("create", "modify")]
    if not {f["path"] for f in files} <= set(ARTIFACTS):
        raise registry.InconsistentRecord("a stored plan names a file that Greenlight does not write")
    if undo:
        return [Step(f["path"], f["after_sha256"], f["before_sha256"], functools.partial(bootstrap.undone, f, manifest["replaced"].get(f["path"])))
                for f in reversed(files)]
    return [Step(f["path"], f["before_sha256"], f["after_sha256"], functools.partial(bootstrap.carried_out, f)) for f in files]


def manifest(fd, plan) -> dict:
    """What has to be known to undo the plan: besides the plan, only the older Greenlight blocks it replaces."""
    replaced = {}
    for f in plan["files"]:
        if f["change"] == "replace-block":
            data = bootstrap._read(fd, f["path"]) or b""
            if bootstrap.sha256(data) != f["before_sha256"]:
                raise bootstrap.BootstrapError(f"{f['path']} changed; nothing was written")
            replaced[f["path"]] = bootstrap.block_of(data)
    return {"kind": "bootstrap-manifest", "schema_version": 1, "plan": plan, "replaced": replaced}


def check(fd, todo, keep=False):
    """Refuse, before anything is written, what would stop half way."""
    wrong = []
    for s in todo:
        now = _digest(fd, s.path)
        if now == s.old:
            why = _refusal(fd, s)
        else:
            why = None if now == s.new or keep else "is not as Greenlight left it"
        if why:
            wrong.append(f"{s.path} {why}")
    if wrong:
        raise bootstrap.BootstrapError("; ".join(wrong))


def settle(fd, op, todo):
    """Clear what an interrupted operation left beside the artifacts."""
    for s in todo:
        _settle(fd, s, _beside(op, s), op["last"].get(s.path))


def _beside(op, step):
    return f".greenlight-{op['operation_id']}-{step.path}"


def perform(store, op, fd, todo, umask, keep=False) -> dict:
    """Take every step that is not taken yet; {path: done or kept}."""
    out = {}
    settle(fd, op, todo)
    for s in todo:
        def log(status, path=s.path):
            store.bootstrap_event(op["operation_id"], path, status)

        with contextlib.suppress(bootstrap._Unusable):  # not a plain file any more: seen below
            old = bootstrap._read(fd, s.path)
            if _sha256(old) == s.old:
                data = s.make(old)
                if _sha256(data) != s.new:
                    raise registry.InconsistentRecord(f"the stored plan does not give the {s.path} it promises")
                _take(fd, s, _beside(op, s), data, umask, log)
        if _digest(fd, s.path) == s.new:
            out[s.path] = "done"
        elif keep:
            out[s.path] = "kept"
        else:
            raise bootstrap.BootstrapError(f"{s.path} was changed by someone else in the meantime and was not overwritten")
        if op["last"].get(s.path) != out[s.path]:
            log(out[s.path])
    return out


@contextlib.contextmanager
def open_operation(plan_hash, kind):
    """Whatever stops an operation that has started says how to get out of it."""
    undo = f"init --rollback --plan-hash {plan_hash}"
    way_out = (f"The operation is unfinished: repeat the command to finish it, or undo it with {undo}" if kind == "apply" else
               f"The rollback is unfinished: repeat {undo}") + " (--keep-changed leaves files edited since as they are)"
    try:
        yield
    except registry.InconsistentRecord:
        raise
    except (bootstrap.BootstrapError, registry.RegistryError, policy.PolicyError) as e:
        raise bootstrap.BootstrapError(f"{e}. {way_out}") from None
    except (OSError, sqlite3.Error) as e:
        raise Interrupted(f"writing failed ({getattr(e, 'strerror', None) or e}). {way_out}") from None


def as_planned(plan, applied) -> dict:
    """`plan`, computed now, with each part that is exactly the result of `applied` shown as it was in `applied`.

    So the plan an operation carried out, wholly or in part, is recognized by its hash, and only that one.
    """
    before = {f["path"]: f for f in applied["files"]}

    def file(f):
        b = before.get(f["path"], f)
        return b if f["action"] == "unchanged" and b["action"] in ("create", "modify") and f["before_sha256"] == b["after_sha256"] else f

    config, was = plan["config"], applied["config"]
    same = config["proposed"] == was["proposed"] == config["current"]
    return {**plan, "files": [file(f) for f in plan["files"]], "config": was if same else config}
