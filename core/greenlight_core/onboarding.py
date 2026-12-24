"""Carrying out a bootstrap plan, and undoing it (P4): the only module that writes inside a target repository.

A file is replaced by exchanging it, in one step, with a complete one written beside it. Whatever was there is
then in Greenlight's hands and is looked at *after* the exchange: if it is not what the plan expected, it goes
back. So a reader never sees half a file, and an edit made in the meantime is found instead of lost.

Every step is recorded in the Registry database before it is taken (`intent`; `staged`, the new file is complete) and
after (`done`; `kept`, the file is someone else's; `displaced`, an edit was replaced and has to go back). What
to do after an interruption follows from that record and from the digests of what is on the disk, never from
the record alone. A file in a state that Greenlight did not leave is not touched.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import functools
import os
import sqlite3
import stat
import struct
import sys
import typing

from . import bootstrap, policy, registry

ARTIFACTS = ("AGENTS.md", "CLAUDE.md")
_MAC = sys.platform == "darwin"
_SWAP, _NEW_NAME = (2, 4) if _MAC else (2, 1)  # RENAME_SWAP, RENAME_EXCL; RENAME_EXCHANGE, RENAME_NOREPLACE
_XATTR, _EXTENDED = 4, 0x100  # COPYFILE_XATTR, ACL_TYPE_EXTENDED
_POSIX_ACL = "system.posix_acl_access"
_GETFLAGS = 0x80000000 | struct.calcsize("l") << 16 | ord("f") << 8 | 1  # FS_IOC_GETFLAGS, on the usual architectures
_DELETE_OK = 1 << 12  # access(2) on macOS: also asks the ACLs whether the file may be renamed or removed


class Interrupted(RuntimeError):
    """The disk or the database failed half way (exit code 2). The operation stays open, to finish or undo."""


class Step(typing.NamedTuple):
    """One file, from the content with digest `old` to the one with digest `new` (None: no file).

    `access` is what a file that is to be removed must still have: the _access() Greenlight gave it.
    """
    path: str
    old: str | None
    new: str | None
    make: typing.Callable[[bytes | None], bytes | None]
    access: str | None = None


# ------------------------------------------------------------------------------------------ system calls
def _libc(name, *args):
    call = getattr(ctypes.CDLL(None, use_errno=True), name)
    if call(*args):
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def _rename(fd, a, b, flag):
    """Exchange two names, or give `a` a name that must be free. Never replaces anything."""
    _libc("renameatx_np" if _MAC else "renameat2", fd, os.fsencode(a), fd, os.fsencode(b), ctypes.c_uint(flag))


@contextlib.contextmanager
def _mac_acl(f):
    """(libc, the ACL of an open file), an empty one when it has none."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.restype = libc.acl_init.restype = libc.acl_to_text.restype = ctypes.c_void_p
    acl = libc.acl_get_fd_np(f, _EXTENDED)
    if not acl and ctypes.get_errno() != errno.ENOENT:
        raise OSError(ctypes.get_errno(), "the ACL cannot be read")
    acl = ctypes.c_void_p(acl or libc.acl_init(1))
    try:
        yield libc, acl
    finally:
        libc.acl_free(acl)


def _copy_acl(src, to):
    """Exactly the ACL of `src`, also when it has none: a new file inherits entries from its directory (macOS)."""
    with _mac_acl(src) as (_, acl):
        _libc("acl_set_fd_np", to, acl, _EXTENDED)


def _acl(f) -> bytes:
    """The ACL of an open file in a form to be compared, nothing when it has none."""
    if not _MAC:
        return os.getxattr(f, _POSIX_ACL) if _POSIX_ACL in os.listxattr(f) else b""
    with _mac_acl(f) as (libc, acl):
        text = ctypes.c_void_p(libc.acl_to_text(acl, None))
        if not text:
            raise OSError(ctypes.get_errno(), "the ACL cannot be read")
        try:
            data = ctypes.string_at(text)  # a header, which also has the flags of the whole list, and a line for each entry
            return b"" if data.strip() == b"!#acl 1" else data
        finally:
            libc.acl_free(text)


def _attributes(f) -> bytes:
    """The extended attributes of an open file or directory, names and values, in a form to be compared."""
    if not _MAC:
        try:
            return repr([(n, os.getxattr(f, n)) for n in sorted(os.listxattr(f))]).encode()
        except OSError as e:
            if e.errno == errno.ENOTSUP:
                return b"[]"  # this filesystem has none
            raise
    libc = ctypes.CDLL(None, use_errno=True)
    libc.flistxattr.restype = libc.fgetxattr.restype = ctypes.c_ssize_t

    def said(ask):
        size = ask(None, ctypes.c_size_t(0))
        text = ctypes.create_string_buffer(max(size, 1))
        if size < 0 or ask(text, ctypes.c_size_t(size)) != size:
            raise OSError(ctypes.get_errno(), "the attributes cannot be read")
        return text.raw[:size]
    names = said(lambda text, size: libc.flistxattr(f, text, size, 0)).split(b"\0")[:-1]
    return repr([(n, said(lambda text, size: libc.fgetxattr(f, n, text, size, 0, 0))) for n in sorted(names)]).encode()


def _copy_metadata(src, to):
    """Group, ACL and extended attributes: with the mode, all that a new file does not get from its content."""
    st = os.fstat(src)
    if st.st_gid != os.fstat(to).st_gid:
        os.fchown(to, -1, st.st_gid)
    if _MAC:
        _copy_acl(src, to)
        _libc("fcopyfile", src, to, None, ctypes.c_uint(_XATTR))
    else:
        if _POSIX_ACL in os.listxattr(to):  # inherited from the directory
            os.removexattr(to, _POSIX_ACL)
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


def _flags(f) -> int:
    """The flags that someone sets on an open file (chflags, chattr). There are others, which say how it is stored."""
    if not _MAC:
        try:
            return struct.unpack("l", fcntl.ioctl(f, _GETFLAGS, struct.pack("l", 0)))[0] & 0x1000fb  # all of the first eight but "compressed", and verity
        except OSError as e:
            if e.errno in (errno.ENOTTY, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS):
                return 0  # this filesystem has none
            raise
    return os.fstat(f).st_flags & (stat.UF_NODUMP | stat.UF_IMMUTABLE | stat.UF_APPEND | stat.UF_OPAQUE | stat.UF_HIDDEN
                                         | stat.SF_ARCHIVED | stat.SF_IMMUTABLE | stat.SF_APPEND)


def _refusal(fd, step) -> str | None:
    """Why the file of a step that is still to be taken could not be replaced with everything it has."""
    if step.old is None:
        return None
    try:
        f = os.open(step.path, bootstrap._FILE, dir_fd=fd)
    except OSError:
        return "was changed by someone else"
    try:
        if os.fstat(f).st_uid != os.geteuid():
            return "belongs to another user"
        if step.new is not None and _flags(f):  # one to be removed has only what it was given, or it is not removed
            return "has file flags, which would be lost"
    finally:
        os.close(f)
    if _MAC and not os.access(step.path, _DELETE_OK, dir_fd=fd):
        return "may not be replaced (its permissions or ACL)"
    return None


def _access_of(f) -> str:
    """Who may do what with an open file: type and mode, owner, group, flags, and the digest of its ACL."""
    st, acl = os.fstat(f), _acl(f)
    return f"{st.st_mode:o} {st.st_uid} {st.st_gid} {_flags(f):x} {bootstrap.sha256(acl) if acl else '-'}"


def _access(fd, name) -> str:
    try:
        f = os.open(name, bootstrap._FILE, dir_fd=fd)
    except OSError:
        return "not to be opened"  # equal to nothing recorded
    try:
        return _access_of(f)
    finally:
        os.close(f)


def _settle(fd, step, tmp, status, log, access=None):
    """Decide about the file beside the artifact, if there is one: remove what is Greenlight's, put back what is not.

    `access` is the _access() of the file being replaced or removed, and of the new one. Each status is recorded before
    the effect that would otherwise be read wrongly after an interruption.
    """
    def beside():
        try:
            before = os.stat(tmp, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        digest = _digest(fd, tmp)
        if digest in (step.old, step.new) and access and _access(fd, tmp) != access:
            return "has other permissions"
        return digest if _same(fd, tmp, before) else "is being changed"

    there = beside()
    if there is None:
        return
    now = _digest(fd, step.path)
    if status not in ("staged", "displaced"):
        pass  # not finished, never in place; or a removal that is done
    elif there == step.new:  # complete, but not in place, or in the place of an equal one
        log("intent")
    elif there == step.old and status == "staged":
        if step.new is None:  # as expected, and that was all: one made again from now on is not Greenlight's
            log("done")
    elif now in (None, step.new):  # something else was replaced or removed: an edit made in the meantime
        log("displaced", access)
        try:
            _rename(fd, tmp, step.path, _NEW_NAME if now is None else _SWAP)
        except OSError as e:
            raise bootstrap.BootstrapError(f"an edit of {step.path} could not be put back ({e.strerror}): it is in {tmp}, to be moved by hand") from None
        os.fsync(fd)
        if now is None:
            return
        if beside() != step.new:
            raise bootstrap.BootstrapError(f"{step.path} is being edited; an edit of it is in {tmp}: compare them, and move that one away")
    else:
        raise bootstrap.BootstrapError(f"{step.path} changed twice; an earlier edit of it is in {tmp}: compare them, and move that one away")
    os.unlink(tmp, dir_fd=fd)
    os.fsync(fd)


def _write(fd, step, tmp, data, umask) -> tuple[os.stat_result | None, str]:
    """The complete new file, beside the artifact and with the metadata of the one it will replace: (what that one was, _access())."""
    with contextlib.ExitStack() as fds:
        src = None if step.old is None else os.open(step.path, bootstrap._FILE, dir_fd=fd)
        if src is not None:
            fds.callback(os.close, src)
        f = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        fds.callback(os.close, f)
        before = access = None
        if src is not None:
            before, access = os.fstat(src), _access_of(src)
            _copy_metadata(src, f)
        while data:
            data = data[os.write(f, data):]
        # last, because writing clears some bits; Greenlight has to be able to read a file it creates
        os.fchmod(f, 0o666 & ~umask | 0o600 if before is None else stat.S_IMODE(before.st_mode))
        given = _access_of(f)
        if access not in (None, given) and _access_of(src) == access:  # otherwise it changed meanwhile, and is not replaced
            raise bootstrap.BootstrapError(f"the permissions of {step.path} cannot be given to a new file; it was not replaced")
        os.fsync(f)
        return before, given


def _same(fd, name, before):
    """Whether nothing happened to the file since: any change of its content or metadata changes its ctime."""
    try:
        now = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (now.st_ino, now.st_ctime_ns) == (before.st_ino, before.st_ctime_ns)


def _take(fd, step, tmp, data, umask, log):
    """One step. It may find that someone else was faster: the caller looks at the result."""
    log("intent")
    before, access = None, step.access
    if data is None:
        source, target, flag = step.path, tmp, _NEW_NAME
    else:
        try:
            before, access = _write(fd, step, tmp, data, umask)
        except FileNotFoundError:  # the artifact was removed in the meantime, and nothing was created yet
            return
        if _digest(fd, tmp) != step.new:  # an ACL of the directory can forbid it
            raise bootstrap.BootstrapError(f"the new {step.path} cannot be read back; it was not put in place")
        source, target, flag = tmp, step.path, _NEW_NAME if step.old is None else _SWAP
    log("staged", access)
    if before is None or _same(fd, step.path, before):
        with contextlib.suppress(FileExistsError, FileNotFoundError):  # created or removed in the meantime: seen below
            _rename(fd, source, target, flag)
        os.fsync(fd)
    _settle(fd, step, tmp, "staged", log, access)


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
            try:
                data = bootstrap._read(fd, f["path"]) or b""
            except bootstrap._Unusable as e:
                raise bootstrap.BootstrapError(f"{f['path']} {e}; nothing was written") from None
            if bootstrap.sha256(data) != f["before_sha256"]:
                raise bootstrap.BootstrapError(f"{f['path']} changed; nothing was written")
            replaced[f["path"]] = bootstrap.block_of(data)
    return {"kind": "bootstrap-manifest", "schema_version": 1, "plan": plan, "replaced": replaced}


def _finished(op, step) -> bool:
    """Whether this operation is past the step: then any other state of the file is someone's decision.

    A new file that is `staged`, with nothing beside it any more, was put in place. A removal is `done` by then.
    """
    status = op["last"].get(step.path)
    return status in ("done", "kept") or status == "staged" and step.new is not None


def _obstacle(fd, step, op=None) -> str | None:
    """Why a step cannot be taken now; None when it can, or when the file is already as it should be."""
    now = _digest(fd, step.path)
    if now == step.new:
        return None
    if now != step.old or op and _finished(op, step):
        return "was changed by someone else"
    if step.access and _access(fd, step.path) != step.access:
        return "has other permissions than Greenlight gave it"
    return _refusal(fd, step)


def check(fd, todo, op=None):
    """Refuse, before the first of these steps, what would stop at one of them."""
    wrong = [f"{s.path} {why}" for s in todo if (why := _obstacle(fd, s, op))]
    if wrong:
        raise bootstrap.BootstrapError("; ".join(wrong))


def _log(store, op, step):
    def log(status, access=None):
        store.bootstrap_event(op["operation_id"], step.path, status, access)
        op["last"][step.path] = status
        op["access"][step.path] = access or op["access"].get(step.path)
    return log


def settle(store, op, fd, todo):
    """Clear what an interrupted operation left beside the artifacts."""
    for s in todo:
        _settle(fd, s, _beside(op, s), op["last"].get(s.path), _log(store, op, s), op["access"].get(s.path))


def _wrote(op, path) -> bool:
    """Whether the file in place is, or was, the one Greenlight put there, and not one that was right already."""
    return op["last"].get(path) in ("staged", "done")


def to_undo(op) -> list[Step]:
    """Only what Greenlight wrote. A file it created is its own as long as nobody decided about its permissions."""
    return [s if s.new is not None else s._replace(access=op["access"].get(s.path, "not recorded"))
            for s in steps(op["manifest"], undo=True) if _wrote(op, s.path)]


def _beside(op, step):
    return f".greenlight-{op['operation_id']}-{step.path}"


def perform(store, op, fd, todo, umask, keep=False) -> dict:
    """Take every step that is not taken yet; {path: done, or kept when it is someone else's}."""
    out = {}
    settle(store, op, fd, todo)
    if not keep:
        check(fd, todo, op)
    for s in todo:
        log = _log(store, op, s)
        with contextlib.suppress(bootstrap._Unusable):  # not a plain file any more: seen below
            old = bootstrap._read(fd, s.path)
            if _sha256(old) == s.old and not _obstacle(fd, s, op):
                data = s.make(old)
                if _sha256(data) != s.new:
                    raise registry.InconsistentRecord(f"the stored plan does not give the {s.path} it promises")
                _take(fd, s, _beside(op, s), data, umask, log)
        if _digest(fd, s.path) == s.new:
            out[s.path] = "done" if _wrote(op, s.path) else "kept"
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
               f"The rollback is unfinished: repeat {undo}") + " (--keep-changed leaves files changed since as they are)"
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
