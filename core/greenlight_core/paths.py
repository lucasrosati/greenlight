"""Checkout path authorization (spec v1 §4, owner decision 2026-12-20).

A project's checkout is the realpath of the top level of a repository's main working tree, strictly
inside an operator-approved root. `..`, symlinks that resolve outside the root, subdirectories,
linked (execution) worktrees, bare repositories and anything under GREENLIGHT_HOME are refused.
The repository's metadata must be inside the checkout too: `.git` is a real directory whose config,
HEAD, objects and refs do not leave it. That is checked before git runs or GitHub is asked.
"""
from __future__ import annotations

import os
import pathlib
import stat

from .gitio import GitError, GitUnavailable, config, git, read_config


class PathError(ValueError):
    pass


class Unreadable(PathError):
    """The checkout could not be examined. Refused like any other, but it proves nothing about the checkout."""


def _exists(path) -> bool:
    """Whether something has that name. Not being able to tell is not a no."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        raise Unreadable(f"{path} cannot be read ({e.strerror})") from None
    return True


def _real(p) -> pathlib.Path:
    return pathlib.Path(os.path.realpath(p))


def _within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    return child == parent or parent in child.parents


def authorized_roots(values, home, greenlight_home) -> list[pathlib.Path]:
    if not isinstance(values, list) or not values:
        raise PathError("config.json: authorized_roots must be a non-empty list of absolute directories")
    home_r, gh_r = _real(home), _real(greenlight_home)
    roots = []
    for v in values:
        if not isinstance(v, str) or "\x00" in v or not os.path.isabs(v):
            raise PathError(f"authorized root must be an absolute path: {v!r}")
        r = _real(v)
        if not r.is_dir():
            raise PathError(f"authorized root does not exist or is not a directory: {v}")
        if r == pathlib.Path(r.anchor) or r == home_r:
            raise PathError(f"authorized root is too broad: {v} (the filesystem root or HOME itself)")
        if _within(gh_r, r):
            raise PathError(f"GREENLIGHT_HOME ({gh_r}) is inside the authorized root {r}; keep the state outside")
        roots.append(r)
    return roots


def _settings(file, pattern, env):
    """The names of the settings of one git config file that match, or None."""
    def accepts(text):
        try:
            config(text, ["--list"], env)
        except GitUnavailable:
            raise
        except GitError:
            return False
        return True
    try:
        text = read_config(file)
        try:
            return config(text, ["--name-only", "--get-regexp", pattern], env)
        except GitUnavailable:
            raise
        except GitError:
            if accepts(text) or not accepts(""):  # a proof needs git to refuse this text again, and no other
                raise
    except GitError as e:
        raise Unreadable(f".git/{file.name}: {e}") from None
    raise PathError(f"not a git repository with a readable .git/{file.name}: {file.parent.parent}")


def _require_internal_metadata(checkout: pathlib.Path, env):
    """Refuse git metadata that lives, or points, outside `checkout`, before git runs in the repository."""
    gitdir = checkout / ".git"
    if not _exists(gitdir):
        raise PathError(f"not a git repository top level (no .git directory in {checkout})")
    st = os.lstat(gitdir)
    if stat.S_ISLNK(st.st_mode):
        raise PathError(".git is a symlink; the repository's metadata must be inside the checkout")
    if not stat.S_ISDIR(st.st_mode):
        raise PathError(".git is a file (linked worktree, submodule or --separate-git-dir); register a main "
                        "working tree that holds its own metadata, not a worktree")
    if st.st_uid != os.geteuid():  # git's own check is skipped when it is given an explicit --git-dir
        raise PathError(".git belongs to another user")
    names = sorted(os.listdir(gitdir))
    if not {"HEAD", "objects", "refs"} <= set(names):
        raise PathError(f"not a git repository: {checkout}")
    if "commondir" in names:
        raise PathError(".git/commondir points to metadata outside the checkout")
    for name in names:
        if not _within(_real(gitdir / name), gitdir):
            raise PathError(f".git/{name} is a symlink that leaves the checkout's metadata")
    # settings that would take the identity from elsewhere; read from each file alone, includes not followed
    for name, keys in (("config", "include(if)?|url"), ("config.worktree", "include(if)?|url|remote")):
        if name not in names:
            continue
        found = _settings(gitdir / name, rf"^({keys})\.", env)
        if found:
            raise PathError(f".git/{name} sets {found.split()[0].split('.')[0]}.*; includes, URL rewrites and "
                            "per-worktree remotes are not supported")


def resolve_checkout(path: str, roots, greenlight_home, env) -> pathlib.Path:
    if not isinstance(path, str) or "\x00" in path or not os.path.isabs(path):
        raise PathError("--repo must be an absolute path")
    real = _real(path)
    if _within(real, _real(greenlight_home)):
        raise PathError("the path is inside GREENLIGHT_HOME (Greenlight's own state and worktrees)")
    if not _exists(real) or not stat.S_ISDIR(os.stat(real).st_mode):
        raise PathError(f"not a directory: {path}")
    root = next((r for r in roots if _within(real, r)), None)
    if root is None:
        raise PathError(f"{real} is outside every authorized root (symlinks and '..' are resolved first)")
    if real == root:
        raise PathError("an authorized root itself cannot be a project; register a repository inside it")
    _require_internal_metadata(real, env)
    try:  # an explicit --git-dir: git must not climb to an enclosing repository
        here = [f"--git-dir={real / '.git'}", "rev-parse"]
        bare = git([*here, "--is-bare-repository"], real, env).strip()
        out = git([*here, "--path-format=absolute", "--show-toplevel", "--git-common-dir"], real, env).splitlines() \
            if bare == "false" else []
    except GitError as e:
        raise Unreadable(f"git could not read the repository {real} ({e})") from None
    if bare != "false":
        raise PathError("bare repositories cannot be registered")
    if len(out) != 2:
        raise Unreadable("could not read the repository layout")
    top, common = (_real(x) for x in out)
    if top != real:
        raise PathError(f"not the top level of the repository (top level is {top})")
    if common != real / ".git":
        raise PathError("the repository's metadata is outside the checkout (linked worktree?)")
    return real
