"""Where a run works (B3; spec v1 §5, §12, §13; docs/worktrees.md).

Each run has a repository of its own, with one branch that starts at the commit of its claim. It is not a linked worktree of the operator's checkout: git would
write into that checkout, and whoever works in it could change the operator's branches, hooks and configuration. So nothing is written there, and there is no remote either.

The core deletes one thing only: a worktree that it has just proved to be the commit of its claim, and nothing else. Whatever anybody added stays.

What is in a worktree was written by a worker. No program that its git configuration, attributes or hooks name is started here.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import tempfile

from . import approvals, executables, gitio, paths, registry, statefiles

PATIENCE = 600  # seconds for a git command: a repository can be large
_ALONE = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
# what git itself writes there, and who the author of a commit is. Any other setting could name a program, or another place
_SETTINGS = re.compile(r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks)|extensions\.objectformat|user\.(name|email)")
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
def _last(h, run) -> str | None:
    said = h.store.db.execute("SELECT status FROM worktree_events WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (run["run_id"],)).fetchone()
    return said and said[0]


def _say(h, run, status):
    h.store.db.execute("INSERT INTO worktree_events VALUES (NULL, ?, ?, ?, ?)", (run["run_id"], run["project_id"], status, registry.ids.now()))


# ------------------------------------------------------------------------------------------ what is there
def _plain(where, env):
    """Refuse a directory in which git could be led elsewhere, or start a program."""
    if os.path.islink(where) or not os.path.isdir(where):
        raise WorktreeError(f"{where} is not a directory")
    try:
        paths._require_internal_metadata(where, env)
        names = gitio.config(gitio.read_config(where / ".git" / "config"), ["--name-only", "--list"], env) or ""
    except (paths.PathError, *_FAILURES) as e:
        raise WorktreeError(f"the worktree cannot be examined ({e})") from None
    for name in names.splitlines():
        if not _SETTINGS.fullmatch(name):
            raise WorktreeError(f"its git configuration sets {name.split('.')[0]}.*, which this version does not accept in a worktree")


def _files(where, commit, env, *options) -> tuple[int, int]:
    """(files that are not as in the commit, files that are not in it). With an index of its own: the one that is there can hide a change."""
    with tempfile.TemporaryDirectory(prefix="greenlight-index-", dir=registry.private_tmp(where.parents[2])) as tmp:
        index = {"GIT_INDEX_FILE": f"{tmp}/index"}
        _git(where, ["read-tree", commit], env, **index)
        # a submodule is a repository with a configuration of its own: git does not look into it, and its directory has to be empty
        inside = [e.partition(b"\t")[2] for e in _git(where, ["ls-files", "--stage", "-z"], env, **index).split(b"\0") if e.startswith(b"160000 ")]
        entries = _git(where, ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=all", *options], env, **index).split(b"\0")[:-1]
    used = sum(os.path.lexists(p) and (os.path.islink(p) or not os.path.isdir(p) or bool(os.listdir(p))) for p in (os.path.join(os.fsencode(where), i) for i in inside))
    other = sum(e.startswith((b"??", b"!!")) for e in entries)
    return len(entries) - other + used, other


def _more(where, run, env) -> str | None:
    """What would be lost with it, or None: then it is the commit of the claim, and nothing else."""
    _plain(where, env)
    base = run["base_commit"]
    changed, added = _files(where, base, env, "--ignored")
    if changed or added:
        return f"{changed} files are not as in the commit of the claim, and {added} are not in it"
    if _git(where, ["rev-list", "--max-count=1", "--all", "--reflog", "HEAD", "--not", base], env):  # also what no branch has any more
        return "it has commits of its own"
    if gitio.run([f"--git-dir={where}/.git", f"--work-tree={where}", "diff-index", "--cached", "--quiet", base], where, env, PATIENCE, b"", _ALONE)[0] != 0:
        return "something is staged in it"
    return None


def look(store, run, env) -> dict:
    """What there is in the worktree of a run now: its head and its branch, how many commits it has since the claim, and how many files are changed or not in the head.

    Refused when it is not provably the one of this run: its branch has to be there, and to come from the commit of the claim.
    """
    where, base = path(store, run), run["base_commit"]
    _plain(where, env)
    try:
        head, its = (_git(where, ["rev-parse", "--verify", f"{ref}^{{commit}}"], env).decode().strip() for ref in ("HEAD", f"refs/heads/{branch(run)}"))
        if not all(approvals.descends(where, c, base, env) for c in (head, its)):
            raise WorktreeError("the work in it does not come from the commit of the claim")
        changed, added = _files(where, head, env)
        return {"head": head, "branch": its, "commits": int(_git(where, ["rev-list", "--count", its, "--not", base], env)), "changed": changed, "added": added}
    except _FAILURES as e:
        raise WorktreeError(f"the worktree cannot be examined ({e})") from None


# ------------------------------------------------------------------------------------------ its life
def _build(rec, run, where, env):
    """The commit of the claim and its history, copied from the checkout, which is only read. It gets its name when it is whole."""
    new = pathlib.Path(tempfile.mkdtemp(prefix=f".{where.name}.building-", dir=where.parent))
    base, own = run["base_commit"], f"refs/heads/{branch(run)}"
    if gitio.run(["init", "--quiet", "--template=", f"--object-format={'sha256' if len(base) == 64 else 'sha1'}", f"--initial-branch={branch(run)}", str(new)], new, env, extra=_ALONE)[0] != 0:
        raise gitio.GitError("git init failed")
    _git(new, ["-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--update-head-ok", "--no-recurse-submodules", "--no-auto-maintenance", rec["checkout_root"], f"{base}:{own}"],
         env, GIT_ALLOW_PROTOCOL="file")
    _git(new, ["read-tree", "-m", "-u", "HEAD"], env)
    if why := _more(new, run, env):
        raise WorktreeError(f"it did not become the commit of the claim: {why}")
    os.rename(new, where)


def create(h, run_id, env) -> tuple[str, pathlib.Path]:
    """("created", its path), or ("unchanged", its path) when it was there. Only for the run that this process has the lease of."""
    run = h.at_work(run_id)
    where, said = path(h.store, run), _last(h, run)
    if said:
        use(h, run_id, env)
        return "unchanged", where
    try:
        statefiles.directory(where.parent.parent)
        statefiles.directory(where.parent)
        if not os.path.lexists(where):
            _build(h.store.get(h.project_id), run, where, env)
        elif why := _more(where, run, env):  # whole, but nobody wrote down that it was made; or somebody else's
            raise WorktreeError(f"there is something at {where} that Greenlight has not recorded, and {why}")
    except _FAILURES as e:
        raise WorktreeError(f"the worktree could not be made ({e})") from None
    with h._tx():
        h.at_work(run_id)
        _say(h, run, "ready")
    return "created", where


def use(h, run_id, env) -> tuple[pathlib.Path, dict]:
    """(its path, what is in it), for a run that this process has the lease of."""
    run = h.at_work(run_id)
    if _last(h, run) != "ready":
        raise WorktreeError(f"{run_id} has no worktree")
    return path(h.store, run), look(h.store, run, env)


def remove(h, run_id, env) -> tuple[str, str | None]:
    """("removed", None), ("unchanged", None) when there was none or it is gone, or ("kept", what is in it). Only of a run that is closed.

    It is first moved out of everybody's way, and then looked at, so that what is looked at is what is deleted.
    """
    run = h.run(run_id)
    if run["lease"]:
        raise registry.RegistryError(f"{run_id} is not closed: its worktree stays")
    h.quiet(run_id)
    where, said = path(h.store, run), _last(h, run)
    if said in (None, "removed"):
        return "unchanged", None
    away = where.with_name(f".{where.name}.removing")
    if said == "ready":
        if os.path.lexists(where) == os.path.lexists(away):
            raise WorktreeError(f"{where} is {'there twice' if os.path.lexists(away) else 'gone, and Greenlight did not remove it'}")
        if os.path.lexists(where):
            os.rename(where, away)
        try:
            why = _more(away, run, env)
        except (WorktreeError, *_FAILURES) as e:
            why = str(e).replace(str(away), str(where))
        if why:
            os.rename(away, where)
            return "kept", why
        with h._tx():
            _say(h, run, "removing")
    if os.path.lexists(away):
        shutil.rmtree(away)
    with h._tx():
        _say(h, run, "removed")
    return "removed", None
