"""Checkout path authorization (spec v1 §4, owner decision 2026-12-20).

A project's checkout is the realpath of the top level of a repository's main working tree, strictly
inside an operator-approved root. `..`, symlinks that resolve outside the root, subdirectories,
linked (execution) worktrees, bare repositories and anything under GREENLIGHT_HOME are refused.
"""
from __future__ import annotations

import os
import pathlib

from .gitio import GitError, git


class PathError(ValueError):
    pass


def _real(p) -> pathlib.Path:
    return pathlib.Path(os.path.realpath(p))


def _within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    return child == parent or parent in child.parents


def _real_or_nearest(p) -> pathlib.Path:
    """realpath of p, or of its nearest existing ancestor joined with the rest (for paths not yet created)."""
    p = pathlib.Path(os.path.abspath(p))
    missing = []
    while not p.exists() and p != p.parent:
        missing.append(p.name)
        p = p.parent
    return _real(p).joinpath(*reversed(missing))


def authorized_roots(values, home, greenlight_home) -> list[pathlib.Path]:
    if not isinstance(values, list) or not values:
        raise PathError("config.json: authorized_roots must be a non-empty list of absolute directories")
    home_r, gh_r = _real(home), _real_or_nearest(greenlight_home)
    roots = []
    for v in values:
        if not isinstance(v, str) or not os.path.isabs(v):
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


def resolve_checkout(path: str, roots, greenlight_home, env) -> pathlib.Path:
    if not isinstance(path, str) or "\x00" in path or not os.path.isabs(path):
        raise PathError("--repo must be an absolute path")
    real = _real(path)
    if _within(real, _real_or_nearest(greenlight_home)):
        raise PathError("the path is inside GREENLIGHT_HOME (Greenlight's own state and worktrees)")
    if not real.is_dir():
        raise PathError(f"not a directory: {path}")
    root = next((r for r in roots if _within(real, r)), None)
    if root is None:
        raise PathError(f"{real} is outside every authorized root (symlinks and '..' are resolved first)")
    if real == root:
        raise PathError("an authorized root itself cannot be a project; register a repository inside it")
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
