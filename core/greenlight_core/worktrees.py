"""Where a run works (B3; spec v1 §5, §12, §13; docs/worktrees.md).

Each run has a repository of its own, with one branch that starts at the commit of its claim. It is not a linked worktree of the operator's checkout: git would
write into that checkout, and whoever works in it could change the operator's branches, hooks and configuration. So nothing is written there, and there is no remote either.

The core deletes one thing only: a directory that it made itself, and that it has just proved to be the commit of its claim, and nothing else. Whatever anybody added stays.

What is in a worktree was written by a worker. No program that its git configuration, attributes or hooks name is started here.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
import shutil
import tempfile

from . import approvals, executables, gitio, paths, registry, statefiles

PATIENCE = 600  # seconds for a git command: a repository can be large
_ALONE = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
_FAILURES = (gitio.GitError, executables.ProgramError, OSError)


class WorktreeError(registry.RegistryError):
    """The worktree is not there, or not provably the one of this run. It is not used, and nothing in it is touched."""


def path(store, run) -> pathlib.Path:
    return store.path.parent / "worktrees" / run["project_id"] / f"{run['issue']}-{run['run_id']}"


def branch(run) -> str:
    return f"greenlight/{run['issue']}-{run['run_id']}"


def _git(where, args, env, ok=(0,), **extra) -> bytes:
    rc, out = gitio.run([f"--git-dir={where}/.git", f"--work-tree={where}", *args], where, env, PATIENCE, b"", {**_ALONE, **extra})
    if rc not in ok:
        raise gitio.GitError(f"git {args[0]} failed (exit {rc})")
    return out


# ------------------------------------------------------------------------------------------ what was recorded
def _said(h, run) -> list[tuple[str, str]]:
    """What was recorded of its worktree: (status, identity), the last one first."""
    return h.store.db.execute("SELECT status, identity FROM worktree_events WHERE run_id = ? ORDER BY seq DESC", (run["run_id"],)).fetchall()


def _last(h, run) -> tuple[str | None, str | None]:
    return next((s for s in _said(h, run) if s[0] != "building"), (None, None))


def _say(h, run, status, identity):
    h.store.db.execute("INSERT INTO worktree_events VALUES (NULL, ?, ?, ?, ?, ?)", (run["run_id"], run["project_id"], status, identity, registry.ids.now()))


# ------------------------------------------------------------------------------------------ what is there
def _identity(where, env) -> str:
    """What tells the directory that was made from any other one, and its git settings from any others. Refuses one where git could be led elsewhere.

    A setting can name a program or another place, or hide a change. So they are all as git wrote them, except for who the author of a commit is.
    """
    if os.path.islink(where) or not os.path.isdir(where):
        raise WorktreeError(f"{where} is not a directory")
    git = where / ".git"
    try:
        paths._require_internal_metadata(where, env)
        for at, dirs, names in os.walk(git):
            if any(os.path.islink(os.path.join(at, n)) for n in (*dirs, *names)):
                raise WorktreeError("there is a link in its .git")
        if os.path.lexists(git / "objects" / "info" / "alternates"):
            raise WorktreeError("its .git takes objects from another repository")
        settings = (gitio.config(gitio.read_config(git / "config"), ["--null", "--list"], env) or "").split("\0")
        others = "\0".join(sorted(s for s in settings if not s.startswith(("user.name\n", "user.email\n"))))
        return f"{os.lstat(where).st_ino} {hashlib.sha256(others.encode('utf-8', 'surrogateescape')).hexdigest()}"
    except (paths.PathError, *_FAILURES) as e:
        raise WorktreeError(f"the worktree cannot be examined ({e})") from None


def _check(where, identity, env):
    now = _identity(where, env)
    if now.split()[0] != identity.split()[0]:
        raise WorktreeError(f"{where} is not the directory that Greenlight made")
    if now != identity:
        raise WorktreeError("its git configuration is not the one it was made with")


def _status(where, commit, env, *options) -> list[bytes]:
    """What git says of each file that is not as in the commit. With an index of its own: the one that is there can hide a change."""
    with tempfile.TemporaryDirectory(prefix="greenlight-index-", dir=registry.private_tmp(where.parents[2])) as tmp:
        index = {"GIT_INDEX_FILE": f"{tmp}/index"}
        _git(where, ["read-tree", commit], env, **index)
        # a submodule is a repository with a configuration of its own: git does not look into it, and its directory has to be empty
        inside = [e.partition(b"\t")[2] for e in _git(where, ["ls-files", "--stage", "-z"], env, **index).split(b"\0") if e.startswith(b"160000 ")]
        entries = _git(where, ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=all", *options], env, **index).split(b"\0")[:-1]
    return entries + [b" M " + i for i, p in ((i, os.path.join(os.fsencode(where), i)) for i in inside) if os.path.lexists(p) and (os.path.islink(p) or not os.path.isdir(p) or os.listdir(p))]


def _files(where, commit, env, *options) -> tuple[int, int]:
    """(files that are not as in the commit, files that are not in it)."""
    found = _status(where, commit, env, *options)
    other = sum(e.startswith((b"??", b"!!")) for e in found)
    return len(found) - other, other


def _more(where, run, identity, env) -> str | None:
    """What would be lost with it, or None: then it is the commit of the claim, and nothing else."""
    _check(where, identity, env)
    base = run["base_commit"]
    changed, added = _files(where, base, env, "--ignored")
    if changed or added:
        return f"{changed} files are not as in the commit of the claim, and {added} are not in it"
    # a commit, what is staged, a stash: each is an object, also when nothing names it any more
    its = set(_git(where, ["cat-file", "--batch-all-objects", "--batch-check=%(objectname)"], env).split())
    if its - set(_git(where, ["rev-list", "--objects", "--no-object-names", base], env).split()):
        return "its repository has something that is not in the history of the commit of the claim"
    if _git(where, ["diff-index", "--cached", "--name-only", base], env):  # a file that is staged to go is no object
        return "something is staged in it"
    if _git(where, ["rev-parse", "--verify", f"refs/heads/{branch(run)}"], env).decode().strip() != base:
        return "its branch is not at the commit of the claim"
    return None


def look(h, run, env) -> dict:
    """What there is in the worktree of a run now: its head and its branch, how many commits it has since the claim, and how many files are changed or not in the head.

    Refused when it is not provably the one of this run: its branch has to be there, and to come from the commit of the claim.
    """
    where, base, (status, identity) = path(h.store, run), run["base_commit"], _last(h, run)
    if status != "ready":
        raise WorktreeError(f"{run['run_id']} has no worktree")
    _check(where, identity, env)
    try:
        head, its = (_git(where, ["rev-parse", "--verify", f"{ref}^{{commit}}"], env).decode().strip() for ref in ("HEAD", f"refs/heads/{branch(run)}"))
        if not all(approvals.descends(where, c, base, env) for c in (head, its)):
            raise WorktreeError("the work in it does not come from the commit of the claim")
        changed, added = _files(where, head, env)
        return {"head": head, "branch": its, "commits": int(_git(where, ["rev-list", "--count", its, "--not", base], env)), "changed": changed, "added": added}
    except _FAILURES as e:
        raise WorktreeError(f"the worktree cannot be examined ({e})") from None


# ------------------------------------------------------------------------------------------ its life
def _build(rec, run, where, env) -> tuple[pathlib.Path, str]:
    """(where it is, its identity): the commit of the claim and its history, copied from the checkout, which is only read. It has no name yet."""
    new = pathlib.Path(tempfile.mkdtemp(prefix=f".{where.name}.building-", dir=where.parent))
    base, own = run["base_commit"], f"refs/heads/{branch(run)}"
    if gitio.run(["init", "--quiet", "--template=", f"--object-format={'sha256' if len(base) == 64 else 'sha1'}", f"--initial-branch={branch(run)}", str(new)], new, env, extra=_ALONE)[0] != 0:
        raise gitio.GitError("git init failed")
    _git(new, ["-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--update-head-ok", "--no-recurse-submodules", "--no-auto-maintenance", rec["checkout_root"], f"{base}:{own}"],
         env, GIT_ALLOW_PROTOCOL="file")
    _git(new, ["read-tree", "-m", "-u", "HEAD"], env)
    identity = _identity(new, env)
    if why := _more(new, run, identity, env):
        raise WorktreeError(f"it did not become the commit of the claim: {why}")
    return new, identity


def create(h, run_id, env) -> tuple[str, pathlib.Path]:
    """("created", its path), or ("unchanged", its path) when it was there. Only for the run that this process has the lease of."""
    run = h.at_work(run_id)
    where = path(h.store, run)
    if _last(h, run)[0]:
        look(h, run, env)
        return "unchanged", where
    try:
        statefiles.directory(where.parent.parent)
        statefiles.directory(where.parent)
        if os.path.lexists(where):  # it got its name, and nobody wrote that down; or it is somebody else's
            identity = _identity(where, env)
            if ("building", identity) not in _said(h, run):
                raise WorktreeError(f"there is something at {where} that Greenlight did not make")
            if why := _more(where, run, identity, env):
                raise WorktreeError(f"there is something at {where} that Greenlight has not given to the run, and {why}")
        else:
            new, identity = _build(h.store.get(h.project_id), run, where, env)
            with h._tx():
                h.at_work(run_id)
                _say(h, run, "building", identity)
            os.rename(new, where)
    except _FAILURES as e:
        raise WorktreeError(f"the worktree could not be made ({e})") from None
    with h._tx():
        h.at_work(run_id)
        _say(h, run, "ready", identity)
    return "created", where


def use(h, run_id, env) -> tuple[pathlib.Path, dict]:
    """(its path, what is in it), for a run that this process has the lease of."""
    run = h.at_work(run_id)
    return path(h.store, run), look(h, run, env)


def _delete(where, run, env):
    """The files first and the repository last, so that whoever goes on after an interruption can still tell that nothing was added."""
    files = [e for e in os.scandir(where) if e.name != ".git"]
    if files and any(not e.startswith(b" D ") for e in _status(where, run["base_commit"], env, "--ignored")):
        raise WorktreeError(f"something was added in {where}, where a deletion had stopped: a person has to look")
    for e in files:
        shutil.rmtree(e.path) if e.is_dir(follow_symlinks=False) else os.unlink(e.path)
    if os.path.lexists(where / ".git"):
        shutil.rmtree(where / ".git")
    os.rmdir(where)  # not if anything is there now


@contextlib.contextmanager
def opened(h, run_id, env):
    """The descriptor of its directory, looked at while it is open: whatever gets its name later is not it."""
    where = path(h.store, h.at_work(run_id))
    try:
        fd = os.open(where, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        use(h, run_id, env)  # says what is wrong
        raise WorktreeError(f"the worktree cannot be opened ({e.strerror})") from None
    try:
        use(h, run_id, env)
        if not os.path.samestat(os.fstat(fd), os.lstat(where)):
            raise WorktreeError(f"{where} was replaced while it was looked at")
        yield fd
    finally:
        os.close(fd)


def remove(h, run_id, env) -> tuple[str, str | None]:
    """("removed", None), ("unchanged", None) when there was none or it is gone, or ("kept", what is in it). Only of a run that is closed.

    It is first moved out of everybody's way, and then looked at, so that what is looked at is what is deleted.
    """
    run = h.run(run_id)
    if run["lease"]:
        raise registry.RegistryError(f"{run_id} is not closed: its worktree stays")
    h.quiet(run_id)
    where, (said, identity) = path(h.store, run), _last(h, run)
    if said in (None, "removed"):
        return "unchanged", None
    away = where.with_name(f".{where.name}.removing")
    if said == "ready":
        if os.path.lexists(where) == os.path.lexists(away):
            raise WorktreeError(f"{where} is {'there twice' if os.path.lexists(away) else 'gone, and Greenlight did not remove it'}")
        if os.path.lexists(where):
            if str(os.lstat(where).st_ino) != identity.split()[0]:
                return "kept", f"{where} is not the directory that Greenlight made"
            os.rename(where, away)
        try:
            why = _more(away, run, identity, env)
        except (WorktreeError, *_FAILURES) as e:
            why = str(e).replace(str(away), str(where))
        if why:
            os.rename(away, where)
            return "kept", why
        with h._tx():
            _say(h, run, "removing", identity)
    if os.path.lexists(away):
        if str(os.lstat(away).st_ino) != identity.split()[0]:
            raise WorktreeError(f"{away} is not the directory that Greenlight made")
        _delete(away, run, env)
    with h._tx():
        _say(h, run, "removed", identity)
    return "removed", None
