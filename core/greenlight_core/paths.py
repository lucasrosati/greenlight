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

from .gitio import GitError, git, has_config_include


class PathError(ValueError):
    pass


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


def _require_internal_metadata(checkout: pathlib.Path, env):
    """Refuse git metadata that lives, or points, outside `checkout`. Reads no repository config first."""
    gitdir = checkout / ".git"
    try:
        mode = os.lstat(gitdir).st_mode
    except OSError:
        raise PathError(f"not a git repository top level (no .git directory in {checkout})") from None
    if stat.S_ISLNK(mode):
        raise PathError(".git is a symlink; the repository's metadata must be inside the checkout")
    if not stat.S_ISDIR(mode):
        raise PathError(".git is a file (linked worktree, submodule or --separate-git-dir); register a main "
                        "working tree that holds its own metadata, not a worktree")
    if os.path.lexists(gitdir / "commondir"):
        raise PathError(".git/commondir points to metadata outside the checkout")
    for name in ("HEAD", "config", "config.worktree", "objects", "refs"):
        if not _within(_real(gitdir / name), gitdir):
            raise PathError(f".git/{name} is a symlink that leaves the checkout's metadata")
    for name in ("config", "config.worktree"):
        try:
            included = has_config_include(gitdir / name, env)
        except GitError:
            raise PathError(f"not a git repository with a readable .git/{name}: {checkout}") from None
        if included:
            raise PathError(f".git/{name} uses include.path/includeIf; its settings must not come from another file")


def resolve_checkout(path: str, roots, greenlight_home, env) -> pathlib.Path:
    if not isinstance(path, str) or "\x00" in path or not os.path.isabs(path):
        raise PathError("--repo must be an absolute path")
    real = _real(path)
    if _within(real, _real(greenlight_home)):
        raise PathError("the path is inside GREENLIGHT_HOME (Greenlight's own state and worktrees)")
    if not real.is_dir():
        raise PathError(f"not a directory: {path}")
    root = next((r for r in roots if _within(real, r)), None)
    if root is None:
        raise PathError(f"{real} is outside every authorized root (symlinks and '..' are resolved first)")
    if real == root:
        raise PathError("an authorized root itself cannot be a project; register a repository inside it")
    _require_internal_metadata(real, env)
    try:
        bare = git(["rev-parse", "--is-bare-repository"], real, env).strip()
    except GitError:
        raise PathError(f"not a git repository: {real}") from None
    if bare == "true":
        raise PathError("bare repositories cannot be registered")
    out = git(["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"], real, env).splitlines()
    if len(out) != 3:
        raise PathError("could not read the repository layout")
    top, gitdir, common = (_real(x) for x in out)
    if top != real:
        raise PathError(f"not the top level of the repository (top level is {top})")
    if gitdir != common:
        raise PathError("this is a linked worktree; register the repository's main working tree, not a worktree")
    return real
